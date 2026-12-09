import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lead_router.idempotency import Busy, Conflict, Ledger, identity
from lead_router.models import IncomingLeadWebhook


def test_persists_across_restarts_and_releases_on_error(tmp_path):
    path = tmp_path / "events.db"
    ledger = Ledger(path)
    with pytest.raises(RuntimeError), ledger.claim("k", "fingerprint"):
        ledger.save("k", "qualified", qualification="{}")
        raise RuntimeError
    with Ledger(path).claim("k", "fingerprint") as row:
        assert row["qualification"] == "{}" and row["state"] == "qualified"
    with pytest.raises(Conflict), ledger.claim("k", "changed"):
        pass


def test_concurrent_connections_share_one_owner(tmp_path):
    path = tmp_path / "events.db"
    first, second = Ledger(path), Ledger(path)
    ready, release = threading.Event(), threading.Event()

    def hold():
        with first.claim("k", "h"):
            ready.set()
            assert release.wait(5)
            first.save("k", "complete", receipt="{}")

    with ThreadPoolExecutor() as pool:
        task = pool.submit(hold)
        assert ready.wait(2)
        try:
            with pytest.raises(Busy), second.claim("k", "h"):
                pass
        finally:
            release.set()
        task.result()
    with second.claim("k", "h") as row:
        assert row["receipt"] == "{}"
    assert second.stats() == {"complete": 1}


def test_fallback_key_normalizes_email_and_utc_day():
    sample = json.loads((Path(__file__).parents[1] / "data/sample_webhooks.json").read_text())[0]

    def key(**changes):
        lead = IncomingLeadWebhook.model_validate_json(json.dumps({**sample, **changes}))
        return identity(lead)

    assert key() == key(email=sample["email"].upper(), submitted_at="2026-12-10T00:10:00+15:00")
    assert key() != key(source="zapier")
    assert key() != key(submitted_at="2026-12-10T00:00:00Z")
