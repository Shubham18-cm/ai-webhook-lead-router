import hashlib
import math
import random
import re
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote

import httpx

from .config import Settings
from .models import IncomingLeadWebhook, LeadQualificationResult
from .openai_qualifier import ProviderError


def retry_delay(header: str, attempt: int) -> float:
    delay = 2**attempt + random.uniform(0, 0.25)
    if header.isdecimal():
        return max(delay, float(header))
    try:
        return max(delay, (parsedate_to_datetime(header) - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return delay


class Salesforce:
    def __init__(self, settings: Settings, http: httpx.Client, sleep=time.sleep):
        self.settings = settings
        self.http = http
        self.sleep = sleep
        self.base = (
            settings.salesforce_instance_url.rstrip("/") + "/services/data/v61.0/sobjects/Lead"
        )

    def request(self, method, url, **kwargs):
        for attempt in range(3):
            try:
                response = self.http.request(
                    method,
                    url,
                    headers={
                        "Authorization": "Bearer "
                        + self.settings.salesforce_access_token.get_secret_value()
                    },
                    **kwargs,
                )
            except httpx.TransportError as exc:
                if attempt == 2:
                    raise ProviderError("Salesforce temporarily unavailable") from exc
                delay = retry_delay("", attempt)
            else:
                if response.status_code != 429 and response.status_code < 500:
                    return response
                delay = retry_delay(response.headers.get("Retry-After", ""), attempt)
                if attempt == 2 or delay > 60:
                    raise ProviderError("Salesforce retry budget exceeded", math.ceil(delay))
            self.sleep(delay)
        raise AssertionError("unreachable")

    def upsert(self, lead: IncomingLeadWebhook, result: LeadQualificationResult) -> str:
        if self.settings.mock_mode:
            return "00Q" + hashlib.sha256(lead.email.encode()).hexdigest()[:15]
        url = f"{self.base}/Email__c/{quote(lead.email, safe='')}"
        fields = {
            "Email": lead.email,
            "FirstName": lead.first_name,
            "LastName": lead.last_name,
            "Company": lead.company,
            "Description": f"{result.tier} ({result.icp_score}) | {result.intent}",
        }
        response = self.request("PATCH", url, json=fields)
        if response.status_code == 405:
            # Requires Email__c to be unique. A duplicate POST response is reconciled by lookup.
            response = self.request("POST", self.base, json={**fields, "Email__c": lead.email})
            if response.status_code == 400:
                try:
                    errors = response.json()
                except ValueError as exc:
                    raise ProviderError("Invalid Salesforce error response") from exc
                if isinstance(errors, list) and any(
                    isinstance(e, dict) and e.get("errorCode") == "DUPLICATE_VALUE" for e in errors
                ):
                    # Update the canonical record after a uniqueness collision.
                    record_id = self.record_id(self.request("GET", url))
                    updated = self.request("PATCH", f"{self.base}/{record_id}", json=fields)
                    if updated.status_code not in {200, 204}:
                        raise ProviderError("Salesforce reconciliation failed")
                    return record_id
        if response.status_code == 204:
            response = self.request("GET", url)
        return self.record_id(response)

    @staticmethod
    def record_id(response):
        if response.status_code not in {200, 201}:
            raise ProviderError(f"Salesforce returned HTTP {response.status_code}")
        try:
            payload = response.json()
            value = payload.get("id") or payload.get("Id")
        except (ValueError, AttributeError) as exc:
            raise ProviderError("Malformed Salesforce receipt") from exc
        if not isinstance(value, str) or not re.fullmatch(
            r"00Q[A-Za-z0-9]{12}(?:[A-Za-z0-9]{3})?", value
        ):
            raise ProviderError("Missing Salesforce Lead ID")
        return value
