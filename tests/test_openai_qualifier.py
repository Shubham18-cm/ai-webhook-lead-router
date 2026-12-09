import json
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr, ValidationError

from lead_router.config import Settings
from lead_router.models import IncomingLeadWebhook, LeadQualificationResult
from lead_router.openai_qualifier import mock_score, qualify

SAMPLES = json.loads((Path(__file__).parents[1] / "data/sample_webhooks.json").read_text())
LEADS = [IncomingLeadWebhook.model_validate_json(json.dumps(x)) for x in SAMPLES]
ENDPOINT = "https://api.openai.com/v1/chat/completions"


def config():
    return Settings(
        _env_file=None,
        mock_mode=False,
        webhook_secret=SecretStr("k" * 32),
        openai_api_key=SecretStr("test"),
        salesforce_instance_url="https://example.my.salesforce.com",
        salesforce_access_token=SecretStr("test"),
        slack_webhook_url=SecretStr("https://hooks.slack.com/services/test"),
    )


def completion(content=None, refusal=None, finish="stop"):
    return {
        "id": "chatcmpl-sample",
        "object": "chat.completion",
        "model": "gpt-4o-mini",
        "created": 1,
        "choices": [
            {
                "index": 0,
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content, "refusal": refusal},
            }
        ],
    }


@pytest.mark.parametrize("lead", LEADS[:8])
def test_mock_qualifier_is_deterministic_and_local(lead):
    with httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("Outbound I/O"))) as http:
        settings = config().model_copy(update={"mock_mode": True})
        assert qualify(lead, settings, http) == mock_score(lead)


@pytest.mark.parametrize("code", [429, 503])
@respx.mock
def test_structured_output_retry_and_privacy(code):
    result = mock_score(LEADS[0])
    route = respx.post(ENDPOINT).mock(
        side_effect=[
            httpx.Response(
                code, headers={"Retry-After": "0.01"}, json={"error": {"message": "temporary"}}
            ),
            httpx.Response(200, json=completion(result.model_dump_json())),
        ]
    )
    with httpx.Client() as http:
        assert qualify(LEADS[0], config(), http) == result
    request = json.loads(route.calls.last.request.content)
    schema = request["response_format"]["json_schema"]
    assert schema["strict"] is True and schema["schema"]["additionalProperties"] is False
    assert request["response_format"]["type"] == "json_schema" and route.call_count == 2
    assert LEADS[0].email not in request["messages"][1]["content"]


@pytest.mark.parametrize(
    "reply", [completion(refusal="declined"), completion("{}"), completion("{}", finish="length")]
)
@respx.mock
def test_refusal_incomplete_or_invalid_output(reply):
    respx.post(ENDPOINT).respond(200, json=reply)
    with httpx.Client() as http, pytest.raises(ValueError):
        qualify(LEADS[0], config(), http)


@pytest.mark.parametrize(
    "changes",
    [
        {"icp_score": 101},
        {"icp_score": -1},
        {"icp_score": "75"},
        {"tier": "urgent"},
        {"extra": "field"},
        {"draft_reply_body": ""},
    ],
)
def test_strict_result_contract(changes):
    with pytest.raises(ValidationError):
        LeadQualificationResult.model_validate({**mock_score(LEADS[0]).model_dump(), **changes})
