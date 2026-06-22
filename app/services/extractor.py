"""LLM extraction of survey parameters from a user's free-text answer.

``Extractor`` is the contract; ``OpenAIExtractor`` is the real implementation
(OpenAI JSON mode), and ``FakeExtractor`` is a deterministic stand-in for tests.
"""

from __future__ import annotations

import abc
import json
from typing import Any

from app.core.config import Settings
from app.core.logging import get_logger
from app.services.survey_schema import Block, Param

logger = get_logger(__name__)


class Extractor(abc.ABC):
    """Extracts/infers a block's parameters from a user message."""

    @abc.abstractmethod
    async def extract(
        self, block: Block, user_text: str, focus_param: Param | None = None
    ) -> dict[str, Any]:
        """Return a dict of {param_name: value | None} for the block's params.

        ``focus_param`` (set on a fallback re-ask) tells the extractor the reply
        most likely answers that one field — so a bare answer maps correctly.
        """


def _describe(param: Param) -> str:
    if param.enum:
        if param.labels:
            opts = ", ".join(f"{v} ({param.labels.get(v, v)})" for v in param.enum)
            return (
                f"- {param.name}: pick the best-matching code from [{opts}]. "
                "Return the CODE (left of the parenthesis), else null"
            )
        return f"- {param.name}: one of {param.enum}, else null"
    if param.kind == "numeric":
        return f"- {param.name}: a number between {param.minimum} and {param.maximum}, else null"
    if param.kind == "email":
        return f"- {param.name}: a valid email address, else null"
    return f"- {param.name}: a short string, else null"


def build_prompt(
    block: Block, user_text: str, focus_param: Param | None = None
) -> tuple[str, str]:
    """Build the (system, user) messages for the extraction call."""

    names = [p.name for p in block.params]
    fields = "\n".join(_describe(p) for p in block.params)
    system = (
        "You extract structured loan-application fields from a user's WhatsApp "
        "message. Return ONLY a JSON object with exactly these keys: "
        f"{', '.join(names)}. Use null for any field you cannot confidently "
        "extract or infer. Enum fields must be one of the allowed values exactly. "
        "Numeric fields must be plain numbers (no currency symbols or commas)."
    )
    if focus_param is not None:
        system += (
            f" The user was just asked specifically for '{focus_param.name}' "
            f"(prompt: {focus_param.fallback_prompt!r}), so their reply most likely "
            f"IS the value for '{focus_param.name}' — map it there even if it's terse."
        )
    user = f"Fields to extract:\n{fields}\n\nUser message: {user_text!r}\n\nReturn the JSON object."
    return system, user


class OpenAIExtractor(Extractor):
    """Extractor backed by the OpenAI Chat Completions API (JSON mode)."""

    def __init__(self, settings: Settings) -> None:
        from openai import AsyncOpenAI  # imported lazily so tests don't need the dep

        self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        self._model = settings.openai_model

    async def extract(
        self, block: Block, user_text: str, focus_param: Param | None = None
    ) -> dict[str, Any]:
        system, user = build_prompt(block, user_text, focus_param)
        try:
            resp = await self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format={"type": "json_object"},
                temperature=0,
            )
            content = resp.choices[0].message.content or "{}"
            data = json.loads(content)
            return data if isinstance(data, dict) else {}
        except Exception as exc:  # noqa: BLE001 - never let LLM errors crash the consumer
            logger.error("llm_extract_failed", block=block.key, error=str(exc))
            return {}


class FakeExtractor(Extractor):
    """Deterministic extractor for tests: returns a preset dict per block key."""

    def __init__(self, results: dict[str, dict[str, Any]] | None = None) -> None:
        self._results = results or {}

    async def extract(
        self, block: Block, user_text: str, focus_param: Param | None = None
    ) -> dict[str, Any]:
        return dict(self._results.get(block.key, {}))
