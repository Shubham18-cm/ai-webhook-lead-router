import httpx

from .config import Settings
from .models import IncomingLeadWebhook, LeadQualificationResult
from .openai_qualifier import ProviderError


def card(lead: IncomingLeadWebhook, result: LeadQualificationResult, record_id: str, instance: str):
    def section(value):
        return {
            "type": "section",
            "text": {"type": "plain_text", "text": value[:2900], "emoji": False},
        }

    return {
        "text": f"{result.tier.capitalize()} lead ready for review",
        "blocks": [
            {
                "type": "header",
                "text": {
                    "type": "plain_text",
                    "text": f"{result.tier.upper()} lead · {result.icp_score}/100",
                },
            },
            section(
                f"{lead.first_name} {lead.last_name} at {lead.company}\nIntent: {result.intent}"
            ),
            section(f"Draft: {result.draft_reply_subject}\n{result.draft_reply_body[:700]}"),
            section(f"Next step: {result.recommended_action}"),
            {
                "type": "actions",
                "elements": [
                    {
                        "type": "button",
                        "text": {"type": "plain_text", "text": "View Salesforce Lead"},
                        "action_id": "open_lead",
                        "url": f"{instance.rstrip('/')}/lightning/r/Lead/{record_id}/view",
                    }
                ],
            },
        ],
    }


def notify(payload, settings: Settings, http: httpx.Client):
    if settings.mock_mode:
        return "captured"
    response = http.post(settings.slack_webhook_url.get_secret_value(), json=payload)
    if 400 <= response.status_code < 500 and response.status_code != 408:
        raise ProviderError("Slack declined the alert")
    if response.status_code != 200 or response.text.strip() != "ok":
        raise ValueError("Slack delivery requires reconciliation")
    return "sent"
