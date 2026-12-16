from __future__ import annotations

from dataclasses import dataclass, field
from math import ceil


MAX_CONTEXT_FRACTION = 0.7
_BYTES_PER_ESTIMATED_TOKEN = 3


def _estimate_text_tokens(text: str) -> int:
    return ceil(len(text.encode("utf-8")) / _BYTES_PER_ESTIMATED_TOKEN)


def _estimate_messages_tokens(messages: list[dict[str, str]]) -> int:
    return sum(_estimate_text_tokens(message["content"]) + 4 for message in messages)


@dataclass
class OllamaConversation:
    system_prompt: str
    num_ctx: int
    messages: list[dict[str, str]] = field(init=False)
    used_tokens: int = field(init=False)
    turns: int = field(init=False, default=0)
    _prompt_tokens: int | None = field(init=False, default=None)
    _output_tokens: int | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self._reset()

    def _reset(self) -> None:
        self.messages = [{"role": "system", "content": self.system_prompt}]
        self.used_tokens = _estimate_messages_tokens(self.messages)
        self.turns = 0
        self._prompt_tokens = None
        self._output_tokens = None

    def messages_for(
        self, user_message: str, expected_response: str = ""
    ) -> list[dict[str, str]]:
        self._prompt_tokens = None
        self._output_tokens = None
        estimated_next_turn = (
            _estimate_text_tokens(user_message)
            + 4
            + max(128, ceil(_estimate_text_tokens(expected_response) * 1.25))
        )
        context_budget = int(self.num_ctx * MAX_CONTEXT_FRACTION)
        if self.turns and self.used_tokens + estimated_next_turn > context_budget:
            self._reset()
        return [
            *self.messages,
            {"role": "user", "content": user_message},
        ]

    def record_usage(self, prompt_tokens: object, output_tokens: object) -> None:
        self._prompt_tokens = (
            prompt_tokens
            if type(prompt_tokens) is int and prompt_tokens >= 0
            else None
        )
        self._output_tokens = (
            output_tokens
            if type(output_tokens) is int and output_tokens >= 0
            else None
        )

    def record_turn(self, user_message: str, assistant_message: str) -> None:
        self.messages.extend(
            [
                {"role": "user", "content": user_message},
                {"role": "assistant", "content": assistant_message},
            ]
        )
        self.turns += 1
        if self._prompt_tokens is not None and self._output_tokens is not None:
            self.used_tokens = self._prompt_tokens + self._output_tokens
        else:
            self.used_tokens = _estimate_messages_tokens(self.messages)
        self._prompt_tokens = None
        self._output_tokens = None
