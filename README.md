# AI Webhook Lead Router

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688)
![Tests](https://img.shields.io/badge/tests-pytest-0A78AD)
![License](https://img.shields.io/badge/license-MIT-197547)

A personal project by **Shubham Sonawale**.

The lead intake service accepts a signed B2B inquiry, qualifies it, upserts a Salesforce Lead and alerts sales in Slack when a prospect qualifies as hot or warm. Every accepted delivery has a durable receipt. A repeated delivery returns the original qualification, CRM ID and alert outcome. Reply suggestions are drafts for a sales representative to review.

## Four-command demo

From the extracted project directory, with Python 3.11 or newer installed:

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m lead_router simulate --input data/sample_webhooks.json --mock
python -m pytest -q
```

Alternatively, `uv sync --locked --extra dev` installs the locked dependency set. Both `lead-router` and `python -m lead_router` expose the same CLI.

The simulation signs each event with an ephemeral secret and passes it through the actual FastAPI endpoint using an in-process HTTP transport. Its SQLite database is temporary. Results, including the Slack Block Kit cards, are written atomically to `output/routing_audit.json`. The mock integration path requires zero provider keys.

| Sample outcome | Count |
|---|---:|
| Inbound deliveries | 10 |
| Unique Salesforce Lead IDs, all synthetic | 8 |
| Hot / warm / cold / disqualified | 2 / 4 / 1 / 1 |
| Slack cards captured | 6 |
| Cached duplicate receipts | 2 |

The terminal summary reads `10 deliveries | 8 unique | 6 Slack previews | output/routing_audit.json`. Deliveries 9 and 10 replay earlier inputs. Their cached alert status describes the original delivery.

## Architecture

```mermaid
flowchart TD
    A["Signed lead webhook"] --> B["HMAC and replay check"]
    B --> C["Validate lead contract"]
    C --> D["Claim SQLite delivery"]
    D -->|Completed| E["Return cached receipt"]
    D -->|New| F["Qualify and checkpoint"]
    F --> G["Upsert Salesforce Lead"]
    G -->|Hot or warm| H["Send Slack review card"]
    G -->|Cold or disqualified| I["Save routing receipt"]
    H --> I
    D -->|Interrupted| J["Resume or flag for review"]
```

`api.py` owns the HTTP boundary. `service.py` coordinates the ledger and three provider adapters. Each provider has a local mock implementation. Source identities and event times are stable across retries.

## Serve a webhook locally

Create a fresh `.env` from `.env.example` and set `WEBHOOK_SECRET` to at least 32 bytes. For a new checkout, the following generates a random secret without printing it. Set `MOCK_MODE=true` for the local server.

```bash
python - <<'PY'
from pathlib import Path
from secrets import token_hex
with Path(".env").open("x") as out:
    out.write(Path(".env.example").read_text().replace("WEBHOOK_SECRET=\n",
                                                       f"WEBHOOK_SECRET={token_hex(32)}\n"))
PY
python -m lead_router serve --port 8000
```

In a second Terminal, open the same project directory and activate `.venv`. This example independently signs the exact bytes passed to curl. Sending it again with a fresh timestamp and the same body demonstrates `duplicate_skipped`.

```bash
body='{"source":"web_form","email":"maya@example.com","first_name":"Maya","last_name":"Rao","company":"Northline","employees":800,"message":"We have budget for a pilot.","submitted_at":"2026-12-09T09:10:00Z"}'
ts=$(date +%s)
sig=$(python - "$ts" "$body" <<'PY'
import hashlib, hmac, sys
from dotenv import dotenv_values
secret = dotenv_values(".env")["WEBHOOK_SECRET"].encode()
frame = ("v1\n" + sys.argv[1] + "\n\n" + sys.argv[2]).encode()
print("sha256=" + hmac.new(secret, frame, hashlib.sha256).hexdigest())
PY
)
curl -i http://127.0.0.1:8000/webhooks/leads -H 'Content-Type: application/json' \
  -H "X-Webhook-Timestamp: $ts" -H "X-Webhook-Signature: $sig" --data-binary "$body"
```

### Wire contract

Send UTF-8 JSON with a maximum request size of 64 KiB. The schema requires `source`, `email`, `first_name`, `last_name`, `company`, `employees`, `message` and a timezone-aware `submitted_at`. Source values are `web_form`, `make_com`, `zapier` and `n8n`. Employee count is an integer. Unknown fields and coercion from string counts are rejected. The validated qualification contains ICP score, tier, intent, business rationale, draft subject/body and recommended action. See the [contracts](src/lead_router/models.py) and [sample requests](data/sample_webhooks.json).

The signature is a lowercase SHA-256 HMAC hex digest, optionally prefixed with `sha256=`. When either optional header is supplied, sign the following bytes in order:

```text
UTF8("v1\n" + timestamp + "\n" + idempotency_key + "\n") + raw_request_bytes
```

Here `\n` denotes one LF byte. Use an empty string for each absent header. The timestamp is Unix time in whole seconds. The optional idempotency key permits 1–128 ASCII letters, digits and `_.:@-`. A fresh timestamp can be used for the same event. With the replay window set to zero and both headers omitted, the signature covers the raw body alone. Keep the default window for network-facing deployments. Sign once after serialization and send the identical bytes.

| Route or response | Meaning |
|---|---|
| `GET /health` | Process liveness |
| `GET /stats` | Aggregate unique delivery counts by durable state |
| `GET /docs` | Interactive API documentation |
| `POST /webhooks/leads` → 200 | `routed` or `duplicate_skipped` with qualification, CRM ID, mode and Slack status |
| 401 / 413 / 415 / 422 | Signature or time check failed / body too large / unsupported media type / invalid contract |
| 409 | Existing key belongs to a different normalized payload, or a provider outcome needs review |
| 503 | Busy delivery, unavailable ledger, or downstream failure. Honor `Retry-After`; correct permanent provider configuration errors before retrying. |

### Recovery and operating limits

The fallback key is SHA-256 over lowercased email, source and UTC submission date, joined with `|`. Use a stable `X-Idempotency-Key` per event when a lead can submit several different inquiries in one day. A full normalized-payload fingerprint detects accidental key reuse. Mock and live delivery keys occupy separate namespaces.

SQLite uses WAL and short transactions. A bounded set of OS file locks serializes requests for a key across local workers. Workers hold no SQLite write transaction during network requests. A competing request may receive a retryable 503 while the first is still working. Run workers on **one host with a shared local database and lock directory**. For multi-host service, migrate the claim/checkpoint mechanism to shared transactional storage.

| Last durable state | Redelivery behavior |
|---|---|
| `new` | Start qualification |
| `qualifying` | Previous model outcome is uncertain or unusable. Hold for operator review. |
| `qualified` | Reuse saved AI output and retry the external-ID upsert |
| `upserted` | Reuse the Salesforce ID and finish notification or receipt |
| `notifying` | Slack may have accepted the message. Hold for operator review. |
| `complete` | Return cached results without provider calls |

No transaction spans SQLite and an external API. If the process dies after a remote effect, the journal preserves that uncertainty. For a held event, pause workers, back up the database and check provider history by event time, lead and CRM ID. Reset `qualifying` to `new` or `notifying` to `upserted` only after confirming that another model call or alert is appropriate. Keep ambiguous cases held. Deleting a delivery discards its duplicate protection. Provider-level retries can occur within a single attempt.

## Live integrations

1. **OpenAI.** Provide a key and a model supporting Chat Completions Structured Outputs. The adapter submits a strict JSON Schema, checks completion/refusal status and validates the response with Pydantic. The SDK permits two retries on transient failures including 429 and 5xx. The model receives the contact's first name, company, workforce size and inquiry text. Free-form inquiries can themselves contain personal information. [Structured Outputs](https://developers.openai.com/api/docs/guides/structured-outputs)
2. **Salesforce.** On Lead, create a text field with internal name `Email__c` and enable **External ID** and **Unique**. Backfill normalized emails on existing records. Grant the integration user Lead read/create/update and field access. The adapter PATCHes `/services/data/v61.0/sobjects/Lead/Email__c/{encoded_email}`. A 204 triggers an ID lookup. A 405 enables POST fallback using the same unique field. A uniqueness collision triggers lookup and update by canonical record ID. Throttling, server errors and transport failures use a maximum of three attempts with jitter. Long server-requested waits return control to the sender. Supply a current bearer token through your secret manager; token renewal belongs to the deployment. [Salesforce external-ID upsert](https://developer.salesforce.com/docs/platform/api-rest/guide/resources-sobject-upsert-patch.html)
3. **Slack.** Install an incoming webhook in the intended sales channel. Hot and warm leads produce cards with score, intent, CRM link, suggested action and draft reply. User/model strings render as plain text. Accepted leads of every tier receive CRM records. Incoming webhook delivery can be ambiguous after a timeout, so an uncertain alert is held for review. [Slack incoming webhooks](https://docs.slack.dev/messaging/sending-messages-using-incoming-webhooks/)
4. Set `MOCK_MODE=false`, start with a Salesforce sandbox and a test Slack channel, and send an authorized test inquiry. Keep a stable database path across restarts. Put TLS, rate limits and access controls for operational endpoints at the reverse proxy. Restrict the database, backups and audit files to the service account. Their contents include contact information and reply drafts.

## Workflow blueprints

Each template uses a single serialized body for signing and transmission, a fresh timestamp, and the server's fallback delivery key. Set your HTTPS router URL in the final HTTP step. The placeholder domain is deliberately unroutable. Restrict each trigger to trusted senders; keep signing material and the destination under the workflow owner's control. Account-specific connections, secret bindings and provider-side test runs are required after import.

| Platform | Import and configure |
|---|---|
| **Make.com** | Create a blank scenario → **Import blueprint** → choose [make_com_scenario.json](blueprints/make_com_scenario.json). Create/rebind the custom webhook and enable webhook API-key authentication. Supply a string field `lead_json` containing the complete serialized lead with `source=make_com`. Bind the HMAC key in the HTTP header expression using a restricted team binding named `WEBHOOK_SECRET`. The HTTP module sends the raw string. Run once with a sample before scheduling. |
| **n8n** | **Import from File** → choose [n8n_workflow.json](blueprints/n8n_workflow.json). This is a subworkflow. Call it from a trusted parent workflow with one lead object per item. It sets `source=n8n`, encodes each item and uses the Crypto node's SHA256 HMAC action. Supply the signing secret through an allowed secret expression; the template uses `$env.WEBHOOK_SECRET` for trusted self-hosted installations. On a host restricting environment access, bind the node's secret through the host's supported secrets integration. |
| **Zapier** | For Classic Zap JSON import on an eligible Team or Enterprise account, import [zapier_webhook_mapping.json](blueprints/zapier_webhook_mapping.json). Rebind Catch Hook, Run Python and Custom Request, then map a trusted input string `lead_json`. Set `signing_secret` in the Code step through a restricted binding. Send the signed step's `body` as raw request data with its `ts` and `signature` header values. Where JSON import is unavailable, recreate the same three steps using the code and mappings in the file. |

Automation platform editors and exports can expose mapped secret values to collaborators. Control editor access and strip credentials before sharing an edited template. Blueprint checks cover JSON structure and signing conventions; hosted import and tenant execution require the target accounts. [Make blueprints](https://help.make.com/blueprints) · [n8n import/export](https://docs.n8n.io/workflows/export-import/) · [Zapier workflow import](https://help.zapier.com/hc/en-us/articles/8496308481933-Import-and-export-Zaps-in-your-Team-or-Enterprise-account)

## Environment reference

| Variable | Default | Purpose |
|---|---|---|
| `MOCK_MODE` | `true` | Switch all three adapters together |
| `WEBHOOK_SECRET` | Required to serve | Shared signing secret, at least 32 bytes; simulation generates its own |
| `REPLAY_WINDOW_SECONDS` | `300` | Allowed past/future skew in seconds; zero disables the timestamp requirement |
| `DATABASE_PATH` | `output/router.db` | Persistent local ledger; configure a durable volume in production |
| `OPENAI_API_KEY` | Required live | OpenAI credential |
| `OPENAI_MODEL` | `gpt-4o-mini` | Structured Outputs model |
| `SALESFORCE_INSTANCE_URL` | Required live | HTTPS org origin, e.g. `https://your-domain.my.salesforce.com` |
| `SALESFORCE_ACCESS_TOKEN` | Required live | Salesforce REST bearer token |
| `SLACK_WEBHOOK_URL` | Required live | Incoming webhook URL for the sales channel |

## Verification

```bash
ruff check .
pytest -v
python -m lead_router simulate --input data/sample_webhooks.json --mock
```

CI exercises Python 3.11 and 3.12. Tests use FastAPI TestClient, isolated SQLite databases and RESPX provider responses. They cover HMAC framing, strict validation, duplicate recovery across restarts, concurrent claims, structured output errors, retry limits, Salesforce fallback and Slack delivery uncertainty.

[MIT license](LICENSE)
