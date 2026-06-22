"""Survey block + parameter schema (from the loan-journey spec).

Each block has a primary prompt and a set of parameters. The LLM extracts/infers
the parameter values from the user's free-text answer; we validate each against
its type/enum/bounds, and if a *required* one is null/invalid we re-ask with its
fallback prompt.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Param:
    name: str
    kind: str  # "numeric" | "enum" | "string" | "email"
    fallback_prompt: str
    enum: list[str] | None = None
    # Human meaning of each enum code (code -> label). Fed to the LLM so it can
    # map natural language ("12th pass") to the opaque code ("GRADE_3").
    labels: dict[str, str] | None = None
    minimum: float | None = None
    maximum: float | None = None
    required: bool = True  # inference-only fields are best-effort (required=False)


@dataclass(frozen=True)
class Block:
    key: str
    prompt: str
    params: list[Param] = field(default_factory=list)


BLOCKS: list[Block] = [
    Block(
        key="block1",
        prompt=(
            "Welcome. I can check your loan eligibility in less than 2 minutes. "
            "How much money do you need, and what are you planning to use it for? "
            "(Example: 'I need 50,000 for a medical emergency')"
        ),
        params=[
            Param(
                "loanAmount", "numeric", minimum=10000, maximum=1000000,
                fallback_prompt=(
                    "Please enter the exact amount you want to borrow "
                    "(minimum ₹10,000, maximum ₹10,00,000)."
                ),
            ),
            Param(
                "purpose", "enum",
                enum=["FOR_MEDICAL", "FOR_MARRIAGE", "FOR_SHOPPING", "FOR_EDUCATION",
                      "VACATION_TRAVEL", "LOAN_REPAYMENT", "OTHER"],
                labels={
                    "FOR_MEDICAL": "Medical emergency",
                    "FOR_MARRIAGE": "Wedding / function",
                    "FOR_SHOPPING": "Shopping",
                    "FOR_EDUCATION": "Education",
                    "VACATION_TRAVEL": "Travel",
                    "LOAN_REPAYMENT": "Repaying another loan",
                    "OTHER": "Other",
                },
                fallback_prompt="What's the loan for?",
            ),
        ],
    ),
    Block(
        key="block2",
        prompt=(
            "Awesome. To match you with the best loan offer, tell me about your work: "
            "what is your role and company, your monthly income, and how long have you "
            "been working there? (Example: 'Software developer at Infosys making 85k a "
            "month, credited on the 31st via bank transfer. Been here 4 years.')"
        ),
        params=[
            Param("company", "string", maximum=50,
                  fallback_prompt="What is the name of your company or institution?"),
            Param("monthlyIncome", "numeric", minimum=25001, maximum=100000000,
                  fallback_prompt="Please enter your average monthly income in rupees (minimum ₹25,001):"),
            Param("salaryPaymentMethod", "enum",
                  enum=["BANK_TRANSFER", "CHEQUE", "CASH"],
                  fallback_prompt="How do you receive your income? Bank transfer, Cheque, or Cash?"),
            Param("workPeriod", "enum",
                  enum=["LEVEL_1", "LEVEL_2", "LEVEL_3", "LEVEL_4", "LEVEL_5"],
                  labels={
                      "LEVEL_1": "About 1 year (or less)",
                      "LEVEL_2": "About 2 years",
                      "LEVEL_3": "About 3 years",
                      "LEVEL_4": "About 4 years",
                      "LEVEL_5": "5 years or more",
                  },
                  fallback_prompt="How long have you worked at your current job?"),
            Param("payday", "numeric", minimum=1, maximum=31,
                  fallback_prompt="On which day of the month (1-31) do you receive your salary?"),
            # Inference fields — best-effort, not re-asked if the LLM can't infer them.
            Param("occupation", "enum",
                  enum=["SALARIED", "SELF_EMPLOYED", "STUDENT", "HOUSEWIFE"],
                  labels={
                      "SALARIED": "Salaried",
                      "SELF_EMPLOYED": "Self-employed / business owner",
                      "STUDENT": "Student",
                      "HOUSEWIFE": "Home-maker / unemployed",
                  },
                  required=False, fallback_prompt="What is your current employment type?"),
            # NOTE: "ENTERTAINTMENT" is spelled exactly as the API expects (their typo).
            Param("industry", "enum",
                  enum=["AGRICULTURE", "AUTOMOBILE", "AVIATION", "BFSI", "E_COMMERCE",
                        "EDUCATION", "FOOD", "IT", "MANUFACTURING", "ENTERTAINTMENT",
                        "MEDICAL", "PHARMACEUTICALS", "REAL_ESTATE", "RETAIL", "SPORTS",
                        "TOURISM", "TRANSPORT", "TELECOMMUNICATION", "TEXTILES", "OTHERS"],
                  labels={
                      "AGRICULTURE": "Agriculture & forestry",
                      "AUTOMOBILE": "Automobile",
                      "AVIATION": "Aviation",
                      "BFSI": "Banking, financial services & insurance",
                      "E_COMMERCE": "E-commerce",
                      "EDUCATION": "Education & training",
                      "FOOD": "Food service",
                      "IT": "IT / BPO / software",
                      "MANUFACTURING": "Manufacturing",
                      "ENTERTAINTMENT": "Media & entertainment",
                      "MEDICAL": "Medical / healthcare",
                      "PHARMACEUTICALS": "Pharmaceuticals",
                      "REAL_ESTATE": "Real estate & construction",
                      "RETAIL": "Retail",
                      "SPORTS": "Sports & recreation",
                      "TOURISM": "Tourism & hospitality",
                      "TRANSPORT": "Transport",
                      "TELECOMMUNICATION": "Telecommunication",
                      "TEXTILES": "Textiles",
                      "OTHERS": "Other / anything else",
                  },
                  required=False, fallback_prompt="Which industry does your work fall into?"),
            Param("job", "enum",
                  enum=["MANAGER", "BANKER", "SALES", "ENGINEER", "DOCTOR", "TEACHER", "OTHER"],
                  required=False, fallback_prompt="What is your functional job role?"),
            Param("employmentType", "enum",
                  enum=["REGULAR", "CONTRACTUAL", "PART_TIME", "FREELANCE", "OTHER"],
                  required=False, fallback_prompt="What is your employment nature?"),
        ],
    ),
    Block(
        key="block3",
        prompt=(
            "Perfect. A couple of quick personal details: your marital status, your "
            "highest level of education, where you live (residence pincode), and do "
            "you live in a rented or self-owned place? (Example: 'Single, Bachelor's "
            "degree, pincode 132140, living in a rented apartment')"
        ),
        params=[
            Param("marriageStatus", "enum", enum=["SINGLE", "MARRIAGE", "DIVORCED"],
                  labels={
                      "SINGLE": "Single",
                      "MARRIAGE": "Married",
                      "DIVORCED": "Divorced / widowed",
                  },
                  fallback_prompt="What is your marital status?"),
            Param("education", "enum",
                  enum=["GRADE_1", "GRADE_2", "GRADE_3", "GRADE_4", "GRADE_5"],
                  labels={
                      "GRADE_1": "Below 10th",
                      "GRADE_2": "10th pass",
                      "GRADE_3": "12th pass",
                      "GRADE_4": "Graduate / diploma",
                      "GRADE_5": "Post-graduate / doctorate",
                  },
                  fallback_prompt="What is your highest level of education?"),
            Param("pincode", "numeric", minimum=100000, maximum=999999,
                  fallback_prompt="What is your 6-digit residence pincode?"),
            Param("accommodationType", "enum",
                  enum=["OWN", "RENTED", "PARENTAL"],
                  labels={
                      "OWN": "Self-owned",
                      "RENTED": "Rented",
                      "PARENTAL": "Parental / relative's place",
                  },
                  fallback_prompt="What kind of place do you live in?"),
        ],
    ),
    Block(
        key="block4",
        prompt="Have you taken out a loan product before? And what's your email address — we'll use it to securely share your evaluation.",
        params=[
            Param("financialExperience", "enum",
                  enum=["YES_KNOW", "YES_DONT_KNOW", "NO"],
                  labels={
                      "YES_KNOW": "Yes, and I know my credit score",
                      "YES_DONT_KNOW": "Yes, but I don't know my credit score",
                      "NO": "No, never taken a loan",
                  },
                  fallback_prompt="Have you taken a loan before?"),
            Param("email", "email",
                  fallback_prompt="What is your email address? We'll use it to securely share your evaluation."),
        ],
    ),
]


def block_by_key(key: str) -> Block | None:
    return next((b for b in BLOCKS if b.key == key), None)
