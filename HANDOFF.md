# Handoff — WhatsApp Loan Assistant

Status + hard-won operational knowledge for the next engineer. Pairs with
`README.md` (setup/usage).

---

## 1. What this is

A FastAPI WhatsApp assistant that integrates with the existing
`io.tbal.notification` Java service over **AWS SQS** (it does **not** call FYNO
directly). It now does three things, picked by a **menu router**:

- **MAIN_MENU** — greets, asks "apply for a loan" vs "AI support", routes + saves state.
- **SURVEY_FILL** — an **LLM-parsed** loan-eligibility survey (Blocks 1–4).
- **AI_SUPPORT** — answers FAQ/support questions via **similarity search + LLM**.

When the survey completes (`EVALUATING`), the conversation **hands off to the
KYC + loan journey** (`loan_journey.py`): resolve the user → verify KYC via a
DigiLocker web link if needed → present and accept a loan offer. See §6.

Transport: publish a `NotificationRequest` to the common queue → Java → FYNO →
WhatsApp; consume our **dedicated** queues for inbound replies. Sessions are
in-memory per phone number behind a repository interface (swap for Redis later).

## 2. The conversation flow

```
user "hi"  ─► MAIN_MENU (default): "apply for a loan?" / "AI support?"
                │
                ├─ "apply for a loan" ─► SURVEY_FILL ─► Block1..4 (LLM extracts) ─► EVALUATING
                │                                                                      │
                │                                            (hand off to loan journey ▼)
                │     unverified ─► KYC_REQUIRED/KYC_PENDING ─(DigiLocker link)─► KYC done
                │     verified   ─► LOAN_SETUP ─► OFFER_PRESENTED ─(amount)─► OFFER_ACCEPTED
                └─ "support" / a question ─► AI_SUPPORT ─► FAQ answer ─► "more questions / menu?"
   "menu" / "back" anytime ─► MAIN_MENU       "restart survey" anytime ─► Block 1
```

State is saved on the session (`current_state`), so a user can switch flows /
go back. Default state is `MAIN_MENU`. Once the session is in a journey state
(`KYC_*`/`LOAN_SETUP`/`OFFER_*`), `MessageService` bypasses the router and drives
`LoanJourneyService` directly until the loan is accepted (`message_service.py`,
`_JOURNEY_STATES`).

## 3. Transport (SQS) — unchanged, proven on stage

```
publish NotificationRequest ─► NOTIFICATION_COMMON_QUEUE_STAGE ─► Java ─► FYNO ─► WhatsApp
inbound reply ◄─ STAGE_USER_RESPONSE_QUEUE ◄─ Java routes WA_JOURNEY ◄─ FYNO workflow (forward-only)
```

- **Inbound envelope is double-JSON**: `{"operator":"FYNO","data":"<escaped json string>"}`;
  `decode_envelope` parses twice → `{userPhoneNumber, userResponse, responseMessageType, question}`.
- `question` is now a **static tag** (`customblock`) — we ignore it; Python drives
  the conversation and correlates by phone + session state.
- The FYNO workflow must be **forward-only** (Virtual-No. trigger → Call-an-API →
  our queue). A "Wait for reply" node causes a one-message-skip lag — don't use it.
- Region (stage) is **`ap-south-1`** (NOT ap-southeast-1). Consume **only** the
  dedicated `STAGE_*` queues, never the shared `*_TO_LMS`.

## 4. The LLM survey (SURVEY_FILL)

- **OpenAI** extracts/infers each block's params from the user's free text
  (`extractor.py`, JSON mode). Schema in `survey_schema.py` (Blocks 1–4: intent,
  professional profile, personal background, compliance/email).
- `survey.py` loop: extract → **validate** (bounds/enum/email) → merge valid into
  `session.answers` (the growing JSON) → if a *required* field is null/invalid,
  **re-ask its fallback prompt** → when the block is complete, **advance** (no
  "Got it" echo) → after Block 4, `EVALUATING` + "evaluating your eligibility".
- `session.answers` is the structured JSON (`loanAmount`, `purpose`, `company`, …).
- `restart survey` clears answers and returns to Block 1; every prompt shows the hint.

## 5. AI support (AI_SUPPORT)

