"""Real-backend smoke test for the KYC + loan journey (layers 1-3).

Exercises each backend call in isolation, bottom-up, so a failure points at one
leg instead of the whole journey. Each STAGE is a layer-1 probe (one client call,
printed); running them in order is the layer-2/3 journey smoke.

    Stage A  resolve_user_id(phone)              [identity]
    Stage B  get_kyc_status(userId)              [KYC read]
    Stage C  init_digilocker(...) + re-check     [KYC handoff + write->read]
    Stage D  resolve_or_create_client / OVD      [loan setup + OVD bridge]
    Stage E  submit_loan_application             [eligibility]
    Stage F  get_offers + accept_offer           [loan happy path]

Runs against the in-process FAKES by default (safe, no creds). Point it at real
services with BACKENDS_ENABLED=true + the URLs/creds in .env, or force fakes with
--fake. Stage C pauses for you to finish KYC on a real phone (skip with
--no-pause); in fake mode it auto-simulates completion.

    # safe demo against fakes
    python scripts/smoke_backends.py --fake

    # live, with a known test user (skips the resolver if it isn't built yet)
    BACKENDS_ENABLED=true python scripts/smoke_backends.py --phone 917027551702 --userid U123

Layer-1 curl equivalents (user-service bypasses auth on localhost):
    curl -s localhost:8061/kyc/AADHAAR_WITH_PAN -H "userId: <U>" -H "APIKEY: x" | jq .status
    curl -s -X POST localhost:8061/digilocker/initialize -H "userId: <U>" -H "APIKEY: x" \
         -H "content-type: application/json" -d '{"returnUrl":"https://x/kyc/return?u=..&t=.."}' | jq
(tc-lms must be signed within its ±1s window — use Stage D/F here, not hand curl.)
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

# Make `app` importable when run as `python scripts/smoke_backends.py`.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import httpx  # noqa: E402

from app.core.config import get_settings  # noqa: E402
from app.services.clients.lms_client import (  # noqa: E402
    INCOMPLETE_KYC,
    FakeLmsClient,
    LmsClient,
    TrueBalanceLmsClient,
)
from app.services.clients.user_service_client import (  # noqa: E402
    AUTHORIZED,
    FakeUserServiceClient,
    HttpUserServiceClient,
    UserServiceClient,
)

def _mark(ok: bool) -> str:
    return "\033[32m✔ PASS\033[0m" if ok else "\033[31m✗ FAIL\033[0m"


class Smoke:
    def __init__(
        self, user: UserServiceClient, lms: LmsClient, *, phone: str, userid: str | None
    ) -> None:
        self.user = user
        self.lms = lms
        self.phone = phone
        self.userid = userid
        self.client_id: str | None = None
        self.offer = None
        self.results: list[tuple[str, bool, str]] = []

    def _record(self, stage: str, ok: bool, detail: str) -> None:
        self.results.append((stage, ok, detail))
        print(f"  {_mark(ok)}  {stage}: {detail}")

    async def stage_a_identity(self) -> bool:
        print("\nStage A — resolve identity (phone -> userId)")
        if self.userid:
            self._record("A", True, f"using provided userId={self.userid}")
            return True
        try:
            self.userid = await self.user.resolve_user_id(self.phone)
        except Exception as exc:  # noqa: BLE001
            self._record("A", False, f"resolve_user_id raised: {exc}")
            return False
        ok = self.userid is not None
        self._record(
            "A", ok, f"userId={self.userid}" if ok else "no userId (resolver missing? pass --userid)"
        )
        return ok

    async def stage_b_kyc_read(self) -> str | None:
        print("\nStage B — read KYC status")
        try:
            status = await self.user.get_kyc_status(self.userid)
        except Exception as exc:  # noqa: BLE001
            self._record("B", False, f"get_kyc_status raised: {exc}")
            return None
        self._record("B", status is not None, f"status={status}")
        return status

    async def stage_c_kyc_handoff(self, no_pause: bool) -> bool:
        print("\nStage C — DigiLocker handoff + re-check")
        s = get_settings()
        token = "smoke-token"
        return_url = (
            f"{s.bot_public_base_url.rstrip('/')}{s.kyc_return_path}"
            f"?u={self.phone}&t={token}"
        )
        try:
            init = await self.user.init_digilocker(self.userid, return_url)
        except Exception as exc:  # noqa: BLE001
            self._record("C", False, f"init_digilocker raised: {exc}")
            return False
        print(f"      DigiLocker URL: {init.url}")
        print(f"      return URL    : {return_url}")

        # Simulate completion in fake mode; otherwise wait for a real human.
        if isinstance(self.user, FakeUserServiceClient):
            self.user.mark_authorized(self.userid)
            print("      [fake] auto-marked AUTHORIZED")
        elif not no_pause:
            input("      >>> open the URL on a phone, finish KYC, then press Enter <<< ")

        status = await self.user.get_kyc_status(self.userid, init.sequence_id)
        ok = status == AUTHORIZED
        self._record("C", ok, f"status now={status}")
        return ok

    async def stage_d_loan_setup(self) -> bool:
        print("\nStage D — tc-lms client + OVD bridge")
        try:
            self.client_id = await self.lms.resolve_or_create_client(
                self.userid, phone=self.phone
            )
            address = await self.user.get_kyc_address(self.userid)
            await self.lms.ensure_ovd_address(self.client_id, address)
        except Exception as exc:  # noqa: BLE001
            self._record("D", False, f"setup raised: {exc}")
            return False
        self._record("D", True, f"clientId={self.client_id} (OVD pushed)")
        return True

    async def stage_e_eligibility(self) -> bool:
        print("\nStage E — submit loan application (eligibility)")
        try:
            result = await self.lms.submit_loan_application(self.client_id)
        except Exception as exc:  # noqa: BLE001
            self._record("E", False, f"submit raised: {exc}")
            return False
        if result.eligible:
            self._record("E", True, "ELIGIBLE")
            return True
        if INCOMPLETE_KYC in result.eligibility_codes:
            # Expected gate until the OVD bridge (dep #2) is wired — not a bug.
            self._record(
                "E", False, f"{INCOMPLETE_KYC} (expected until OVD bridge lands)"
            )
        else:
            self._record("E", False, f"ineligible: {result.eligibility_codes}")
        return False

    async def stage_f_offer_accept(self, amount: int | None) -> bool:
        print("\nStage F — offers + accept")
        try:
            offers = await self.lms.get_offers(self.client_id)
        except Exception as exc:  # noqa: BLE001
            self._record("F", False, f"get_offers raised: {exc}")
            return False
        if not offers:
            self._record("F", False, "no offers returned")
            return False
        offer = offers[0]
        take = amount if amount and offer.min_amount <= amount <= offer.max_amount else offer.min_amount
        print(f"      offer {offer.offer_id}: ₹{offer.min_amount:,}–₹{offer.max_amount:,}; taking ₹{take:,}")
        try:
            await self.lms.accept_offer(self.client_id, offer.offer_id, take)
        except Exception as exc:  # noqa: BLE001
            self._record("F", False, f"accept_offer raised: {exc}")
            return False
        self._record("F", True, f"accepted ₹{take:,}")
        return True

    def summary(self) -> int:
        print("\n" + "=" * 60)
        print("SMOKE SUMMARY")
        for stage, ok, detail in self.results:
            print(f"  {_mark(ok)}  Stage {stage}: {detail}")
        failed = [s for s, ok, _ in self.results if not ok]
        print("=" * 60)
        if not failed:
            print("All stages passed.")
            return 0
        print(f"Failed/gated stages: {', '.join(failed)}")
        return 1


def _build_clients(force_fake: bool):
    settings = get_settings()
    if force_fake or not settings.backends_enabled:
        mode = "FAKE (forced)" if force_fake else "FAKE (BACKENDS_ENABLED=false)"
        print(f"Mode: {mode} — no live services contacted.")
        return FakeUserServiceClient(), FakeLmsClient(), None
    print(f"Mode: LIVE — user-service={settings.user_service_base_url}, loans={settings.truebalance_base_url}")
    http = httpx.AsyncClient(timeout=settings.http_request_timeout_seconds)
    return HttpUserServiceClient(http, settings), TrueBalanceLmsClient(http, settings), http


async def run(args: argparse.Namespace) -> int:
    user, lms, http = _build_clients(args.fake)
    smoke = Smoke(user, lms, phone=args.phone, userid=args.userid)
    try:
        only = set(args.stage) if args.stage else set("abcdef")

        if "a" in only and not await smoke.stage_a_identity():
            return smoke.summary()
        status = await smoke.stage_b_kyc_read() if "b" in only else None
        if "c" in only and status != AUTHORIZED:
            await smoke.stage_c_kyc_handoff(args.no_pause)
        if "d" in only:
            await smoke.stage_d_loan_setup()
        eligible = await smoke.stage_e_eligibility() if "e" in only else False
        if "f" in only and eligible:
            await smoke.stage_f_offer_accept(args.amount)
        return smoke.summary()
    finally:
        if http is not None:
            await http.aclose()


def main() -> None:
    p = argparse.ArgumentParser(description="KYC + loan real-backend smoke test")
    p.add_argument("--phone", default="917027551702", help="user phone number")
    p.add_argument("--userid", default=None, help="skip Stage A; use this userId")
    p.add_argument("--amount", type=int, default=None, help="amount to accept in Stage F")
    p.add_argument("--stage", default="", help="run only these stages, e.g. 'abc' (default: all)")
    p.add_argument("--no-pause", action="store_true", help="don't wait for human KYC in Stage C")
    p.add_argument("--fake", action="store_true", help="force in-process fakes")
    args = p.parse_args()
    raise SystemExit(asyncio.run(run(args)))


if __name__ == "__main__":
    main()
