import hashlib
import hmac
import json
import time
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

from lead_router.api import MAX_BODY, create_app
from lead_router.cli import simulate_events
from lead_router.config import Settings
from lead_router.models import IncomingLeadWebhook
from lead_router.openai_qualifier import ProviderError
from lead_router.security import sign

ROOT = Path(__file__).parents[1]
FILE = ROOT / "data/sample_webhooks.json"
SAMPLE = json.loads(FILE.read_text())[0]
SECRET = "a" * 32


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        mock_mode=True,
        webhook_secret=SecretStr(SECRET),
        replay_window_seconds=300,
        database_path=tmp_path / "events.db",
    )


def signed(client, event=SAMPLE, key="", extra=None):
    raw = json.dumps(event).encode()
    ts = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "X-Webhook-Timestamp": ts,
        "X-Webhook-Signature": sign(SECRET, raw, ts, key),
    }
    if key:
        headers["X-Idempotency-Key"] = key
    return client.post("/webhooks/leads", content=raw, headers={**headers, **(extra or {})})


def test_mock_delivery_and_cached_receipt_after_restart(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/health").json() == {"status": "ok"}
        response = signed(client, key="lead-001")
        assert response.status_code == 200
        first = response.json()
        assert first["status"] == "routed" and first["slack_status"] == "captured"
    with TestClient(create_app(settings)) as client:
        second = signed(client, key="lead-001").json()
        assert second == {**first, "status": "duplicate_skipped"}
        assert signed(client, {**SAMPLE, "employees": 2}, key="lead-001").status_code == 409
        assert client.get("/stats").json() == {"unique_deliveries": 1, "by_state": {"complete": 1}}


@pytest.mark.parametrize(
    "changes",
    [
        {"source": "other"},
        {"source": None},
        {"employees": "32"},
        {"email": "invalid"},
        {"company": " "},
        {"unexpected": 1},
        {"submitted_at": "2026-01-01T00:00:00"},
    ],
)
def test_bad_input_has_no_side_effects(settings, changes):
    with TestClient(create_app(settings)) as client:
        response = signed(client, {**SAMPLE, **changes})
        assert response.status_code == 422 and SAMPLE["email"] not in response.text
        assert client.get("/stats").json()["unique_deliveries"] == 0


def test_ingress_guards(settings):
    with TestClient(create_app(settings)) as client:
        assert client.post("/webhooks/leads", content=b"bad json").status_code == 401
        assert client.post("/webhooks/leads", content=b"x" * (MAX_BODY + 1)).status_code == 413
        assert signed(client, extra={"Content-Type": "text/plain"}).status_code == 415
        assert signed(client, extra={"X-Webhook-Signature": "bad"}).status_code == 401
        assert client.get("/stats").json()["unique_deliveries"] == 0


def test_resume_after_crm_and_slack_failures(settings, monkeypatch):
    import lead_router.service as service

    calls = {"qualify": 0, "crm": 0, "notify": 0}
    normal = service.qualify

    def qualify(*args):
        calls["qualify"] += 1
        return normal(*args)

    def upsert(*args):
        calls["crm"] += 1
        if calls["crm"] == 1:
            raise ProviderError("Temporary CRM error")
        return "00Q123456789012ABC"

    def notify(*args):
        calls["notify"] += 1
        if calls["notify"] == 1:
            raise ProviderError("Rate limited")
        return "captured"

    monkeypatch.setattr(service, "qualify", qualify)
    monkeypatch.setattr(service.Salesforce, "upsert", upsert)
    monkeypatch.setattr(service, "notify", notify)
    with TestClient(create_app(settings)) as c:
        assert [signed(c).status_code for _ in range(4)] == [503, 503, 200, 200]
        assert calls == {"qualify": 1, "crm": 2, "notify": 2}


@pytest.mark.parametrize("method", ["qualify", "notify"])
def test_uncertain_delivery_requires_review_without_replay(settings, monkeypatch, method):
    calls = []

    def ambiguous(*args):
        calls.append(True)
        raise httpx.ReadTimeout("ambiguous")

    monkeypatch.setattr("lead_router.service." + method, ambiguous)
    with TestClient(create_app(settings)) as c:
        assert signed(c).status_code == 409
        assert signed(c).status_code == 409
        assert len(calls) == 1


def test_simulator_uses_actual_asgi_path_and_captures_cards(monkeypatch, tmp_path):
    import asyncio

    from typer.testing import CliRunner

    from lead_router.cli import cli

    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected outbound request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", forbidden)
    result = CliRunner().invoke(cli, ["simulate", "--input", str(FILE), "--mock"])
    assert result.exit_code == 0, result.output
    audit = json.loads(Path("output/routing_audit.json").read_text())
    assert audit == asyncio.run(simulate_events(FILE))
    assert len(audit["receipts"]) == 10 and len(audit["slack_payloads"]) == 6
    assert audit["stats"]["by_state"] == {"complete": 8}
    assert sum(r["status"] == "duplicate_skipped" for r in audit["receipts"]) == 2
    card = audit["slack_payloads"][0]["blocks"]
    assert "95" in card[0]["text"]["text"] and card[2]["text"]["type"] == "plain_text"
    assert audit["receipts"][0]["salesforce_id"] in card[-1]["elements"][0]["url"]
    assert not list(tmp_path.rglob("*.db"))


@respx.mock
def test_live_slack_receipt_and_rate_limit(settings):
    from lead_router.slack_notifier import notify

    url = "https://hooks.slack.com/services/example"
    config = settings.model_copy(update={"mock_mode": False, "slack_webhook_url": SecretStr(url)})
    route = respx.post(url).mock(side_effect=[httpx.Response(429), httpx.Response(200, text="ok")])
    with httpx.Client() as http:
        with pytest.raises(ProviderError):
            notify({"text": "test"}, config, http)
        assert notify({"text": "test"}, config, http) == "sent"
        assert route.call_count == 2


def test_no_unsigned_server_or_incomplete_live_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, webhook_secret=SecretStr("short"))
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            webhook_secret=SecretStr(SECRET),
            mock_mode=False,
            salesforce_access_token=None,
        )


