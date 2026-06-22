"""Manually place ONE loan order against stage — no app, no consumers.

Mints auth from a phone number, then submits a fully-populated sample survey to
the order API and prints both responses. Use this to confirm an order actually
gets placed end-to-end.

    python scripts/place_test_order.py                 # uses the default phone
    python scripts/place_test_order.py 7027551702      # explicit phone

The order body is built by the SAME code the live survey uses
(app/services/order_service.build_order_payload), so this exercises the real
mapping, not a hand-rolled copy.
"""

from __future__ import annotations

import asyncio
import json
import sys

from app.core.config import get_settings
from app.services.auth_service import AuthService
from app.services.order_service import LoanOrderClient, build_order_payload

DEFAULT_PHONE = "7027551702"

# A complete survey (Blocks 1–4) — what session.answers looks like when done.
SAMPLE_ANSWERS = {
    "loanAmount": 33000,
    "purpose": "FOR_MEDICAL",
    "company": "TrueBalance",
    "monthlyIncome": 120000,
    "salaryPaymentMethod": "BANK_TRANSFER",
    "workPeriod": "LEVEL_3",
    "payday": 25,
    "occupation": "SALARIED",
    "industry": "BFSI",
    "job": "BANKER",
    "employmentType": "REGULAR",
    "marriageStatus": "SINGLE",
    "education": "GRADE_4",
    "pincode": 132140,
    "accommodationType": "PARENTAL",
    "financialExperience": "YES_KNOW",
    "email": "vijayvaibhab@gmail.com",
}


async def main() -> int:
    phone = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_PHONE
    settings = get_settings()

    print(f"\n== 1. Mint auth for {phone} ==")
    print(f"   POST {settings.auth_login_url}")
    creds = await AuthService(settings).mint(phone)
    if not creds:
        print("   ❌ mint failed (see logs above). Aborting.")
        return 1
    print(f"   ✅ token={creds['token'][:12]}…  andid={creds['andid']}  userId={creds['userId']}")

    print("\n== 2. Order payload (built by the live mapper) ==")
    payload = build_order_payload(SAMPLE_ANSWERS, settings)
    print(json.dumps(payload, indent=2))

    print(f"\n== 3. Place order ==")
    print(f"   POST {settings.order_api_url}")
    try:
        result = await LoanOrderClient(settings).submit(
            SAMPLE_ANSWERS, token=creds["token"], andid=creds["andid"]
        )
    except Exception as exc:  # noqa: BLE001
        print(f"   ❌ order failed: {exc!r}")
        return 1
    print("   ✅ order response:")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
