import json

import httpx

from .config import Settings
from .idempotency import Ledger, NeedsReview, digest, identity
from .models import IncomingLeadWebhook, LeadQualificationResult, RoutingReceipt
from .openai_qualifier import ProviderError, qualify
from .salesforce_client import Salesforce
from .slack_notifier import card, notify


class Router:
    def __init__(self, settings: Settings, ledger: Ledger, http: httpx.Client):
        self.settings = settings
        self.ledger = ledger
        self.http = http
        self.salesforce = Salesforce(settings, http)

    def route(self, lead: IncomingLeadWebhook, supplied_key: str) -> RoutingReceipt:
        key = supplied_key or identity(lead)
        mode = "mock" if self.settings.mock_mode else "live"
        storage_key = f"{mode}:{key}"
        fingerprint = digest(lead.model_dump_json())
        with self.ledger.claim(storage_key, fingerprint) as row:
            if row["receipt"]:
                cached = RoutingReceipt.model_validate_json(row["receipt"])
                return cached.model_copy(update={"status": "duplicate_skipped"})
            if row["state"] in {"qualifying", "notifying"}:
                raise NeedsReview
            if row["qualification"]:
                result = LeadQualificationResult.model_validate_json(row["qualification"])
            else:
                self.ledger.save(storage_key, "qualifying")
                try:
                    result = qualify(lead, self.settings, self.http)
                except ProviderError:
                    self.ledger.save(storage_key, "new")
                    raise
                except Exception as exc:
                    raise NeedsReview from exc
                self.ledger.save(storage_key, "qualified", qualification=result.model_dump_json())
            record_id = row["crm"]
            if not record_id:
                record_id = self.salesforce.upsert(lead, result)
                self.ledger.save(storage_key, "upserted", crm=record_id)
            slack = "skipped"
            payload = None
            if result.tier in {"hot", "warm"}:
                instance = (
                    self.settings.salesforce_instance_url or "https://salesforce.example.invalid"
                )
                payload = card(lead, result, record_id, instance)
                self.ledger.save(storage_key, "notifying")
                try:
                    slack = notify(payload, self.settings, self.http)
                except ProviderError:
                    self.ledger.save(storage_key, "upserted")
                    raise
                except Exception as exc:
                    raise NeedsReview from exc
            receipt = RoutingReceipt(
                status="routed",
                idempotency_key=key,
                mode=mode,
                qualification=result,
                salesforce_id=record_id,
                slack_status=slack,
            )
            self.ledger.save(
                storage_key,
                "complete",
                receipt=receipt.model_dump_json(),
                slack_payload=json.dumps(payload) if slack == "captured" else None,
            )
            return receipt
