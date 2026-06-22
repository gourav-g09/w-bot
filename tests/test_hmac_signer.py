"""Tests for the tc-lms HMAC request signer (matches the Java algorithm).

The HMAC key is the base64-DECODED channel secret (tc-lms uses the decrypted
raw bytes as the key; the secret is shared as their base64 encoding).
"""

from __future__ import annotations

import base64
import hashlib
import hmac

from app.services.clients.hmac_signer import build_signature, signed_headers

# A valid base64 secret (the tc-lms integration-test "TB" channel secret).
SECRET_B64 = "SjQVttwLPQgZcn7cyq8mU1YRY6uTfhx8XhYIgM/8doI="
API_KEY = "98d5c824-ef60-4c4d-b08e-a59071391cd8"


def _expected(secret_b64: str, message: str) -> str:
    key = base64.b64decode(secret_b64)
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def test_get_signature_omits_body() -> None:
    sig = build_signature(
        api_key=API_KEY, secret=SECRET_B64, uri="/offers?clientId=5", timestamp="100"
    )
    assert sig == _expected(SECRET_B64, f"{API_KEY}|/offers?clientId=5|100")


def test_post_signature_includes_body() -> None:
    body = '{"clientId":5}'
    sig = build_signature(
        api_key=API_KEY, secret=SECRET_B64, uri="/clients", timestamp="100", body=body
    )
    assert sig == _expected(SECRET_B64, f"{API_KEY}|/clients|100|{body}")


def test_key_is_base64_decoded_not_raw_utf8() -> None:
    # Guards the bug we fixed: signing with the raw utf-8 secret is wrong.
    sig = build_signature(
        api_key=API_KEY, secret=SECRET_B64, uri="/x", timestamp="1"
    )
    wrong = hmac.new(
        SECRET_B64.encode("utf-8"), f"{API_KEY}|/x|1".encode(), hashlib.sha256
    ).hexdigest()
    assert sig != wrong


def test_signed_headers_shape() -> None:
    headers = signed_headers(
        api_key=API_KEY, secret=SECRET_B64, uri="/clients", timestamp="100", body="{}"
    )
    assert set(headers) == {"x-api-key", "x-timestamp", "x-signature"}
    assert headers["x-api-key"] == API_KEY
    assert headers["x-timestamp"] == "100"
    assert len(headers["x-signature"]) == 64  # hex digest
