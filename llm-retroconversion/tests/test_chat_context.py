from __future__ import annotations

import sys
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from modules.chat_context import OllamaConversation


def test_conversation_reuses_validated_turns_within_context_budget() -> None:
    conversation = OllamaConversation("system prompt", 2048)
    conversation.record_usage(100, 20)
    conversation.record_turn("first element", "UNCHANGED")

    messages = conversation.messages_for("second element", "<bindingDesc/>")

    assert [message["role"] for message in messages] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert messages[1]["content"] == "first element"
    assert messages[2]["content"] == "UNCHANGED"
    assert messages[3]["content"] == "second element"


def test_conversation_resets_before_next_turn_exceeds_context_budget() -> None:
    conversation = OllamaConversation("system prompt", 512)
    conversation.record_usage(300, 40)
    conversation.record_turn("first element", "UNCHANGED")

    messages = conversation.messages_for("second element", "<bindingDesc/>")

    assert [message["role"] for message in messages] == ["system", "user"]
    assert messages[1]["content"] == "second element"
