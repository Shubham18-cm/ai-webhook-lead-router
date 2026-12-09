import asyncio
import json
import secrets
import tempfile
import time
from pathlib import Path
from typing import Annotated

import httpx
import typer
import uvicorn
from pydantic import SecretStr
from rich.console import Console
from rich.table import Table

from .api import create_app
from .config import Settings
from .security import sign

cli = typer.Typer(no_args_is_help=True)


@cli.command()
def serve(port: Annotated[int, typer.Option(min=1, max=65535)] = 8000, host: str = "127.0.0.1"):
    """Serve signed webhook requests."""
    uvicorn.run("lead_router.api:app", host=host, port=port)


async def simulate_events(path: Path):
    events = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(events, list):
        raise ValueError("Expected a JSON array of webhook objects")
    with tempfile.TemporaryDirectory() as tmp:
        secret = secrets.token_hex(32)
        settings = Settings(
            mock_mode=True,
            webhook_secret=SecretStr(secret),
            database_path=Path(tmp) / "preview.db",
            replay_window_seconds=300,
        )
        app = create_app(settings)
        receipts = []
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            ) as client,
        ):
            for number, event in enumerate(events, 1):
                body = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode()
                timestamp = str(int(time.time()))
                reply = await client.post(
                    "/webhooks/leads",
                    content=body,
                    headers={
                        "Content-Type": "application/json",
                        "X-Webhook-Timestamp": timestamp,
                        "X-Webhook-Signature": sign(secret, body, timestamp),
                    },
                )
                if reply.status_code != 200:
                    raise ValueError(
                        f"Event {number} returned HTTP {reply.status_code}: {reply.text}"
                    )
                receipts.append(reply.json())
            return {
                "mode": "mock",
                "receipts": receipts,
                "stats": (await client.get("/stats")).json(),
                "slack_payloads": app.state.router.ledger.captures(),
            }


@cli.command()
def simulate(
    input: Annotated[Path, typer.Option(exists=True, dir_okay=False, readable=True)],
    mock: Annotated[bool, typer.Option("--mock", help="Acknowledge isolated simulation")] = False,
):
    """Run an isolated, signed end-to-end simulation and write a JSON audit."""
    if not mock:
        raise typer.BadParameter("Use --mock for local simulation")
    try:
        audit = asyncio.run(simulate_events(input))
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    table = Table("Delivery", "Status", "Tier", "ICP", "Slack", title="Lead routing audit")
    for idx, receipt in enumerate(audit["receipts"], 1):
        q = receipt["qualification"]
        table.add_row(
            str(idx), receipt["status"], q["tier"], str(q["icp_score"]), receipt["slack_status"]
        )
    target = Path("output/routing_audit.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False, encoding="utf-8") as f:
        stage = Path(f.name)
        try:
            json.dump(audit, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.close()
            stage.replace(target)
        finally:
            stage.unlink(missing_ok=True)
    Console().print(table)
    typer.echo(
        f"{len(audit['receipts'])} deliveries | {audit['stats']['unique_deliveries']} unique | "
        f"{len(audit['slack_payloads'])} Slack previews | {target}"
    )


def main():
    cli()
