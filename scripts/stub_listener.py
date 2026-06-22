"""Backend listener stand-in for the SQS request/reply transport.

Mimics the request-listeners the user-service + truebalance-api teams will build:
consumes the KYC + loan request queues, computes a canned response, and publishes
``{correlationId, ok, data}`` to the response queue. Run it alongside
``run_consumer.py`` (with ``BACKEND_TRANSPORT=sqs``) to exercise the whole
SQS-RPC path against LocalStack or real SQS — no VPC, no Java needed.

    BACKEND_TRANSPORT=sqs python scripts/run_consumer.py --loop   # the bot
    python scripts/stub_listener.py --loop                        # this stand-in

Env: STUB_AUTO_AUTHORIZE=true  → KYC is AUTHORIZED immediately.
     (default) authorize-after-init: KYC flips to AUTHORIZED once the user has
     been sent a DigiLocker link, simulating completion-on-return.
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core.config import get_settings  # noqa: E402
from app.services.sqs_consumer import SqsConsumer  # noqa: E402
from app.services.sqs_gateway import Boto3SqsGateway  # noqa: E402

AUTO = os.environ.get("STUB_AUTO_AUTHORIZE", "false").lower() in ("1", "true", "yes")
_initiated: set[str] = set()  # userIds sent a KYC link → next status = AUTHORIZED


def _respond(req: dict) -> dict:
    op = req.get("op")
    uid = req.get("userId")
    params = req.get("params") or {}
    data: dict = {}
    if op == "RESOLVE_USER":
        data = {"userId": "U" + str(params.get("phone"))}
    elif op == "KYC_STATUS":
        authorized = AUTO or uid in _initiated
        data = {"status": "AUTHORIZED" if authorized else "REQUESTED"}
    elif op == "INIT_DIGILOCKER":
        _initiated.add(uid)  # simulate the user completing KYC on the page
        data = {"url": f"https://kyc.stub/dl/{uid}", "sequenceId": f"S-{uid}", "kycStatus": "INIT"}
    elif op == "KYC_ADDRESS":
        data = {"docRefId": f"D-{uid}", "addressLine1": "1 Test St", "pinCode": "560001",
                "state": "Karnataka", "district": "Bengaluru"}
    elif op == "LOAN_OFFERINGS":
        data = {}
    elif op == "GET_OFFERS":
        data = {"offers": [{"id": "OFFER-7", "minDisbursementAmount": 10000, "maxDisbursementAmount": 100000}]}
    elif op == "ACCEPT_OFFER":
        data = {}
    else:
        return {"correlationId": req.get("correlationId"), "ok": False, "error": f"unknown op {op}"}
    return {"correlationId": req.get("correlationId"), "ok": True, "data": data}


async def main() -> int:
    run_forever = "--loop" in sys.argv
    settings = get_settings()
    gateway = Boto3SqsGateway(settings)

    async def handle(body: dict) -> None:
        resp = _respond(body)
        print(f"  {body.get('op')} ({body.get('userId')}) -> ok={resp.get('ok')}")
        await gateway.send(settings.queue_backend_response, resp)

    consumers = [
        SqsConsumer(gateway, settings, settings.queue_kyc_request, handle, "kyc_request"),
        SqsConsumer(gateway, settings, settings.queue_loan_request, handle, "loan_request"),
    ]
    try:
        if run_forever:
            for consumer in consumers:
                consumer.start()
            print(f"stub listener running (auto_authorize={AUTO}) — Ctrl+C to stop")
            await asyncio.Event().wait()
            return 0
        total = sum([await consumer.poll_once() for consumer in consumers])
        print(f"processed {total} request(s)")
        return 0
    finally:
        await gateway.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
