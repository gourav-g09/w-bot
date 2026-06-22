"""user-service (KYC) client.

The bot reuses the existing user-service REST API:

* ``resolve_user_id``  — phone -> userId (a new internal resolver endpoint;
  see plan dependency #3 — does not exist yet, so the HTTP impl tolerates 404).
* ``get_kyc_status``   — ``GET /kyc/AADHAAR_WITH_PAN`` (hdr ``userId``) ->
  ``KycRequest.status``; ``AUTHORIZED`` is the loan gate.
* ``init_digilocker``  — ``POST /digilocker/initialize`` (hdr ``userId``, body
  ``{returnUrl}``) -> hosted DigiLocker URL the user opens in WhatsApp.
* ``get_kyc_address``  — verified address used to drive the tc-lms OVD bridge.

Auth: ``APIKEY`` header + ``userId``/``versionCode`` headers. Localhost/internal
calls bypass auth on the service side.
"""

from __future__ import annotations

import abc
import base64
import re
from dataclasses import dataclass

import httpx

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)

AUTHORIZED = "AUTHORIZED"
KYC_TYPE = "AADHAAR_WITH_PAN"
# KycProofType values (see user-service KycRequestType). AADHAAR_WITH_PAN needs both.
PROOF_AADHAAR = "AADHAAR"
PROOF_PAN = "PAN"


class BackendResultError(RuntimeError):
    """A user-service ApiResult returned a non-success ``result`` code (HTTP 200)."""

    def __init__(self, code: str | None, description: str | None = None) -> None:
        self.code = code
        self.description = description
        super().__init__(f"user-service result {code}: {description}")


@dataclass(frozen=True)
class DigiLockerInit:
    """Result of initiating a DigiLocker session."""

    url: str | None = None
    sequence_id: str | None = None
    kyc_status: str | None = None


@dataclass(frozen=True)
class KycAddress:
    """Verified KYC address, fed into the tc-lms OVD address (the loan gate)."""

    doc_ref_id: str | None = None
    address_line1: str | None = None
    address_line2: str | None = None
    pin_code: str | None = None
    state: str | None = None
    district: str | None = None


@dataclass(frozen=True)
class WhatsAppLoginResult:
    """Result of a passwordless WhatsApp login (verify step).

    ``token`` + ``andid`` must be echoed as headers on subsequent authenticated
    calls (the session token is bound to its ``andid``).
    """

    token: str
    andid: str
    user_id: str


@dataclass(frozen=True)
class EkycInit:
    """Result of creating the eKYC request (sequenceId + the PAN proof vendor).

    ``status`` is the request-level KYC status the create endpoint echoes back
    (e.g. ``AUTHORIZED`` when there's nothing left to verify) — used to recognise
    an already-done KYC for which DigiLocker would return no URL.
    """

    sequence_id: str | None = None
    pan_vendor_type: str | None = None
    status: str | None = None


@dataclass(frozen=True)
class KycStatus:
    """KYC request status + which proof types are already on the request.

    ``proof_types`` lets the journey branch: AADHAAR present but PAN missing →
    ask for PAN; neither → send the DigiLocker link; status AUTHORIZED → done.
    """

    status: str | None = None
    proof_types: frozenset[str] = frozenset()

    def has(self, proof_type: str) -> bool:
        return proof_type in self.proof_types


