from datetime import UTC
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, field_validator

Text = Annotated[str, Field(min_length=1, max_length=200)]
Tier = Literal["hot", "warm", "cold", "disqualified"]


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)


class IncomingLeadWebhook(Contract):
    source: Literal["web_form", "make_com", "zapier", "n8n"]
    email: EmailStr
    first_name: Annotated[str, Field(min_length=1, max_length=40)]
    last_name: Annotated[str, Field(min_length=1, max_length=80)]
    company: Text
    message: Annotated[str, Field(min_length=1, max_length=6000)]
    employees: Annotated[int, Field(ge=1, le=10000000)]
    submitted_at: AwareDatetime

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value: str) -> str:
        return value.lower()

    @field_validator("submitted_at")
    @classmethod
    def normalize_time(cls, value):
        return value.astimezone(UTC)


class LeadQualificationResult(Contract):
    icp_score: Annotated[int, Field(ge=0, le=100)]
    tier: Tier
    intent: Text
    reasoning: Annotated[
        str, Field(min_length=1, max_length=1200, description="Short business rationale")
    ]
    draft_reply_subject: Text
    draft_reply_body: Annotated[str, Field(min_length=1, max_length=2500)]
    recommended_action: Text


class RoutingReceipt(Contract):
    status: Literal["routed", "duplicate_skipped"]
    idempotency_key: str
    mode: Literal["mock", "live"]
    qualification: LeadQualificationResult
    salesforce_id: str
    slack_status: Literal["captured", "sent", "skipped"]
