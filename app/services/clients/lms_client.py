"""tc-lms (loan) client.

Drives the loan happy path against the existing tc-lms REST API, signed with the
channel HMAC (see :mod:`app.services.clients.hmac_signer`):

* ``resolve_or_create_client`` — ``POST /clients`` (idempotent on channelClientId)
  -> internal clientId.
* ``ensure_ovd_address``       — the OVD bridge: ``POST /clients/{id}/ovds`` +
  ``POST /clients/{id}/address`` so eligibility's active-OVD-address check passes.
  (Plan dependency #2 — may instead be owned by an external sync.)
* ``submit_loan_application``  — ``POST /loan-applications`` -> eligibility.
* ``get_offers`` / ``accept_offer`` — ``GET /offers`` / ``PUT /offers/{id}``.

The exact request/response shapes are best-effort pending live verification;
live calls are gated behind ``backends_enabled`` and tests use the fake.
"""

from __future__ import annotations

import abc
import json
import time
from dataclasses import dataclass, field

import httpx

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.clients.hmac_signer import signed_headers
from app.services.clients.user_service_client import KycAddress

logger = get_logger(__name__)

INCOMPLETE_KYC = "INCOMPLETE_KYC"


@dataclass(frozen=True)
class Offer:
    """A loan offer with its disbursement bounds."""

    offer_id: str
    min_amount: int
    max_amount: int


@dataclass(frozen=True)
class LoanApplicationResult:
    """Outcome of submitting a loan application."""

    eligible: bool
    eligibility_codes: list[str] = field(default_factory=list)
    loan_application_id: str | None = None


class LmsClient(abc.ABC):
    """Contract for the loan backend."""

    @abc.abstractmethod
    async def resolve_or_create_client(
        self, channel_client_id: str, *, phone: str | None = None
    ) -> str:
        """Return the tc-lms internal clientId, creating the Client if needed."""

    @abc.abstractmethod
    async def ensure_ovd_address(
        self, client_id: str, address: KycAddress | None
    ) -> None:
        """Ensure an active OVD address exists on the Client (the loan gate)."""

    @abc.abstractmethod
    async def submit_loan_application(self, client_id: str) -> LoanApplicationResult:
        """Submit a loan application and return its eligibility outcome."""

    @abc.abstractmethod
    async def get_offers(self, client_id: str) -> list[Offer]:
        """Return the offers available to the client."""

    @abc.abstractmethod
    async def accept_offer(
        self, client_id: str, offer_id: str, taken_amount: int
    ) -> None:
        """Accept ``offer_id`` for ``taken_amount`` (stops before disbursal)."""


def _as_list(payload: object, *keys: str) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in (*keys, "data", "result"):
            inner = payload.get(key)
            if isinstance(inner, list):
                return inner
            if isinstance(inner, dict):
                return _as_list(inner, *keys)
    return []


class HttpLmsClient(LmsClient):
    """Real tc-lms client over httpx with per-request HMAC signing."""

    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self._http = http
        self._base = settings.lms_base_url.rstrip("/")
        self._settings = settings

    def _sign(self, uri: str, body: str = "") -> dict[str, str]:
        return signed_headers(
            api_key=self._settings.lms_api_key,
            secret=self._settings.lms_signing_secret,
            uri=uri,
            timestamp=str(int(time.time())),
            body=body,
        )

    async def _post(self, path: str, payload: dict) -> httpx.Response:
        body = json.dumps(payload, separators=(",", ":"))
        resp = await self._http.post(
            f"{self._base}{path}",
            content=body,
            headers={**self._sign(path, body), "content-type": "application/json"},
        )
        resp.raise_for_status()
        return resp

    async def resolve_or_create_client(
        self, channel_client_id: str, *, phone: str | None = None
    ) -> str:
        # POST /clients is idempotent on channelClientId (returns the existing id).
        resp = await self._post(
            "/clients", {"channelClientId": channel_client_id, "phoneNo": phone}
        )
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("clientId") or data.get("id") or data)
        return str(data)

    async def ensure_ovd_address(
        self, client_id: str, address: KycAddress | None
    ) -> None:
        if address is None:
            logger.warning("ovd_address_missing", client_id=client_id)
            return
        await self._post(
            f"/clients/{client_id}/ovds",
            {"docRefId": address.doc_ref_id, "docType": "AADHAAR"},
        )
        await self._post(
            f"/clients/{client_id}/address",
            {
                "addressType": "OVD",
                "docRefId": address.doc_ref_id,
                "addressLine1": address.address_line1,
                "addressLine2": address.address_line2,
                "postalCode": address.pin_code,
                "state": address.state,
                "district": address.district,
            },
        )

    async def submit_loan_application(self, client_id: str) -> LoanApplicationResult:
        resp = await self._post(
            "/loan-applications",
            {
                "clientId": int(client_id) if str(client_id).isdigit() else client_id,
                "loanProductId": self._settings.lms_loan_product_id,
                "principal": self._settings.loan_default_principal,
                "numberOfRepayments": self._settings.loan_default_num_repayments,
            },
        )
        data = resp.json() if resp.content else {}
        codes = [
            str(c)
            for c in _as_list(data, "eligibilityCodes", "eligibility")
        ]
        return LoanApplicationResult(
            eligible=not codes,
            eligibility_codes=codes,
            loan_application_id=str(
                (data or {}).get("loanApplicationId") or ""
            )
            or None,
        )

    async def get_offers(self, client_id: str) -> list[Offer]:
        uri = "/offers"
        resp = await self._http.get(
            f"{self._base}{uri}",
            headers={**self._sign(uri), "clientId": str(client_id)},
        )
        resp.raise_for_status()
        offers = []
        for item in _as_list(resp.json(), "offers"):
            if not isinstance(item, dict):
                continue
            offers.append(
                Offer(
                    offer_id=str(item.get("offerId") or item.get("id")),
                    min_amount=int(item.get("minDisbursementAmount") or 0),
                    max_amount=int(item.get("maxDisbursementAmount") or 0),
                )
            )
        return offers

    async def accept_offer(
        self, client_id: str, offer_id: str, taken_amount: int
    ) -> None:
        uri = f"/offers/{offer_id}"
        body = json.dumps({"takenAmount": taken_amount}, separators=(",", ":"))
        resp = await self._http.put(
            f"{self._base}{uri}",
            content=body,
            headers={
                **self._sign(uri, body),
                "clientId": str(client_id),
                "content-type": "application/json",
            },
        )
        resp.raise_for_status()


