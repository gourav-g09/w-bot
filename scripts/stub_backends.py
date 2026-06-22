"""Local stand-in for user-service (KYC) + truebalance-api (loan).

Lets you run the bot's REAL HTTP clients (HttpUserServiceClient,
TrueBalanceLmsClient) end-to-end when the actual services aren't reachable
(outside the VPC). It returns the same response shapes the clients parse, so the
whole WhatsApp journey works against it — only the backend business logic is
stubbed.

Run:  python scripts/stub_backends.py            # serves both APIs on :9000
Point the bot at it:
    BACKENDS_ENABLED=true \
    USER_SERVICE_BASE_URL=http://localhost:9000 \
    TRUEBALANCE_BASE_URL=http://localhost:9000 \
    USER_SERVICE_API_KEY=x  ...  python scripts/run_consumer.py --loop

Env:
  STUB_PORT=9000
  STUB_PUBLIC_BASE_URL=http://localhost:9000   # used in the DigiLocker link it returns
  STUB_AUTO_AUTHORIZE=false                     # true => KYC is AUTHORIZED immediately
                                                # false => user must "complete" KYC (tap the
                                                #          link / curl /stub/complete)
"""

from __future__ import annotations

import os

import uvicorn
from fastapi import FastAPI, Header, Request
from fastapi.responses import HTMLResponse, JSONResponse

PUBLIC = os.environ.get("STUB_PUBLIC_BASE_URL", "http://localhost:9000").rstrip("/")
AUTO = os.environ.get("STUB_AUTO_AUTHORIZE", "false").lower() in ("1", "true", "yes")

app = FastAPI(title="KYC + loan stub")

# In-memory state: userIds whose KYC is "AUTHORIZED", and accepted offers.
_authorized: set[str] = set()
_accepted: list[dict] = []


def _ok(data: dict | list) -> JSONResponse:
    return JSONResponse({"result": "SUCCESS", "data": data})


# ---------------- user-service (KYC) ----------------
@app.get("/user/by-phone/{phone}")
async def resolve_user_id(phone: str):
    return _ok({"userId": f"U{phone}"})


@app.get("/kyc/AADHAAR_WITH_PAN")
async def kyc_status(userId: str = Header(default="")):
    authorized = AUTO or userId in _authorized
    return _ok({"status": "AUTHORIZED" if authorized else "REQUESTED"})


@app.post("/digilocker/initialize")
async def digilocker_init(request: Request, userId: str = Header(default="")):
    body = await request.json()
    ret = body.get("returnUrl", "")
    # The hosted "DigiLocker" page the user opens (must be reachable from the
    # phone — use STUB_PUBLIC_BASE_URL / an ngrok URL for a real device).
    url = f"{PUBLIC}/stub/digilocker?u={userId}&ret={ret}"
    return _ok({"url": url, "clientId": f"C{userId}", "kycStatus": "SESSION_INITIALIZED"})


@app.get("/user/kycdata/userid")
async def kyc_address(userId: str = ""):
    return _ok(
        {
            "docRefId": f"DOC-{userId}",
            "addressLine1": "1 Test Street",
            "pinCode": "560001",
            "state": "Karnataka",
            "district": "Bengaluru",
        }
    )


# ---------------- truebalance-api (loan) ----------------
@app.get("/loan-offerings")
async def loan_offerings(userId: str = Header(default="")):
    # In the real service this triggers the OVD bridge + client activation.
    return _ok({"loanProductSections": [{"sectionName": "ELIGIBLE"}]})


@app.get("/loan-applications/offers")
async def loan_offers(userId: str = Header(default="")):
    return _ok(
        {
            "offers": [
                {
                    "id": "OFFER-7",
                    "minDisbursementAmount": 10000,
                    "maxDisbursementAmount": 100000,
                    "interestRate": 24.0,
                    "tenure": 6,
                }
            ]
        }
    )


@app.put("/loan-applications/offers/{offer_id}")
async def accept_offer(offer_id: str, request: Request, userId: str = Header(default="")):
    body = await request.json()
    _accepted.append({"userId": userId, "offerId": offer_id, "amount": body.get("selectedAmount")})
    return _ok({})


# ---------------- stub control (simulate KYC completion) ----------------
_PAGE = """<!doctype html><html><head><meta name=viewport content="width=device-width,initial-scale=1">
<title>DigiLocker (stub)</title></head><body style="font-family:sans-serif;text-align:center;padding:3rem 1rem">
<h2>🔐 DigiLocker (stub)</h2><p>Verifying identity for <code>{u}</code></p>
<form method="post" action="/stub/complete"><input type=hidden name=u value="{u}"><input type=hidden name=ret value="{ret}">
<button style="font-size:1.1rem;padding:.8rem 1.6rem">Complete KYC</button></form></body></html>"""


@app.get("/stub/digilocker", response_class=HTMLResponse)
async def stub_page(u: str, ret: str = ""):
    return _PAGE.format(u=u, ret=ret)


@app.api_route("/stub/complete", methods=["GET", "POST"])
async def stub_complete(request: Request):
    # Accept u from query (GET/curl) or form (button POST).
    u = request.query_params.get("u")
    if u is None:
        form = await request.form()
        u = form.get("u")
    _authorized.add(u)
    return HTMLResponse(
        f"<body style='font-family:sans-serif;text-align:center;padding:3rem'>"
        f"<h2>✅ KYC complete for {u}</h2><p>Return to WhatsApp and reply to continue.</p></body>"
    )


@app.get("/stub/state")
async def stub_state():
    return {"auto_authorize": AUTO, "authorized": sorted(_authorized), "accepted": _accepted}


if __name__ == "__main__":
    port = int(os.environ.get("STUB_PORT", "9000"))
    print(f"stub backends on :{port}  (auto_authorize={AUTO}, public={PUBLIC})")
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="info")