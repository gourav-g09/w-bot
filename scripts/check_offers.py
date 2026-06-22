"""Check the offers API chain end-to-end for a phone number — no app, no queue.

Mints auth from the phone, GETs the offers API, prints the parsed offers and the
exact WhatsApp message the bot would send.

    python scripts/check_offers.py                 # default phone
    python scripts/check_offers.py 7027551702      # explicit phone

Uses the SAME code the live OFFERS_READY flow uses
(AuthService.mint + OffersService.fetch_offers/_format).
"""

from __future__ import annotations

import asyncio
import json
import sys

from app.core.config import get_settings
from app.models.session import Session
from app.services.auth_service import AuthService
from app.services.offers_service import OffersService

DEFAULT_PHONE = "7027551702"


async def main() -> int:
    phone = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PHONE
    settings = get_settings()

    print(f"\n== 1. Mint auth for {phone} ==")
    print(f"   POST {settings.auth_login_url}")
    creds = await AuthService(settings).mint(phone)
    if not creds:
        print("   ❌ mint failed. Aborting.")
        return 1
    print(f"   ✅ token={creds['token'][:12]}…  andid={creds['andid']}  userId={creds['userId']}")

    session = Session(
        user_id=phone,
        token=creds["token"],
        andid=creds["andid"],
        user_id_external=creds["userId"],
    )
    svc = OffersService(settings)

    print(f"\n== 2. Fetch offers ==")
    print(f"   GET {settings.offers_api_url}")
    data = await svc.fetch_offers(session)
    if data is None:
        print("   ❌ no data returned (see logs).")
        return 1
    offers = data.get("offers") or []
    print(f"   ✅ status={data.get('status')}  appliedAmount={data.get('appliedAmount')}  offers={len(offers)}")
    print("\n   offers (relevant fields):")
    for o in offers:
        print("   ", json.dumps({
            "lendingPartnerName": o.get("lendingPartnerName"),
            "loanCategory": o.get("loanCategory"),
            "tenure": o.get("tenure"),
            "minDisbursementAmount": o.get("minDisbursementAmount"),
            "maxDisbursementAmount": o.get("maxDisbursementAmount"),
            "disbursementAmountStep": o.get("disbursementAmountStep"),
            "interestRate": o.get("interestRate"),
            "leadGenOrLoanOffer": o.get("leadGenOrLoanOffer"),
        }))

    print(f"\n== 3. Rendered WhatsApp message ==\n")
    print(await svc.build_offers_message(session))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
