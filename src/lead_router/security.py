"""Sign exact HTTP bytes. When present, both delivery headers are authenticated."""

import hashlib
import hmac
import re
import time


class SignatureError(ValueError):
    pass


def sign(secret: str, body: bytes, timestamp: str = "", key: str = "") -> str:
    prefix = f"v1\n{timestamp}\n{key}\n".encode() if timestamp or key else b""
    return "sha256=" + hmac.new(secret.encode(), prefix + body, hashlib.sha256).hexdigest()


def verify(secret: str, body: bytes, signature: str, timestamp: str, key: str, window: int) -> None:
    if not re.fullmatch(r"(?:sha256=)?[0-9a-f]{64}", signature):
        raise SignatureError
    if key and not re.fullmatch(r"[A-Za-z0-9_.:@-]{1,128}", key):
        raise SignatureError
    if timestamp and not re.fullmatch(r"[0-9]{1,12}", timestamp):
        raise SignatureError
    if window and (not timestamp or abs(int(time.time()) - int(timestamp)) > window):
        raise SignatureError
    expected = sign(secret, body, timestamp, key)
    if not hmac.compare_digest(expected[7:], signature.removeprefix("sha256=")):
        raise SignatureError
