"""True Balance loan-support tool.

The one and only LLM task in this service: turn a user's WhatsApp messages into
structured loan-support guidance for the CL / LVL products. Ported from the
ai-chatbot ``tools/loan_support_tool.py`` (no workflow graph — a single grounded
LLM call).
"""

from __future__ import annotations

from typing import List, Optional

from langchain_core.prompts import ChatPromptTemplate
from pydantic import BaseModel, Field

from app.services.llm import get_llm

# Grounding knowledge for the loan products. The LLM must rely on this rather
# than its own assumptions about True Balance products.
PRODUCT_KNOWLEDGE = """
CL (Cash Loan): A loan the user can use for personal purposes. The most common and
general-purpose loan product, similar to what other companies offer.

LVL (Levelup Loan): Starts from a small amount and the available loan amount grows as the
user keeps repaying. Designed for customers whose income is not documented/proven, so they
prove their creditworthiness through their own repayment behaviour.

WL (Welcome Loan): For users acquired via R&E who can easily get a loan; ticket size is small.
(Background only - focus support answers on CL and LVL.)
""".strip()


class RelevantProduct(BaseModel):
    product: str = Field(description="Product code, e.g. 'CL' or 'LVL'")
    name: str = Field(description="Full product name, e.g. 'Cash Loan'")
    info: str = Field(description="Short factual description of the product")
    relevance: str = Field(description="Why this product is relevant to the user's situation")


class LoanSupportResult(BaseModel):
    summary: str = Field(description="Short summary of the user's situation from their past responses")
    suggested_reply: str = Field(description="A helpful support reply to send to the user")
    relevant_products: List[RelevantProduct] = Field(
        description="The loan products (CL/LVL) relevant to this user, with reasons"
    )
    needs_human_escalation: bool = Field(
        description="True if the issue is a complaint/dispute or account-specific problem a human agent must handle"
    )


prompt = ChatPromptTemplate.from_messages([
    ("system",
     "You are a True Balance customer-support assistant helping users with the loan products "
     "CL (Cash Loan) and LVL (Levelup Loan).\n"
     "Use ONLY the following product knowledge for any product facts - do not invent details:\n"
     "{products}\n\n"
     "Based on the user's past responses, produce:\n"
     "- a short summary of their situation,\n"
     "- a friendly, accurate suggested reply,\n"
     "- the relevant products (CL/LVL) with why each applies,\n"
     "- whether a human agent is needed (set needs_human_escalation true for complaints, "
     "disputes, or account-specific issues you cannot resolve from product knowledge alone)."),
    ("human",
     "User id: {user_id}\n\nUser's past responses (oldest to newest):\n{history}"),
])


def generate_loan_support(past_responses: List[str], user_id: Optional[str] = None) -> dict:
    """Turn a user's past responses into structured True Balance loan-support guidance.

    Returns a dict with keys: ``summary``, ``suggested_reply``, ``relevant_products``
    and ``needs_human_escalation``.
    """

    llm = get_llm().with_structured_output(LoanSupportResult)
    chain = prompt | llm
    result: LoanSupportResult = chain.invoke({
        "products": PRODUCT_KNOWLEDGE,
        "history": "\n".join(f"- {r}" for r in past_responses) or "(no past responses provided)",
        "user_id": user_id or "unknown",
    })
    return result.model_dump()
