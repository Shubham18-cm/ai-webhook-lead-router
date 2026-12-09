import json

import httpx
import pytest
import respx
from pydantic import SecretStr

from lead_router.config import Settings
from lead_router.models import IncomingLeadWebhook
from lead_router.openai_qualifier import ProviderError, mock_score
from lead_router.salesforce_client import Salesforce, retry_delay

URL = "https://demo.my.salesforce.com"
BASE = URL + "/services/data/v61.0/sobjects/Lead"
LEAD = IncomingLeadWebhook.model_validate_json(
    json.dumps(
        {
            "source": "web_form",
            "email": "a+test@example.com",
            "first_name": "A",
            "last_name": "Ray",
            "company": "North",
            "employees": 80,
            "message": "Request a demo",
            "submitted_at": "2026-01-01T00:00:00Z",
        }
    )
)
ROW = BASE + "/Email__c/a%2Btest%40example.com"
ID = "00Q123456789012ABC"


@pytest.fixture
def sf():
    config = Settings(
        _env_file=None,
        webhook_secret=SecretStr("w" * 32),
        mock_mode=False,
        salesforce_access_token=SecretStr("token"),
        salesforce_instance_url=URL,
        openai_api_key=SecretStr("test"),
        slack_webhook_url=SecretStr("https://hooks.slack.com/services/test"),
    )
    with httpx.Client() as http:
        waits = []
        yield Salesforce(config, http, waits.append), waits


@respx.mock
def test_throttle_then_outage_then_upsert(sf):
    client, waits = sf
    route = respx.patch(ROW).mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "9"}),
            httpx.Response(503),
            httpx.Response(201, json={"id": ID}),
        ]
    )
    assert client.upsert(LEAD, mock_score(LEAD)) == ID
    assert route.call_count == 3 and waits[0] >= 9 and waits[1] >= 2
    req = route.calls.last.request
    assert req.headers["authorization"] == "Bearer token"
    assert json.loads(req.content)["Email"] == LEAD.email
    assert b"a%2Btest%40example.com" in req.url.raw_path


@respx.mock
def test_legacy_204_resolves_id(sf):
    respx.patch(ROW).respond(204)
    respx.get(ROW).respond(200, json={"Id": ID})
    assert sf[0].upsert(LEAD, mock_score(LEAD)) == ID


@respx.mock
def test_post_fallback_includes_unique_key(sf):
    respx.patch(ROW).respond(405)
    post = respx.post(BASE).respond(201, json={"id": ID})
    assert sf[0].upsert(LEAD, mock_score(LEAD)) == ID
    assert json.loads(post.calls.last.request.content)["Email__c"] == LEAD.email


@respx.mock
def test_conflicting_post_reconciles_existing_lead(sf):
    respx.patch(ROW).respond(405)
    respx.post(BASE).respond(400, json=[{"errorCode": "DUPLICATE_VALUE"}])
    respx.get(ROW).respond(200, json={"Id": ID})
    respx.patch(BASE + "/" + ID).respond(204)
    assert sf[0].upsert(LEAD, mock_score(LEAD)) == ID


@pytest.mark.parametrize("code", [300, 400, 401, 403, 404])
@respx.mock
def test_permanent_error_never_creates_a_new_lead(sf, code):
    route = respx.patch(ROW).respond(code)
    with pytest.raises(ProviderError):
        sf[0].upsert(LEAD, mock_score(LEAD))
    assert route.call_count == 1 and not sf[1]


@respx.mock
def test_retry_exhaustion_and_invalid_id(sf):
    route = respx.patch(ROW).respond(503)
    with pytest.raises(ProviderError):
        sf[0].upsert(LEAD, mock_score(LEAD))
    assert route.call_count == 3
    route.respond(201, json={"id": "unexpected"})
    with pytest.raises(ProviderError):
        sf[0].upsert(LEAD, mock_score(LEAD))


@respx.mock
def test_long_retry_after_returns_for_later_delivery(sf):
    route = respx.patch(ROW).respond(429, headers={"Retry-After": "3600"})
    with pytest.raises(ProviderError):
        sf[0].upsert(LEAD, mock_score(LEAD))
    assert route.call_count == 1 and not sf[1]


def test_malformed_retry_header_uses_backoff():
    assert 1 <= retry_delay("invalid", 0) <= 1.25
