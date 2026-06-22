"""HMAC request signing for the tc-lms channel auth.

Ports ``cc.truecredits.truecreditlms.commons.security.AuthenticationService``
exactly so the Python client's signature matches what the Java
``ChannelAuthenticationFilter`` recomputes:

* string-to-sign = ``join("|", apiKey, uri, timestamp[, body])`` — the ``body``
  element is appended only for requests that carry one (POST/PUT);
* signature = lower-case **hex** of ``HmacSHA256(key, string_to_sign)``;
* headers = ``X-API-KEY``, ``X-TIMESTAMP`` (epoch **seconds**), ``X-SIGNATURE``.

The HMAC ``key`` is the **base64-decoded** channel secret. tc-lms stores the
secret AES-encrypted, decrypts it to raw bytes, and uses those bytes directly as
the HMAC key; the secret is shared/seeded as the **base64 encoding** of those
bytes (e.g. the integration tests' ``SjQV…doI=``). So ``secret`` here is that
base64 string and we decode it back to the raw key bytes.

``uri`` MUST include the query string (e.g. ``/offers?clientId=5``), matching the
Java ``getRequestURIWithQueryString()``. The server enforces a tight timestamp
window (±1s) and a 10s TTL, so the caller's clock must be in sync.
"""

from __future__ import annotations

import base64
import hashlib
import hmac


def _key_bytes(secret: str) -> bytes:
    """The raw HMAC key: the base64-decoded channel secret."""

    return base64.b64decode(secret)


def build_signature(
    *, api_key: str, secret: str, uri: str, timestamp: str, body: str = ""
) -> str:
    """Return the lower-case hex HMAC-SHA256 signature for a request."""

    parts = [api_key, uri, timestamp]
    if body:
        parts.append(body)
    message = "|".join(parts)
    return hmac.new(
        _key_bytes(secret), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def signed_headers(
    *, api_key: str, secret: str, uri: str, timestamp: str, body: str = ""
) -> dict[str, str]:
    """Build the three channel-auth headers for a signed request."""

    return {
        "x-api-key": api_key,
        "x-timestamp": timestamp,
        "x-signature": build_signature(
            api_key=api_key, secret=secret, uri=uri, timestamp=timestamp, body=body
        ),
    }
