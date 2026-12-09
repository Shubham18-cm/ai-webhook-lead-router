import hashlib
import hmac

import pytest

from lead_router.security import SignatureError, sign, verify

SECRET = "k" * 32
BODY = '{"company":"Léa"}'.encode()


def test_wire_vector_is_standard_hmac(monkeypatch):
    monkeypatch.setattr("lead_router.security.time.time", lambda: 1000)
    expected = hmac.new(SECRET.encode(), b"v1\n1000\nlead-1\n" + BODY, hashlib.sha256).hexdigest()
    assert sign(SECRET, BODY, "1000", "lead-1") == "sha256=" + expected
    verify(SECRET, BODY, expected, "1000", "lead-1", 300)


@pytest.mark.parametrize(
    "change",
    [
        "signature",
        "missing",
        "timestamp",
        "key",
        "body",
        "future",
        "old",
        "nonascii",
        "key-control",
        "missing-time",
    ],
)
def test_rejected_envelopes(change, monkeypatch):
    monkeypatch.setattr("lead_router.security.time.time", lambda: 1000)
    ts = {"future": "1301", "old": "699", "missing-time": ""}.get(change, "1000")
    key, body = "k", BODY
    signature = sign(SECRET, body, ts, key)
    if change == "signature":
        signature = "f" * 64
    if change == "missing":
        signature = ""
    if change == "timestamp":
        ts = "1001"
    if change == "key":
        key = "other"
    if change == "body":
        body += b" "
    if change == "nonascii":
        signature = "é" * 64
    if change == "key-control":
        key = "line\nbreak"
    with pytest.raises(SignatureError):
        verify(SECRET, body, signature, ts, key, 300)


def test_raw_body_compatibility_requires_disabled_replay_window():
    signature = hmac.new(SECRET.encode(), BODY, hashlib.sha256).hexdigest()
    verify(SECRET, BODY, signature, "", "", 0)
    with pytest.raises(SignatureError):
        verify(SECRET, BODY, signature, "", "", 300)
