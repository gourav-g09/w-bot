# KYC + Loan Journey Guide

How **identity verification gates the loan survey** in this bot, as actually
implemented. Read this + `HANDOFF.md` (full architecture) before touching the
journey.

> ⚠️ **This supersedes the original "add a `KycService`" plan.** There is **no**
> single `KYC` state, no `KycService`, and no router `KYC` branch. KYC is one
> phase of a larger **`LoanJourneyService`**, driven from `MessageService` (not
> the router), and Aadhaar is collected via a **DigiLocker web-link**, not text
> or media upload. If you came here to build a standalone KYC step — don't; extend
> the journey described below.

---

## 1. Where KYC fits (actual flow)

When the user expresses loan intent, the router hands off to the **journey**,
which runs **OTP login → KYC (hard gate) → survey → loan offer**. The survey only
starts once KYC is `AUTHORIZED`.

```
MAIN_MENU ─(intent=apply)─► RESOLVING ─► AWAITING_OTP ─► AWAITING_CONSENT ─►
   [ Aadhaar via DigiLocker web-link ] ─► KYC_PAN ─(AUTHORIZED)─►
   SURVEY_FILL ─► EVALUATING ─► OFFER_PRESENTED ─► OFFER_ACCEPTED
            (intent=support) ─► AI_SUPPORT
```

KYC is **not** a single state — it's the span `AWAITING_CONSENT → KYC_REQUIRED →
KYC_PENDING → KYC_PAN → KYC_COMPLETE`. The survey (Blocks 1–4) and AI-support are
unchanged and still owned by the router.

## 2. What you DON'T touch

- **SQS / FYNO transport** — inbound replies arrive and outbound messages are
  delivered for you. You never call FYNO/SQS; the journey **returns the next
  message string** and the framework sends it.
- **Survey / AI-support / session storage / state APIs** — done.
- **The router's survey/support branches** — only the loan-intent handoff matters
  to KYC (it sets `RESOLVING`; see §5).

## 3. The conversation model you're plugging into

- One **`Session`** per phone number (in-memory; `app/models/session.py`), with
  `current_state` (`ConversationState`) persisted across messages.
- Inbound flow: `MessageService.handle_user_reply_payload` → decode envelope →
  **dispatch**:
  - if `current_state ∈ _JOURNEY_STATES` → `LoanJourneyService.advance(session, text)`
  - elif `AA_CONSENT_PENDING` → bank-statement reminder
  - else → `ConversationRouter.handle(...)` (front door / mid-survey), which may
    set a journey state, in which case the journey advances **the same turn**.
- The router sets the journey in motion: **loan intent → `RESOLVING`**, and
  **survey completion → `EVALUATING`**. Both are journey states, so the next
  `advance()` picks them up.

## 4. The journey contract (what's implemented)

### a) States (`app/models/session.py` — already present)
```python
RESOLVING          # router handed off; resolve user + start OTP login
AWAITING_OTP       # WhatsApp login OTP sent, awaiting the 6-digit code
AWAITING_CONSENT   # KYC consent asked, awaiting YES/NO
KYC_REQUIRED       # consent given; drive Aadhaar (DigiLocker)
KYC_PENDING        # waiting on the async Aadhaar proof (web-link in flight)
KYC_PAN            # Aadhaar done; awaiting the user's PAN
KYC_COMPLETE       # both proofs in
LOAN_SETUP / OFFER_PRESENTED / OFFER_ACCEPTED   # loan path after the survey
```
KYC state lives in **typed fields** on the `Session` (not a generic dict):
`resolved_user_id`, `wa_token`, `wa_andid`, `kyc_consent_given`,
`kyc_sequence_id` (numeric eKYC seq — needed by PAN validate),
`kyc_pan_vendor_type`, `kyc_correlation_token`, `kyc_status`, `kyc_link_url`,
`kyc_attempts`.

### b) `LoanJourneyService` (`app/services/loan_journey.py`)
```python
class LoanJourneyService:
    def __init__(self, user_client: UserServiceClient, lms_client: LmsClient,
                 settings: Settings, survey: SurveyService) -> None: ...

    async def advance(self, session: Session, user_input: str) -> str:
        """One turn. Dispatches on session.current_state:
        OTP login → KYC gate → survey handoff → loan offer."""

    async def resume_from_return(self, session: Session, *, poll: bool = True) -> str:
        """Resume KYC without a user reply — used by the DigiLocker return page
        (poll=True, status may lag) and the WA_KYC_STATUS event (poll=False)."""