def test_blueprint_wire_contracts_and_zapier_signer():
    def read(name):
        return json.loads((ROOT / "blueprints" / name).read_text())

    zap = read("zapier_webhook_mapping.json")
    nodes = zap["zaps"][0]["nodes"]
    assert zap["metadata"]["version"] == 2 and nodes["3"]["params"]["data"] == "{{2__body}}"
    from textwrap import indent

    code = nodes["2"]["params"]["code"]
    ns = {}
    exec("def step(input_data):\n" + indent(code, "    "), ns)
    result = ns["step"]({"lead_json": json.dumps(SAMPLE), "signing_secret": SECRET})
    frame = ("v1\n" + result["ts"] + "\n\n" + result["body"]).encode()
    assert (
        result["signature"]
        == "sha256=" + hmac.new(SECRET.encode(), frame, hashlib.sha256).hexdigest()
    )
    assert IncomingLeadWebhook.model_validate_json(result["body"]).source == "zapier"
    mk = read("make_com_scenario.json")["flow"]
    assert mk[2]["mapper"]["value"] == "v1\n{{2.ts}}\n\n{{1.lead_json}}"
    assert mk[3]["mapper"]["data"] == "{{1.lead_json}}"
    workflow = read("n8n_workflow.json")
    assert not workflow["active"]
    assert (
        len(workflow["connections"]) == 3 and workflow["nodes"][2]["parameters"]["action"] == "hmac"
    )


@respx.mock
def test_live_pipeline_with_cached_duplicate(settings):
    from lead_router.openai_qualifier import mock_score

    slack_url = "https://hooks.slack.com/services/local-test"
    instance = "https://demo.my.salesforce.com"
    cfg = settings.model_copy(
        update={
            "mock_mode": False,
            "openai_api_key": SecretStr("test"),
            "salesforce_instance_url": instance,
            "salesforce_access_token": SecretStr("test"),
            "slack_webhook_url": SecretStr(slack_url),
        }
    )
    lead = IncomingLeadWebhook.model_validate_json(json.dumps(SAMPLE))
    qualification = mock_score(lead)
    ai = respx.post("https://api.openai.com/v1/chat/completions").respond(
        200,
        json={
            "id": "chatcmpl-test",
            "model": "gpt-4o-mini",
            "object": "chat.completion",
            "created": 1,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": qualification.model_dump_json()},
                }
            ],
        },
    )
    sf = respx.patch(
        instance + "/services/data/v61.0/sobjects/Lead/Email__c/lead1%40example.com"
    ).respond(201, json={"id": "00Q123456789012ABC"})
    slack = respx.post(slack_url).respond(200, text="ok")
    with TestClient(create_app(cfg)) as client:
        receipt = signed(client).json()
        assert receipt["mode"] == "live" and receipt["slack_status"] == "sent"
        assert receipt["qualification"] == qualification.model_dump()
        assert signed(client).json() == {**receipt, "status": "duplicate_skipped"}
        assert [ai.call_count, sf.call_count, slack.call_count] == [1, 1, 1]
        assert len(json.loads(slack.calls.last.request.content)["blocks"]) == 5


def test_returns_provider_requested_wait(settings, monkeypatch):
    def throttled(*args):
        raise ProviderError("Salesforce retry budget exceeded", 180)

    monkeypatch.setattr("lead_router.service.Salesforce.upsert", throttled)
    with TestClient(create_app(settings)) as client:
        reply = signed(client)
        assert reply.status_code == 503 and reply.headers["Retry-After"] == "180"