class UserServiceClient(abc.ABC):
    """Contract for the KYC backend."""

    @abc.abstractmethod
    async def resolve_user_id(self, phone: str) -> str | None:
        """Resolve a phone number to a user-service userId (None if unknown)."""

    @abc.abstractmethod
    async def send_whatsapp_login_otp(self, phone: str) -> None:
        """Register the phone if new, then send a passwordless sign-in OTP over SMS."""

    @abc.abstractmethod
    async def whatsapp_login_verify(
        self, phone: str, otp: str
    ) -> WhatsAppLoginResult | None:
        """Confirm the OTP; return the 24h session token + andid + userId (None if invalid)."""

    @abc.abstractmethod
    async def get_kyc_status(
        self,
        user_id: str,
        sequence_id: str | None = None,
        *,
        token: str | None = None,
        andid: str | None = None,
    ) -> KycStatus:
        """Return the KYC request status + proof types present (``KycStatus``)."""

    @abc.abstractmethod
    async def is_consent_given(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        """Whether the user has already accepted the KYC consent/TnC."""

    @abc.abstractmethod
    async def record_consent(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        """Record the user's KYC consent in the backend (POST /kyc/consent)."""

    @abc.abstractmethod
    async def create_kyc_request(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> EkycInit:
        """Create (or fetch) the eKYC request → ``sequenceId`` + PAN vendor type.

        ``digilocker/initialize`` rejects a request without a sequenceId, so this
        must run first (mirrors the web's POST /kyc/EKYC/{type}).
        """

    @abc.abstractmethod
    async def validate_pan(
        self,
        user_id: str,
        pan: str,
        *,
        sequence_id: str | None,
        vendor_type: str | None,
        token: str | None = None,
        andid: str | None = None,
    ) -> str | None:
        """Submit + validate the PAN proof (POST /ekyc/pan/validate); return status."""

    @abc.abstractmethod
    async def init_digilocker(
        self,
        user_id: str,
        return_url: str,
        *,
        sequence_id: str | None = None,
        token: str | None = None,
        andid: str | None = None,
    ) -> DigiLockerInit:
        """Start a DigiLocker session and return the hosted URL to open."""

    @abc.abstractmethod
    async def get_kyc_address(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> KycAddress | None:
        """Return the user's verified address (for the OVD bridge)."""


def _unwrap(payload: object) -> dict:
    """Pull the data object out of a possibly ``ApiResult``-wrapped response."""

    if not isinstance(payload, dict):
        return {}
    for key in ("data", "result", "response"):
        inner = payload.get(key)
        if isinstance(inner, dict):
            return inner
    return payload


SUCCESS_RESULTS = {"1000", "SUCCESS"}
PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")


def normalize_pan(pan: str) -> str | None:
    """Uppercase + strip a PAN; return None if it isn't a valid PAN format."""

    cleaned = "".join((pan or "").split()).upper()
    return cleaned if PAN_RE.match(cleaned) else None


def _encode_pan(pan: str) -> str:
    """base64(PAN) — the encoding the web sends as ``encodedPanNumber``."""

    return base64.b64encode(pan.upper().encode("utf-8")).decode("ascii")


def _proof_types(data: dict) -> frozenset[str]:
    """Extract the set of proof types present on a KYC request response."""

    proofs = data.get("proofs")
    if not isinstance(proofs, list):
        return frozenset()
    types = {
        str(p.get("type") or p.get("proofType"))
        for p in proofs
        if isinstance(p, dict) and (p.get("type") or p.get("proofType"))
    }
    return frozenset(types)


def _national_phone(phone: str) -> str:
    """Normalize to the 10-digit national number user-service expects.

    user-service validates phone against ``^[0-9]{10}$``, so the WhatsApp number
    with a country code (e.g. ``919971664162``) must be stripped to its last 10
    digits (``9971664162``).
    """

    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    return digits[-10:] if len(digits) > 10 else digits


def _result_code(payload: object) -> str | None:
    """The ApiResult ``result`` code as a string, if present (e.g. "1000")."""

    if isinstance(payload, dict) and payload.get("result") is not None:
        return str(payload["result"])
    return None


def _check_result(payload: object) -> bool:
    """True if the response is an ApiResult success (or carries no result code).

    user-service returns HTTP 200 with a business ``result`` code — success is
    either ``"1000"`` or ``"SUCCESS"`` depending on the endpoint; failures carry
    e.g. 3109 (invalid device) / 9000 (error). HTTP status alone is not enough.
    """

    code = _result_code(payload)
    return code is None or code.upper() in SUCCESS_RESULTS


def _parse_user_id(resp: httpx.Response) -> str | None:
    """Extract a userId from the resolver response.

    Tolerates the gateway shape ``{"userId": ...}`` and a bare-string body
    (direct user-service call). Empty / ``"null"`` => unknown (None).
    """

    try:
        body = resp.json()
    except ValueError:
        body = resp.text
    if isinstance(body, dict):
        value = body.get("userId") or body.get("id")
    else:
        value = body
    if value is None:
        return None
    value = str(value).strip().strip('"')
    if not value or value.lower() == "null":
        return None
    return value


class HttpUserServiceClient(UserServiceClient):
    """Real user-service client over httpx."""

    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self._http = http
        self._base = settings.user_service_base_url.rstrip("/")
        self._settings = settings

    def _headers(
        self,
        user_id: str | None = None,
        *,
        token: str | None = None,
        andid: str | None = None,
    ) -> dict[str, str]:
        headers = {
            "APIKEY": self._settings.user_service_api_key,
            "versionCode": str(self._settings.user_service_version_code),
        }
        if user_id is not None:
            headers["userId"] = user_id
        # Through the public gateway, auth is by the WhatsApp session token (bound
        # to its andid); the gateway derives userId from the token.
        if token is not None:
            headers["token"] = token
        if andid is not None:
            headers["andid"] = andid
        return headers

    async def resolve_user_id(self, phone: str) -> str | None:
        # Public resolver via the gateway: GET /user/by-phone/{phone}. The gateway
        # wraps the user-service bare-string body as {"userId": ...}; a direct
        # user-service call returns the bare string. Empty / "null" => unknown.
        try:
            resp = await self._http.get(
                f"{self._base}/user/by-phone/{_national_phone(phone)}",
                headers=self._headers(),
            )
            if resp.status_code == 404:
                logger.warning("resolve_user_id_not_found", phone=phone)
                return None
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.error("resolve_user_id_failed", phone=phone, error=str(exc))
            return None
        return _parse_user_id(resp)

    async def send_whatsapp_login_otp(self, phone: str) -> None:
        resp = await self._http.post(
            f"{self._base}/whatsapp/login/otp",
            headers=self._headers(andid=self._settings.wa_gateway_andid),
            json={"phoneNumber": _national_phone(phone)},
        )
        resp.raise_for_status()
        payload = resp.json()
        if not _check_result(payload):
            code = _result_code(payload)
            desc = payload.get("description") if isinstance(payload, dict) else None
            logger.error("whatsapp_login_otp_failed", phone=phone, result=code, description=desc)
            raise BackendResultError(code, desc)
        logger.info("whatsapp_login_otp_sent", phone=phone)

    async def whatsapp_login_verify(
        self, phone: str, otp: str
    ) -> WhatsAppLoginResult | None:
        resp = await self._http.post(
            f"{self._base}/whatsapp/login/verify",
            headers=self._headers(andid=self._settings.wa_gateway_andid),
            json={"phoneNumber": _national_phone(phone), "otp": otp},
        )
        resp.raise_for_status()
        payload = resp.json()
        if not _check_result(payload):
            code = _result_code(payload)
            desc = payload.get("description") if isinstance(payload, dict) else None
            logger.warning("whatsapp_login_verify_failed", phone=phone, result=code, description=desc)
            return None
        data = _unwrap(payload)
        token = data.get("token")
        andid = data.get("andid")
        user_id = data.get("userId") or data.get("id")
        if not token or not andid or not user_id:
            logger.warning("whatsapp_login_verify_incomplete", phone=phone)
            return None
        return WhatsAppLoginResult(token=token, andid=andid, user_id=user_id)

    async def get_kyc_status(
        self,
        user_id: str,
        sequence_id: str | None = None,
        *,
        token: str | None = None,
        andid: str | None = None,
    ) -> KycStatus:
        try:
            resp = await self._http.get(
                f"{self._base}/kyc/{KYC_TYPE}",
                headers=self._headers(user_id, token=token, andid=andid),
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.error("get_kyc_status_failed", user_id=user_id, error=str(exc))
            return KycStatus()
        data = _unwrap(resp.json())
        return KycStatus(status=data.get("status"), proof_types=_proof_types(data))

    async def is_consent_given(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        try:
            resp = await self._http.get(
                f"{self._base}/kyc/consent",
                params={"initiatedFrom": "NORMAL"},
                headers=self._headers(user_id, token=token, andid=andid),
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.warning("kyc_consent_status_failed", user_id=user_id, error=str(exc))
            return False
        data = _unwrap(resp.json())
        # KycConsentResponse carries `displayCkycConsent`: True => the consent
        # screen should be shown (NOT yet accepted); False => already accepted.
        # So consent is "given" exactly when displayCkycConsent is False.
        return data.get("displayCkycConsent") is False

    async def record_consent(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        # Fetch the current TnC versions, then POST consent acceptance.
        tnc_version = wallet_tnc_version = None
        try:
            tnc = await self._http.get(
                f"{self._base}/kyc/tnc",
                headers=self._headers(user_id, token=token, andid=andid),
            )
            if tnc.status_code < 400:
                td = _unwrap(tnc.json())
                tnc_version = td.get("kycTncVersion") or td.get("tncVersion") or td.get("version")
                wallet_tnc_version = td.get("walletTncVersion")
        except httpx.HTTPError as exc:
            logger.warning("kyc_tnc_fetch_failed", user_id=user_id, error=str(exc))
        body: dict[str, Any] = {"ckycConsentAccepted": True}
        if tnc_version is not None:
            body["kycTncVersion"] = tnc_version
        if wallet_tnc_version is not None:
            body["walletTncVersion"] = wallet_tnc_version
        resp = await self._http.post(
            f"{self._base}/kyc/consent",
            headers=self._headers(user_id, token=token, andid=andid),
            json=body,
        )
        resp.raise_for_status()
        ok = _check_result(resp.json())
        logger.info("kyc_consent_recorded", user_id=user_id, tnc_version=tnc_version, ok=ok)
        return ok

    async def create_kyc_request(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> EkycInit:
        # POST /kyc/EKYC/{type}?initiatedFrom=NORMAL — startKycRequestProcess creates
        # the eKYC request and returns it with a sequenceId (the web's postEkycInfo).
        resp = await self._http.post(
            f"{self._base}/kyc/EKYC/{KYC_TYPE}",
            params={"initiatedFrom": "NORMAL"},
            headers=self._headers(user_id, token=token, andid=andid),
            json={},
        )
        resp.raise_for_status()
        data = _unwrap(resp.json())
        seq = data.get("sequenceId") or data.get("requestId")
        vendor = None
        vendors = (data.get("kycVendorDetails") or {}).get("panProofVendorTypeList")
        if isinstance(vendors, list) and vendors:
            vendor = vendors[0]
        logger.info("kyc_request_created", user_id=user_id, sequence_id=seq,
                    status=data.get("status"), pan_vendor=vendor)
        return EkycInit(
            sequence_id=str(seq) if seq is not None else None,
            pan_vendor_type=vendor,
            status=data.get("status"),
        )

    async def validate_pan(
        self,
        user_id: str,
        pan: str,
        *,
        sequence_id: str | None,
        vendor_type: str | None,
        token: str | None = None,
        andid: str | None = None,
    ) -> str | None:
        body: dict[str, Any] = {
            "encodedPanNumber": _encode_pan(pan),
            "type": KYC_TYPE,
        }
        # Only send kycVendorType when we actually have one — the backend rejects
        # an empty string ("cannot coerce \"\" to KycVendorType").
        if vendor_type:
            body["kycVendorType"] = vendor_type
        if sequence_id is not None:
            body["sequenceId"] = int(sequence_id) if str(sequence_id).isdigit() else sequence_id
        resp = await self._http.post(
            f"{self._base}/ekyc/pan/validate",
            headers=self._headers(user_id, token=token, andid=andid),
            json=body,
        )
        resp.raise_for_status()
        raw = resp.json()
        # Raw response logged (like digilocker_init_raw) to pin the real field shape
        # on stage3 — PAN-validate returned no recognised status field in testing.
        logger.info("pan_validate_raw", user_id=user_id, status_code=resp.status_code, body=raw)
        data = _unwrap(raw)
        status = (
            data.get("status")
            or data.get("kycStatus")
            or data.get("kycRequestStatus")
            or (raw.get("status") if isinstance(raw, dict) else None)
        )
        logger.info("pan_validated", user_id=user_id, status=status)
        return status

    async def init_digilocker(
        self,
        user_id: str,
        return_url: str,
        *,
        sequence_id: str | None = None,
        token: str | None = None,
        andid: str | None = None,
    ) -> DigiLockerInit:
        payload: dict[str, Any] = {"returnUrl": return_url}
        if sequence_id is not None:
            # API expects a numeric sequenceId (Long); pass int when possible.
            payload["sequenceId"] = int(sequence_id) if str(sequence_id).isdigit() else sequence_id
        resp = await self._http.post(
            f"{self._base}/digilocker/initialize",
            headers=self._headers(user_id, token=token, andid=andid),
            json=payload,
        )
        resp.raise_for_status()
        body = resp.json()
        logger.info("digilocker_init_raw", status=resp.status_code, body=body, return_url=return_url)
        data = _unwrap(body)
        seq = data.get("sequenceId") or data.get("clientId") or data.get("requestId")
        # ``url`` is absent when there's nothing to start (e.g. KYC already AUTHORIZED),
        # so don't assume it — the journey only sends a link when a url is present.
        return DigiLockerInit(
            url=data.get("url"),
            sequence_id=str(seq) if seq is not None else None,
            kyc_status=data.get("kycStatus"),
        )

    async def get_kyc_address(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> KycAddress | None:
        try:
            resp = await self._http.get(
                f"{self._base}/user/kycdata/userid",
                params={"userId": user_id},
                headers=self._headers(user_id, token=token, andid=andid),
            )
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            logger.error("get_kyc_address_failed", user_id=user_id, error=str(exc))
            return None
        data = _unwrap(resp.json())
        return KycAddress(
            doc_ref_id=data.get("docRefId") or data.get("aadhaarRefId"),
            address_line1=data.get("addressLine1") or data.get("address"),
            address_line2=data.get("addressLine2"),
            pin_code=data.get("pinCode") or data.get("postalCode"),
            state=data.get("state"),
            district=data.get("district"),
        )


class FakeUserServiceClient(UserServiceClient):
    """In-process fake for local boot + tests.

    Stateful: ``init_digilocker`` records the user as "pending"; tests call
    :meth:`mark_authorized` to simulate the user finishing KYC on the web page.
    Seed ``authorized`` with userIds to model a repeat (Path B) user.
    """

    def __init__(self, authorized: set[str] | None = None) -> None:
        self._authorized: set[str] = set(authorized or ())
        self._consent: set[str] = set()
        self._aadhaar: set[str] = set()
        self._pan: set[str] = set()
        self.digilocker_calls: list[tuple[str, str]] = []
        self.otp_requests: list[str] = []
        self.consent_calls: list[str] = []

    def mark_authorized(self, user_id: str) -> None:
        """Simulate full KYC done (both Aadhaar + PAN proofs in)."""
        self._authorized.add(user_id)

    def mark_aadhaar_done(self, user_id: str) -> None:
        """Simulate the user finishing the DigiLocker (Aadhaar) step."""
        self._aadhaar.add(user_id)

    async def resolve_user_id(self, phone: str) -> str | None:
        return f"U{phone}"

    async def send_whatsapp_login_otp(self, phone: str) -> None:
        self.otp_requests.append(phone)

    async def whatsapp_login_verify(
        self, phone: str, otp: str
    ) -> WhatsAppLoginResult | None:
        if not otp:
            return None
        return WhatsAppLoginResult(
            token=f"TOKEN-{phone}", andid=f"WA_{phone}", user_id=f"U{phone}"
        )

    async def get_kyc_status(
        self,
        user_id: str,
        sequence_id: str | None = None,
        *,
        token: str | None = None,
        andid: str | None = None,
    ) -> KycStatus:
        proofs: set[str] = set()
        if user_id in self._authorized or user_id in self._aadhaar:
            proofs.add(PROOF_AADHAAR)
        if user_id in self._authorized or user_id in self._pan:
            proofs.add(PROOF_PAN)
        authorized = user_id in self._authorized or {PROOF_AADHAAR, PROOF_PAN} <= proofs
        return KycStatus(
            status=AUTHORIZED if authorized else "PROOF_REQUIRED",
            proof_types=frozenset(proofs),
        )

    async def is_consent_given(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        return user_id in self._consent

    async def record_consent(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> bool:
        self._consent.add(user_id)
        self.consent_calls.append(user_id)
        return True

    async def create_kyc_request(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> EkycInit:
        return EkycInit(sequence_id=f"SEQ-{user_id}", pan_vendor_type="FAKE_VENDOR")

    async def validate_pan(
        self,
        user_id: str,
        pan: str,
        *,
        sequence_id: str | None,
        vendor_type: str | None,
        token: str | None = None,
        andid: str | None = None,
    ) -> str | None:
        if normalize_pan(pan) is None:
            return "DECLINED"
        self._pan.add(user_id)
        both = user_id in self._aadhaar or user_id in self._authorized
        return AUTHORIZED if both else "PROOF_REQUIRED"

    async def init_digilocker(
        self,
        user_id: str,
        return_url: str,
        *,
        sequence_id: str | None = None,
        token: str | None = None,
        andid: str | None = None,
    ) -> DigiLockerInit:
        self.digilocker_calls.append((user_id, return_url))
        # Mirror the real API: digilocker/initialize returns a NON-numeric DigiLocker
        # client-id (not the numeric eKYC sequenceId). The journey must NOT adopt
        # this as kyc_sequence_id — PAN validate needs the numeric eKYC seq.
        return DigiLockerInit(
            url=f"https://kyc.example.test/digilocker/{user_id}",
            sequence_id=f"digilocker_{user_id}",
            kyc_status="SESSION_INITIALIZED",
        )

    async def get_kyc_address(
        self, user_id: str, *, token: str | None = None, andid: str | None = None
    ) -> KycAddress | None:
        return KycAddress(
            doc_ref_id=f"DOC-{user_id}",
            address_line1="1 Test Street",
            pin_code="560001",
            state="Karnataka",
            district="Bengaluru",
        )