```
The KYC gate (`_kyc_gate`) re-derives truth from the backend **every turn**:
consent → Aadhaar (DigiLocker) → PAN, returning to the survey once `AUTHORIZED`.

### c) Backend calls (`UserServiceClient`, `app/services/clients/user_service_client.py`)
Real integration with `user-service` via the **stage3 public gateway**
(`/api/v2/whatsapp/*` + KYC endpoints — HTTP, no VPC). Methods:
`resolve_user_id`, `send_whatsapp_login_otp`, `whatsapp_login_verify`,
`is_consent_given`, `record_consent`, `create_kyc_request` (eKYC seq + PAN
vendor), `init_digilocker` (returns the web-link URL), `validate_pan`,
`get_kyc_status`. A `FakeUserServiceClient` mirrors all of these for tests/local.

## 5. The router handoff (already wired — `app/services/router.py`)

```python
if intent == "survey":
    # Loan intent → journey runs OTP login → KYC gate FIRST; the survey only
    # starts once KYC is AUTHORIZED. RESOLVING is a journey state.
    session.current_state = ConversationState.RESOLVING
    return ""        # MessageService advances the journey this same turn
```
There is **no `KYC` branch in the router** — orchestration is in `MessageService`
via `_JOURNEY_STATES`. Don't add a router KYC branch; it would duplicate/clash.

## 6. Aadhaar without media upload — the DigiLocker web-link + event push

WhatsApp inbound is text-only, so Aadhaar is **not** collected in chat. Instead:

1. The journey calls `init_digilocker(...)` and sends the user a **clickable
   DigiLocker link** (a dedicated FYNO template, set via `session.pending_template`).
   The link carries a `returnUrl` back to the bot:
   `GET /kyc/return` (`app/api/kyc.py`) with the phone + an opaque
   `kyc_correlation_token`.
2. The user completes Aadhaar **in the browser**. DigiLocker's result reaches the
   **backend** via a server-to-server webhook (lands on `stage0-api-all`, not
   stage3).
3. The bot is resumed **without a user reply**, two ways:
   - **Return page**: `GET /kyc/return` → `MessageService.resume_after_kyc` →
     `resume_from_return(poll=True)` (polls status, since the webhook can lag the
     redirect), renders a "Aadhaar verification complete" HTML page
     (`static/kyc_return.html`).
   - **Event-driven (no polling)**: the backend publishes a `WA_KYC_STATUS`-tagged
     message on the **same `STAGE_USER_RESPONSE_QUEUE`**. `MessageService`
     dispatches it to `handle_kyc_status_event` → `resume_from_return(poll=False)`,
     which **auto-pushes the PAN ask the instant the proof lands**. This is the
     primary path; the return-page poll is a fallback.

PAN is text (`KYC_PAN` → `validate_pan`). No media-over-WhatsApp is needed.

## 7. ⚠️ Temporary stage unblock — `_FORCE_KYC_SUCCESS_AFTER_PAN`

`loan_journey.py` has `_FORCE_KYC_SUCCESS_AFTER_PAN = True`. The **SUREPASS
sandbox** DigiLocker returns an incomplete Aadhaar record, so the backend's
AadhaarWithPAN verifier always declines and KYC can't reach `AUTHORIZED` on
stage. While the flag is on, a submitted PAN proceeds straight to the survey
regardless of the backend status (logs `kyc_forced_success_after_pan`). **Flip it
to `False` (or delete the branch) before prod** — real DigiLocker returns a full
record and KYC authorizes normally. All three touch-points carry `TODO(stage-unblock)`.

## 8. Wiring (already done)

Both the API app and the consumer build the backend clients through one factory
so they stay in sync:
- `app/main.py` — `build_backend_clients(settings, gateway)` → `LoanJourneyService(
  backends.user_client, backends.lms_client, settings, survey_service)` → passed to
  `MessageService(journey_service=...)`.
- `scripts/run_consumer.py` — same factory; the consumer is what runs on stage.
- Transport is selectable via `backend_transport` (`"http"` default, or `"sqs"`
  RPC). HTTP talks to the stage3 gateway; in-memory/fakes for local
  (`USE_IN_MEMORY_SQS=true`).

Key config (`app/core/config.py`): `queue_user_response` (inbound + KYC events),
`queue_delivery_report`, `bot_public_base_url` (used to build the DigiLocker
returnUrl), `kyc_link_override_url` (testing only — same link for all users),
`whatsapp_bot_number`. Stage SQS region is **`ap-south-1`**.

## 9. What you get for free

- **State APIs** expose the journey: `GET /sessions/{phone}` shows `current_state`;
  surface KYC fields in `SessionView`/`CurrentUserData` (`app/api/sessions.py`) if
  needed.
- **Conversation transcripts** (`logs/conversations/<phone>.log`) log every turn.
- **Sessions** created/expired for you (30-min sliding window). Note: an in-memory
  restart wipes sessions mid-flow.

## 10. Testing (no external calls)

Inject the **fakes** — `FakeUserServiceClient` (OTP/consent/Aadhaar/PAN/status,
with `mark_aadhaar_done()` / `mark_authorized()`) and `FakeLmsClient` — and assert
the journey transitions. Run `pytest` (**116 tests today; keep them green**).

```python
async def test_aadhaar_done_then_pan_then_survey():
    user = FakeUserServiceClient()
    journey = _journey(user)            # LoanJourneyService(user, FakeLmsClient(), settings, survey)
    session = _session()
    await _login(journey, session)                  # OTP login → consent prompt
    await journey.advance(session, "yes")           # consent → DigiLocker link (KYC_PENDING)
    user.mark_aadhaar_done(session.resolved_user_id)
    await journey.advance(session, "done")          # → asks for PAN (KYC_PAN)
    msg = await journey.advance(session, "ABCDE1234F")  # valid PAN → survey
    assert session.current_state == ConversationState.SURVEY_FILL
```
The event-driven path is covered in `tests/test_message_service.py`
(`WA_KYC_STATUS` → auto PAN push). The unblock is covered by
`test_pan_forces_kyc_success_even_when_backend_declines`.

## 11. Extending the journey (do this, not a new service)

- New KYC step / proof → add to `LoanJourneyService._kyc_gate` (the per-turn
  consent→Aadhaar→PAN ladder), add any `Session.kyc_*` field, and a
  `UserServiceClient` method (+ its fake).
- New terminal/branch state → add to `ConversationState` **and** to
  `_JOURNEY_STATES` in `message_service.py` (else MessageService won't route it to
  the journey).
- Keep `advance`/`resume_from_return` returning the message string; never call
  FYNO/SQS directly. `await` backend calls; on error return a friendly retry, not
  an exception (an unhandled exception leaves the SQS message for redelivery).
- The user can type `menu`/`back` to bail to `MAIN_MENU` (router-handled).

## 12. Hand-off checklist (for journey changes)

- [ ] New states added to `ConversationState` **and** `_JOURNEY_STATES`
- [ ] Backend call added to `UserServiceClient` **and** `FakeUserServiceClient`
- [ ] Step added to `LoanJourneyService` (`advance`/`_kyc_gate`/`resume_from_return`)
- [ ] Session fields added (typed, on `Session`)
- [ ] Tests with fakes; `pytest` green
- [ ] If touching KYC completion: account for `_FORCE_KYC_SUCCESS_AFTER_PAN`

Questions about the existing flow → `HANDOFF.md` (states, SQS, the LLM survey and
support, the APIs, config, and known gaps), and `loan_journey.py` /
`message_service.py` for the journey itself.