- `faq_matcher.py` loads `app/data/truebalance_qa_dataset.json` (110 Q&A) and uses
  **OpenAI embeddings** + cosine similarity (mirrors the provided `faq_matcher.py`
  logic; swapped sentence-transformers → OpenAI to avoid the torch dependency and
  reuse the OpenAI key — it's behind the `FaqMatcher` interface if you want local).
- `support.py` (`SupportService`):
  - **`score ≥ FAQ_HIGH_CONFIDENCE_THRESHOLD` (0.7)** → reply with the dataset
    answer **verbatim** (no LLM, full detail). `support_answered_verbatim`.
  - **`FAQ_SIMILARITY_THRESHOLD (0.45) ≤ score < 0.7`** → **LLM rephrases/adapts**
    the FAQ to the question (grounded only on the FAQ; relevance-gated → fallback
    if NOT_RELEVANT). `support_answered_rephrased`.
  - **`score < 0.45`** → no confident match → fallback.
  - After answering: "Anything else? Or type *menu*."
- Both thresholds are tunable in `.env`.

## 6. The KYC + loan journey (post-survey)

`LoanJourneyService` (`loan_journey.py`) is a **resolver-first state machine**, not
a Q&A. On hand-off (and re-entry-safe on every turn) it: resolve phone→userId →
read KYC status → if not `AUTHORIZED`, send a **DigiLocker web link**
(`KYC_REQUIRED`→`KYC_PENDING`); once `AUTHORIZED`, drive the tc-lms loan path
(client → OVD bridge → loan-application → offer → accept:
`LOAN_SETUP`→`OFFER_PRESENTED`→`OFFER_ACCEPTED`).

- Backend access is behind `UserServiceClient` / `LmsClient` interfaces with httpx
  impls + in-process fakes, gated by **`BACKENDS_ENABLED`** (off ⇒ fakes, like
  consumers). The KYC link rides inline in the single `CustomReply` body.
- KYC completion returns via **`GET /kyc/return?u=&t=`** (browser redirect →
  `resume_after_kyc`); it's also self-healing — the user's next WhatsApp reply
  re-resolves KYC (now `AUTHORIZED`) and proceeds to the loan.
- Loan-setup retries against a wedged/ineligible backend are capped
  (`MAX_LOAN_ATTEMPTS`). We stop at accept (no disbursal).

### SQS-RPC contract (`BACKEND_TRANSPORT=sqs` — keeps the bot OUT of the VPC)

Instead of HTTP, the bot can reach KYC/loan over SQS: it publishes a request, a
listener in the backend service calls the APIs and publishes a response; the bot
correlates by id. **Bot side is built** (`clients/sqs_rpc.py`, wired via the
factory + a `backend_response` consumer). **Backend teams must build the listeners.**

Queues: `WA_KYC_REQUEST_QUEUE` (user-service), `WA_LOAN_REQUEST_QUEUE`
(truebalance-api), `WA_BACKEND_RESPONSE_QUEUE` (bot; one per bot instance).

```
request  -> {"correlationId":"<uuid>","op":"<OP>","userId":"<id|null>","params":{…}}
response <- {"correlationId":"<uuid>","ok":true,"data":{…}}   // or {"ok":false,"error":"…"}
```
| op | service call | response `data` |
|----|----|----|
| `RESOLVE_USER` (params.phone) | findActiveUserIdByPhoneNo | `{userId}` |
| `KYC_STATUS` | GET /kyc/AADHAAR_WITH_PAN | `{status}` |
| `INIT_DIGILOCKER` (params.returnUrl) | POST /digilocker/initialize | `{url, sequenceId, kycStatus}` |
| `KYC_ADDRESS` | KYC proof attributes | `{docRefId, addressLine1, pinCode, state, district}` |
| `LOAN_OFFERINGS` | GET /loan-offerings (triggers OVD bridge) | `{}` |
| `GET_OFFERS` | GET /loan-applications/offers | `{offers:[{id,minDisbursementAmount,maxDisbursementAmount}]}` |
| `ACCEPT_OFFER` (params.offerId, params.selectedAmount) | PUT /loan-applications/offers/{id} | `{}` |

Test without the Java listeners: `scripts/stub_listener.py --loop` is a drop-in
stand-in. Smoke the HTTP path with `scripts/smoke_backends.py`.

## 7. State APIs (read-only)

Served by the **full app** (`uvicorn app.main:app`) — the API + consumers share
one in-memory store, so the API sees live sessions.

| Endpoint | Returns |
|---|---|
| `GET /sessions` | active users (brief: state, current_block, answered keys) |
| `GET /sessions/{phone}` | state + `current_block` + `answers` JSON + last user/assistant + counts |
| `GET /sessions/{phone}/context?limit=10` | last N messages (role/content/timestamp) |
| `GET /sessions/{phone}/current` | **getCurrentUserData** — state + answers JSON + last N messages, in one |

`current_state` reports the live mode (`MAIN_MENU`/`SURVEY_FILL`/`AI_SUPPORT`/`EVALUATING`).
`/health` and `POST /internal/notifications` (manual send) also exist.

## 8. Run it

```bash
pip install -r requirements.txt              # incl. openai (sentence-transformers NOT used)
cp .env.example .env                         # set AWS creds, OPENAI_API_KEY, queue names

# Full app: SQS consumers + state APIs in one process (shared sessions)
CONSUMERS_ENABLED=true uvicorn app.main:app --host 0.0.0.0 --port 8000

pytest                                       # no AWS/OpenAI/backends needed (fakes)
```
Scripts: `scripts/publish_test_notification.py` (send), `scripts/consume_once.py`
(peek queue), `scripts/run_consumer.py` (consumers only, no HTTP).

## 9. Config (`.env`) highlights

| Key | Note |
|---|---|
| `AWS_REGION` | `ap-south-1` for stage |
| `QUEUE_NOTIFICATION_COMMON` | send queue (`NOTIFICATION_COMMON_QUEUE_STAGE`) |
| `QUEUE_USER_RESPONSE` / `QUEUE_DELIVERY_REPORT` | dedicated receive queues |
| `NOTIFICATION_NAME_REPLY` | notificationName used to deliver replies (`CustomReply`) |
| `OPENAI_API_KEY` / `OPENAI_MODEL` | survey extraction + support rephrase/relevance |
| `OPENAI_EMBEDDING_MODEL` | FAQ embeddings (`text-embedding-3-small`) |
| `FAQ_SIMILARITY_THRESHOLD` / `FAQ_HIGH_CONFIDENCE_THRESHOLD` | `0.45` / `0.70` |
| `CONSUMERS_ENABLED` | start SQS consumers in the app |
| `BACKENDS_ENABLED` | KYC/loan backends live (off ⇒ in-process fakes) |
| `BACKEND_TRANSPORT` | `http` or `sqs` (SQS-RPC keeps the bot out of the VPC — see §6) |
| `BOT_PUBLIC_BASE_URL` / `KYC_RETURN_PATH` | build the DigiLocker `/kyc/return` redirect URL |

## 10. Known gaps / TODO

- [ ] **Sessions are in-memory/per-process** — a consumer/app restart clears them
      (that's how we "reset" today). Swap `InMemorySessionRepository` for Redis for
      durability + multi-instance. (Repository interface is ready.)
- [ ] **Idempotency** — dedupe inbound by message id (SQS can redeliver; the
      consumer drops a message after `SQS_MAX_RECEIVE_COUNT`).
- [ ] **FAQ embeddings recomputed at first use per process** — fine for one
      instance; precompute/cache to disk for multi-instance or faster cold start.
- [ ] **Pre-journey "existing user" routing** (skip survey if DB has a completed
      one) is not wired — everyone runs the survey. Hook a core-DB check in the router.
- [ ] **Delivery reports** (`STAGE_DELIVERY_REPORT_QUEUE`) — needs
      `fyno_custom_id = WA_JOURNEY` on the send row; otherwise empty.
- [ ] **WhatsApp 24h window** — `CustomReply` is a session message; cold sends
      need an approved template.

## 11. Security — rotate these (shared in chat, NOT in the repo)

- **OpenAI API key** (in `.env`, gitignored)
- FYNO test API key; AWS stage access key/secret; dev DB creds

`.env` and `logs/` are gitignored. Pull prod creds/queue names from the config
server at deploy time.

## 12. Code map

```
app/services/
  router.py             # MAIN_MENU → classify → SURVEY_FILL / AI_SUPPORT; exit to menu
  survey.py             # LLM survey loop (extract → validate → advance / re-ask)
  survey_schema.py      # Blocks 1–4: params, enums, bounds, fallback prompts
  extractor.py          # OpenAI extraction (+ FakeExtractor for tests)
  support.py            # AI support: verbatim (strong) vs LLM rephrase (weak) + relevance gate
  faq_matcher.py        # OpenAI-embedding similarity over the FAQ dataset (+ Fake)
  message_service.py    # decode envelope → router → (on EVALUATING) journey → publish
  loan_journey.py       # resolver-first KYC + loan state machine (post-survey)
  clients/              # UserServiceClient / LmsClient: httpx + fakes + sqs_rpc; hmac_signer
  sqs_gateway.py / sqs_consumer.py / notification_publisher.py   # SQS transport
  session_service.py / context_service.py / conversation_log.py
app/api/                # sessions (state APIs) + internal (manual send + simulate) + kyc (/kyc/return)
app/data/truebalance_qa_dataset.json    # FAQ pairs
app/models/             # session (states + answers JSON + KYC/loan fields), notification, message
tests/                  # fakes for OpenAI/SQS/backends — no network
```

Design: clean layering, dependency inversion at the SQS/LLM/storage boundaries,
services built once in the lifespan, typed throughout, structured logging, no
secrets logged.
