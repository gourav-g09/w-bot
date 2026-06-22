"""Application configuration.

Settings are loaded from environment variables (optionally via a `.env` file).
This service integrates with the existing ``io.tbal.notification`` Java service
over **AWS SQS** — it publishes send requests and consumes delivery reports /
user replies. It does not talk to FYNO directly.

Prod-safety: the consume side reads only DEDICATED, Python-owned queues (never
the shared ``*_TO_LMS`` queues), and consumers are disabled by default. See
HANDOFF.md.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly-typed application settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore",
    )

    # --- Application -------------------------------------------------------
    app_name: str = Field(default="WhatsApp Loan Assistant")
    environment: str = Field(default="development")
    log_level: str = Field(default="INFO")
    log_json: bool = Field(default=False)

    # --- LLM ---------------------------------------------------------------
    # OpenAI key for the loan-support tool. Leave blank to fall back to the
    # default OPENAI_API_KEY env var (keeps unit tests offline).
    openai_api_key: str = Field(default="")

    # --- Session management ------------------------------------------------
    session_timeout_minutes: int = Field(default=30)
    max_history_turns: int = Field(default=10)
    cleanup_interval_seconds: int = Field(default=300)

    # --- AWS / SQS ---------------------------------------------------------
    aws_region: str = Field(default="ap-southeast-1")
    # Leave blank to use the default boto3 credential chain (env, profile, IAM role).
    aws_access_key_id: str = Field(default="")
    aws_secret_access_key: str = Field(default="")
    # Optional custom endpoint (e.g. http://localhost:4566 for LocalStack/testing).
    aws_sqs_endpoint_url: str = Field(default="")

    # Send queues (shared work queues; publishing is safe — single consumer is
    # the Java service, many producers is the intended pattern).
    queue_notification_common: str = Field(default="NOTIFICATION_COMMON_QUEUE_DEV")
    queue_sms_common: str = Field(default="SMS_COMMON_QUEUE_DEV")

    # Receive queues — DEDICATED to this service. NEVER point these at the shared
    # NOTIFICATION_*_TO_LMS queues: consuming those would steal messages from the
    # real LMS. These must be queues only this service reads.
    queue_user_response: str = Field(
        default="STAGE_USER_RESPONSE_QUEUE"
    )
    queue_delivery_report: str = Field(
        default="STAGE_DELIVERY_REPORT_QUEUE"
    )

    # SQS receive tuning.
    sqs_wait_time_seconds: int = Field(default=20)  # long poll
    sqs_max_messages: int = Field(default=10)
    sqs_visibility_timeout_seconds: int = Field(default=30)
    sqs_max_receive_count: int = Field(
        default=3, description="Drop a message after this many redeliveries."
    )

    # Consumers are OFF by default: the API still serves /health and the publish
    # path. Enable only once the dedicated queues above exist and AWS creds are
    # configured.
    consumers_enabled: bool = Field(default=False)

    # Use an in-memory SQS gateway instead of boto3 — lets the whole app run
    # locally with NO AWS (publishes are readable back via the dev
    # /internal/simulate-* endpoints). For local testing only.
    use_in_memory_sqs: bool = Field(default=False)

    # --- LMS integration ---------------------------------------------------
    lms_base_url: str = Field(default="http://localhost:8080", description="LMS API base URL")
    lms_auth_token: str = Field(default="", description="Bearer token for LMS API auth")
    whatsapp_bot_number: str = Field(default="", description="WhatsApp bot phone number for wa.me redirect after AA")
    bs_poll_interval_seconds: int = Field(default=30, description="How often to poll LMS for bank statement status")

    # --- Notification routing ---------------------------------------------
    # Single generic reply template: EVERY journey message — including the KYC
    # DigiLocker link, which rides inline in the body — is delivered through this
    # one notificationName. The bot publishes {"message": <full text>}; the Fyno
    # WhatsApp template behind this row must expose a body variable fed from the
    # `message` param. To work end-to-end the `notification` row must:
    #   * exist + be ACTIVE, type WHATSAPP, with a free-text body var = {{message}};
    #   * have fyno_custom_id = "WA_JOURNEY" so Fyno tags sends and the Java
    #     service routes their delivery reports back to our dedicated STAGE_* queue.
    # Default is the stage-proven name; override per environment. See HANDOFF.md
    # §5–§6 + "KYC link via Fyno" for the exact row/template to register.
    notification_name_reply: str = Field(default="CustomReply")

    # Dedicated FYNO event/template for the very first menu shown on a new
    # session. The welcome header / layout lives in the template; the bot only
    # feeds the menu body through ``first_menu_body_param``. Sent as a one-shot
    # ``pending_template`` directive instead of the free-text CustomReply.
    notification_name_first_menu: str = Field(default="WA_JOURNEY_FIRST_MENU_EVENT")
    # Body variable name in the WA_JOURNEY_FIRST_MENU_EVENT template (its CODE
    # view); the key inside the FYNO event ``data`` fed the MENU_PROMPT text.
    first_menu_body_param: str = Field(default="body")

    # Dedicated FYNO event/template for the KYC web-link step (button template),
    # sent instead of the free-text reply when the journey hands out the
    # (per-user) DigiLocker URL. ``kyc_link_url_param`` MUST match the template's
    # URL variable name in its <> CODE view (the key inside the FYNO event ``data``).
    notification_name_kyc_link: str = Field(default="KYC_WEB_LINK_TEMPLATE")
    # MUST match the URL handlebar in the WA_JOURNEY_WEB_KYC_LINK template's
    # Call-To-Action button (its CODE view): currently ``{{kycUrl}}``.
    kyc_link_url_param: str = Field(default="kycUrl")

    # Dedicated FYNO event/template for the Account Aggregator (bank-statement)
    # step, sent when LMS pushes a BS_REQUIRED event. The webview/consent URL is
    # fed through ``aa_url_param`` (its handlebar in the template's CODE view).
    notification_name_aa_intro: str = Field(default="WA_JOURNEY_AA_INTRO_EVENT")
    aa_url_param: str = Field(default="aaUrl")

    # Dedicated FYNO event/template for the loan-offers message (sent on the
    # offers-ready callback). The formatted offers list is fed through
    # ``offers_body_param`` (its body handlebar in the template's CODE view).
    notification_name_offers: str = Field(default="WA_JOURNEY_OFFERS_EVENT")
    offers_body_param: str = Field(default="body")
    # When False, the KYC link is sent as a clickable URL inside the free-text
    # CustomReply (WhatsApp auto-linkifies it) instead of the FYNO button template.
    # Use this until the FYNO template is confirmed.
    kyc_link_via_template: bool = Field(default=True)
    # If set, the journey uses this URL as the KYC link verbatim (skips the
    # DigiLocker init call) — handy for sending a known clickable test link.
    kyc_link_override_url: str = Field(default="")

    # --- Backend integration (KYC + loan) ---------------------------------
    # Master switch: when False, the journey uses in-process FAKE clients so the
    # app boots and tests run with NO live backends (mirrors consumers_enabled).
    # Flip to True only once the URLs/creds below point at real services.
    backends_enabled: bool = Field(default=False)

    # When backends_enabled, how the bot reaches KYC/loan:
    #   "http" — direct HTTP to user-service + truebalance-api (needs VPC/gateway)
    #   "sqs"  — request/reply over SQS (bot stays out of the VPC; user-service +
    #            truebalance-api must run the matching request-listeners)
    backend_transport: str = Field(default="http")
    backend_rpc_timeout_seconds: float = Field(default=20.0)
    # SQS-RPC queues (backend_transport="sqs"). Bot PUBLISHES requests to the
    # per-service request queues and CONSUMES correlated responses from the
    # response queue (which this bot instance must own exclusively).
    queue_kyc_request: str = Field(default="WA_KYC_REQUEST_QUEUE")
    queue_loan_request: str = Field(default="WA_LOAN_REQUEST_QUEUE")
    queue_backend_response: str = Field(default="WA_BACKEND_RESPONSE_QUEUE")

    # Public base URL of THIS service, used to build the DigiLocker return URL
    # the user's browser is redirected to after KYC completes.
    bot_public_base_url: str = Field(default="http://localhost:8000")
    kyc_return_path: str = Field(default="/kyc/return")

    # user-service (KYC). Localhost/internal calls bypass auth; APIKEY is sent
    # verbatim (its validation is currently a no-op on the service side).
    user_service_base_url: str = Field(default="http://localhost:8061")
    user_service_api_key: str = Field(default="REPLACE_ME_USER_APIKEY")
    # Sent as the versionCode header; through the public gateway it must clear the
    # min-app-version check, so default to the web client's value.
    user_service_version_code: int = Field(default=99999)
    # A valid "web" device id (^W_[a-zA-Z0-9]{12}$) sent on the pre-auth WhatsApp
    # login calls so the gateway's andid device check passes. The session token is
    # bound to a *separate* server-generated WA_ andid returned by /login/verify.
    wa_gateway_andid: str = Field(default="W_whatsappbot1")

    # PRIMARY loan backend: truebalance-api. It owns client registration + the
    # OVD bridge + loan orders (calling tc-lms underneath), so the bot just sends
    # a plaintext userId header (the user-service userId) + context headers.
    truebalance_base_url: str = Field(default="http://localhost:8080")
    truebalance_andid: str = Field(default="whatsapp-loan-bot")
    truebalance_platform: str = Field(default="android")

    # FALLBACK only: tc-lms direct (HMAC channel auth). Not wired by default —
    # the bot reaches loans via truebalance-api above. lms_signing_secret is the
    # channel secret as BASE64; the seeded TB channel works for a local tc-lms
    # (api-key 98d5c824-... / secret SjQV...doI=, see .env.example).
    lms_base_url: str = Field(default="http://localhost:7111")
    lms_api_key: str = Field(default="REPLACE_ME_LMS_API_KEY")
    lms_signing_secret: str = Field(default="REPLACE_ME_LMS_SIGNING_SECRET_BASE64")
    lms_loan_product_id: int = Field(default=1)
    loan_default_principal: int = Field(default=50000)
    loan_default_num_repayments: int = Field(default=6)

    http_request_timeout_seconds: float = Field(default=10.0)

    # --- LLM (OpenAI) for parsing/extracting survey answers ----------------
    # (the key itself is declared once above, in the top-level LLM section)
    openai_model: str = Field(default="gpt-4o-mini")

    # --- AI Support (FAQ similarity matching) ------------------------------
    openai_embedding_model: str = Field(default="text-embedding-3-small")
    faq_dataset_path: str = Field(default="app/data/truebalance_qa_dataset.json")
    faq_similarity_threshold: float = Field(
        default=0.45,
        description="Min cosine similarity to treat a FAQ as a candidate match.",
    )
    faq_high_confidence_threshold: float = Field(
        default=0.7,
        description=(
            "At/above this score we send the FAQ answer verbatim; between the match "
            "threshold and this, the LLM rephrases/adapts the answer."
        ),
    )

    # --- Loan order submission (called when the survey completes) ----------
    order_api_url: str = Field(
        default="https://stage3-app.truebalance.io/tb-api/v2/v2/common/order"
    )
    offers_api_url: str = Field(
        default="https://stage3-app.truebalance.io/tb-api/v2/loan-applications/offers"
    )
    order_platform: str = Field(default="WEB")
    order_purchase_type: str = Field(default="TC_RL")
    order_product_id: int = Field(default=100)
    order_round_count: int = Field(default=12)
    order_type: str = Field(default="CASH_LOAN")
    order_contacts_size: int = Field(default=0)
    order_latitude: float = Field(default=28.45870386342063)
    order_longitude: float = Field(default=77.0727922467175)
    # personalInfo fields the survey doesn't collect — defaults for now.
    order_preferred_language: str = Field(default="HINDI")
    order_email_auth_type: str = Field(default="GOOGLE")

    # --- Auth (mint token/andid/userId from the phone number) --------------
    auth_login_url: str = Field(
        default="https://stage3.truebalance.cc/api/v2/whatsapp/login/verify"
    )
    # Seed device id sent on the login request; the response returns the
    # canonical andid we then use for the order call.
    auth_request_andid: str = Field(default="W_abc123def456")
    # OTP is not actually verified on stage ("any otp" works).
    auth_default_otp: str = Field(default="000000")
    # Sent as the versionCode header (login) and cookie (order).
    version_code: str = Field(default="99999")

    def boto3_client_kwargs(self) -> dict[str, str]:
        """Build kwargs for ``boto3.client('sqs', ...)`` from settings."""

        kwargs: dict[str, str] = {"region_name": self.aws_region}
        if self.aws_access_key_id and self.aws_secret_access_key:
            kwargs["aws_access_key_id"] = self.aws_access_key_id
            kwargs["aws_secret_access_key"] = self.aws_secret_access_key
        if self.aws_sqs_endpoint_url:
            kwargs["endpoint_url"] = self.aws_sqs_endpoint_url
        return kwargs


@lru_cache
def get_settings() -> Settings:
    """Return a cached singleton of the application settings."""

    return Settings()
