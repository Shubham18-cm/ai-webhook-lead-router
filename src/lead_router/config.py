from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)
    mock_mode: bool = True
    webhook_secret: SecretStr
    replay_window_seconds: int = Field(300, ge=0, le=86400)
    database_path: Path = Path("output/router.db")
    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-4o-mini"
    salesforce_instance_url: str = ""
    salesforce_access_token: SecretStr | None = None
    slack_webhook_url: SecretStr | None = None

    @model_validator(mode="after")
    def check_configuration(self):
        if len(self.webhook_secret.get_secret_value().encode()) < 32:
            raise ValueError("WEBHOOK_SECRET needs at least 32 bytes")
        if not self.mock_mode:
            for secret in (
                self.openai_api_key,
                self.salesforce_access_token,
                self.slack_webhook_url,
            ):
                if not secret or not secret.get_secret_value().strip():
                    raise ValueError("Configure OpenAI, Salesforce and Slack before live routing")
            sf = urlsplit(self.salesforce_instance_url)
            if (
                sf.scheme != "https"
                or not sf.hostname
                or sf.username
                or sf.password
                or sf.path.strip("/")
                or sf.query
                or sf.fragment
            ):
                raise ValueError("SALESFORCE_INSTANCE_URL must be an HTTPS origin")
            slack = urlsplit(self.slack_webhook_url.get_secret_value())
            if (
                slack.scheme != "https"
                or slack.hostname not in {"hooks.slack.com", "hooks.slack-gov.com"}
                or not slack.path.startswith("/services/")
                or slack.username
                or slack.password
            ):
                raise ValueError("Configure a Slack incoming webhook URL")
        return self
