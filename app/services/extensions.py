"""Future extension contracts.

Abstract interfaces marking planned extension points. They are intentionally
unimplemented — only the contracts exist so surrounding code can depend on
stable abstractions:

* :class:`LLMService` — natural-language understanding/generation.
* :class:`ToolExecutor` — execution of tool/function calls requested by the LLM.

(The loan journey is now implemented concretely in
:mod:`app.services.loan_journey`.)
"""

from __future__ import annotations

import abc
from typing import Any


class LLMService(abc.ABC):
    """Contract for a large-language-model provider."""

    @abc.abstractmethod
    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> Any:
        """Generate a model response for the given conversation messages."""
        raise NotImplementedError


class ToolExecutor(abc.ABC):
    """Contract for executing tool/function calls requested by the LLM."""

    @abc.abstractmethod
    async def execute(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """Execute a named tool and return its result."""
        raise NotImplementedError