class TrueBalanceLmsClient(LmsClient):
    """PRIMARY loan client — drives the loan through truebalance-api.

    truebalance-api owns client registration + the OVD bridge
    (``TrueCreditsService.checkClientStatus`` → ``registerOvds``) and calls tc-lms
    underneath, so the bot does NOT touch tc-lms directly or sign HMAC. Auth is a
    plaintext ``userId`` header (the user-service userId) + context headers — the
    "client id" in this interface IS that userId.

    * ``ensure_ovd_address`` → ``GET /loan-offerings`` (triggers the OVD bridge +
      client activation server-side; the verified address is fetched there, so
      the ``address`` arg is unused).
    * ``get_offers``  → ``GET /loan-applications/offers``.
    * ``accept_offer``→ ``PUT /loan-applications/offers/{id}`` with selectedAmount.
    """

    def __init__(self, http: httpx.AsyncClient, settings: Settings) -> None:
        self._http = http
        self._base = settings.truebalance_base_url.rstrip("/")
        self._settings = settings
        self._counter = 0

    def _headers(self, user_id: str) -> dict[str, str]:
        # globalTxId must vary per request; derive deterministically (no random
        # in case this runs under a deterministic harness) from a counter.
        self._counter += 1
        return {
            "userId": user_id,
            "andid": self._settings.truebalance_andid,
            "platform": self._settings.truebalance_platform,
            "versionCode": str(self._settings.user_service_version_code),
            "globalTxId": f"wa-{user_id}-{self._counter}",
        }

    async def resolve_or_create_client(
        self, channel_client_id: str, *, phone: str | None = None
    ) -> str:
        # truebalance-api keys by userId; no separate client id to create.
        return channel_client_id

    async def ensure_ovd_address(
        self, client_id: str, address: KycAddress | None
    ) -> None:
        # GET /loan-offerings triggers checkClientStatus -> OVD registration +
        # client activation server-side. The address arg is unused (fetched there).
        resp = await self._http.get(
            f"{self._base}/loan-offerings", headers=self._headers(client_id)
        )
        resp.raise_for_status()

    async def submit_loan_application(self, client_id: str) -> LoanApplicationResult:
        # No explicit submit in truebalance-api; eligibility surfaces as offers.
        return LoanApplicationResult(eligible=True)

    async def get_offers(self, client_id: str) -> list[Offer]:
        resp = await self._http.get(
            f"{self._base}/loan-applications/offers",
            headers=self._headers(client_id),
        )
        resp.raise_for_status()
        offers = []
        for item in _as_list(resp.json(), "offers"):
            if not isinstance(item, dict) or item.get("taken") or item.get("unavailable"):
                continue
            offers.append(
                Offer(
                    offer_id=str(item.get("id") or item.get("offerId")),
                    min_amount=int(item.get("minDisbursementAmount") or 0),
                    max_amount=int(item.get("maxDisbursementAmount") or 0),
                )
            )
        return offers

    async def accept_offer(
        self, client_id: str, offer_id: str, taken_amount: int
    ) -> None:
        resp = await self._http.put(
            f"{self._base}/loan-applications/offers/{offer_id}",
            headers=self._headers(client_id),
            json={"selectedAmount": taken_amount},
        )
        resp.raise_for_status()


class FakeLmsClient(LmsClient):
    """In-process fake for local boot + tests.

    By default eligibility passes only after :meth:`ensure_ovd_address` runs,
    modelling the OVD-address gate. Set ``require_ovd=False`` or pre-mark a
    client to skip it. Set ``eligibility_codes`` to force a rejection.
    """

    def __init__(
        self,
        *,
        require_ovd: bool = True,
        offer: Offer | None = None,
        eligibility_codes: list[str] | None = None,
    ) -> None:
        self._require_ovd = require_ovd
        self._offer = offer or Offer(offer_id="OFFER-1", min_amount=10000, max_amount=100000)
        self._forced_codes = eligibility_codes
        self._ovd_done: set[str] = set()
        self.accepted: list[tuple[str, str, int]] = []

    async def resolve_or_create_client(
        self, channel_client_id: str, *, phone: str | None = None
    ) -> str:
        return f"C{channel_client_id}"

    async def ensure_ovd_address(
        self, client_id: str, address: KycAddress | None
    ) -> None:
        self._ovd_done.add(client_id)

    async def submit_loan_application(self, client_id: str) -> LoanApplicationResult:
        if self._forced_codes is not None:
            codes = self._forced_codes
        elif self._require_ovd and client_id not in self._ovd_done:
            codes = [INCOMPLETE_KYC]
        else:
            codes = []
        return LoanApplicationResult(eligible=not codes, eligibility_codes=codes)

    async def get_offers(self, client_id: str) -> list[Offer]:
        return [self._offer]

    async def accept_offer(
        self, client_id: str, offer_id: str, taken_amount: int
    ) -> None:
        self.accepted.append((client_id, offer_id, taken_amount))
