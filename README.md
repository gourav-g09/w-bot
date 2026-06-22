# WhatsApp Loan Assistant — MVP

A FastAPI service for a WhatsApp loan-journey assistant. It does **not** call FYNO
directly — it integrates with the existing `io.tbal.notification` Java service
over **AWS SQS**: it *publishes* send requests and *consumes* delivery reports /
user replies. Sessions are in-memory (swappable behind an interface); no Redis /
Postgres / Mongo.

## How it talks to the notification service

```
 send   ─► SQS NOTIFICATION_COMMON_QUEUE ─► Java service ─► FYNO ─► WhatsApp
 reply  ◄─ SQS STAGE_USER_RESPONSE_QUEUE   ◄─ Java routes WA_JOURNEY ◄─ FYNO callback
 report ◄─ SQS STAGE_DELIVERY_REPORT_QUEUE ◄─ Java routes WA_JOURNEY ◄─ FYNO callback
```

- **Publishing** to the shared send queue is safe (work queues are made for many
  producers; the Java service is the single consumer).
- **Consuming** is the dangerous part — a message read by us is one the real LMS
  never sees. So we consume **only dedicated queues that nobody else reads**
  (`STAGE_*`), fed by a Java-side route keyed on our own
  `WA_JOURNEY` business-domain code. The existing `MUW_INITIATED` → LMS flow is
  untouched. See `HANDOFF.md` for the full safety rationale and ops setup.

## Message shapes

Send (publish to `NOTIFICATION_COMMON_QUEUE`):
```json
{ "phoneNumber": "9999999999", "notificationName": "WA_REPLY", "params": { "message": "..." } }
```

Inbound (consumed) — an **envelope** with the real fields under `data`:
```json
{ "messageType": "WA_JOURNEY", "data": { "userPhoneNumber": "99...", "userResponse": "YES" } }
{ "messageType": "WA_JOURNEY", "data": { "phoneNumber": "99...", "status": "DELIVERED",
                                          "customId": "WA_JOURNEY", "requestId": "...", "msgId": "..." } }
```

## The loan journey

`LoanJourneyService` is a **resolver-first** state machine: on every turn it
reads backend truth and branches.

```
user message ─► resolve phone→userId ─► read KYC status
                                          │
                 not AUTHORIZED ──────────┤───────────── AUTHORIZED
                       │                                      │
              DigiLocker web link                     ensure tc-lms client
              (KYC_REQUIRED→KYC_PENDING)               + OVD address (the loan gate)
                       │                                      │
              user finishes KYC on web                 submit loan application
              → GET /kyc/return  (or next reply)        → present offer (OFFER_PRESENTED)
                       └──────────────► AUTHORIZED ────► accept amount (OFFER_ACCEPTED)
```

KYC happens off-chat on the hosted DigiLocker page (no Aadhaar/OTP/PAN over
WhatsApp). Backend access is behind `UserServiceClient` / `LmsClient` interfaces
with httpx implementations + in-process fakes, gated by `BACKENDS_ENABLED`
(off ⇒ fakes). See `HANDOFF.md` for the integration contracts + open deps.

## Architecture

```
app/
├── main.py                       # app factory + lifespan (DI graph, consumers, cleanup)
├── api/
│   ├── internal.py               # /internal: publish + dev simulate-inbound / simulate-kyc-complete
│   ├── kyc.py                     # GET /kyc/return — DigiLocker redirect resume
│   └── dependencies.py           # DI providers
├── services/
│   ├── sqs_gateway.py            # SqsGateway: Boto3 + InMemory impls
│   ├── notification_publisher.py # publish NotificationRequest / SmsMessage
│   ├── sqs_consumer.py           # background long-poll consumers (+ redelivery drop)
│   ├── message_service.py        # inbound decode/filter + journey orchestration + resume_after_kyc
│   ├── loan_journey.py           # the resolver-first KYC + loan state machine
│   ├── clients/                  # user_service_client, lms_client, hmac_signer (+ fakes)
│   ├── session_service.py        # lifecycle + 30-min expiry
│   ├── context_service.py        # rolling history (last 10 turns)
│   ├── cleanup_task.py           # background expiry purge
│   └── extensions.py             # LLMService / ToolExecutor (contracts)
├── repositories/                 # SessionRepository + in-memory impl
├── models/                       # session, message, notification (SQS contracts)
└── core/                         # config (pydantic-settings), logging (structlog)
tests/                            # pytest suite (48 tests, no AWS / no live backends needed)
scripts/  publish_test_notification.py · run_consumer.py · consume_once.py
          demo_journey.py (transcript)  · smoke_backends.py (staged real-backend smoke)
```

## Setup

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # set AWS creds + dedicated queue names; keep CONSUMERS_ENABLED=false until ready
```

## Run

```bash
uvicorn app.main:app --reload
```
- Health: `GET /health` · Docs: `/docs`
- Consumers are **off by default** (`CONSUMERS_ENABLED=false`) so the app boots
  without AWS. Enable only once the dedicated queues exist and creds are set.

## Test the journey locally (no AWS, no live backends)

Run the whole app with an in-memory queue + fake backends and drive it over HTTP:

```bash
USE_IN_MEMORY_SQS=true ENVIRONMENT=development NOTIFICATION_NAME_REPLY=CustomReply \
  uvicorn app.main:app --port 8000

# 1) user texts in → KYC link
curl -sX POST localhost:8000/internal/simulate-inbound \
  -H content-type:application/json -d '{"phone":"917027551702","text":"Take a loan"}'
# 2) simulate finishing KYC on DigiLocker → verified + offer
curl -sX POST localhost:8000/internal/simulate-kyc-complete \
  -H content-type:application/json -d '{"phone":"917027551702"}'
# 3) reply an amount → accepted
curl -sX POST localhost:8000/internal/simulate-inbound \
  -H content-type:application/json -d '{"phone":"917027551702","text":"50000"}'
```

The simulate endpoints are **non-production only**. Also: `python scripts/demo_journey.py`
(scripted transcript) and `python scripts/smoke_backends.py --fake` (staged probes).

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```
48 tests: journey (both paths, KYC re-resolve, eligibility gate, amount/retry
caps), HMAC signer, backend clients, `/kyc/return`, simulate endpoints, plus the
SQS publisher/consumer/session suite — all with in-memory fakes (no AWS).

## Swapping the datastore

Implement `app.repositories.session_repository.SessionRepository` (e.g. Redis)
and construct it in `app/main.py`'s `lifespan`. No service code changes.
