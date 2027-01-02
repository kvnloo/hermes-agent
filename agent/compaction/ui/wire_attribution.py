"""Wire-only ``api_content`` token attribution for context breakdown displays."""
from __future__ import annotations

from typing import Any


def has_wire_sidecar(msg: Any) -> bool:
    """True when ``_wire_message_shadow`` substitutes ``api_content`` for ``content``."""
    return (
        isinstance(msg, dict)
        and msg.get("role") in ("user", "assistant")
        and isinstance(msg.get("api_content"), str)
        and bool(msg["api_content"])
        and not isinstance(msg.get("content"), list)
    )


def split_conversation_and_injected(messages: list[dict]) -> tuple[int, int]:
    """Split wire message tokens into visible conversation vs. wire-only ``api_content`` overhead."""
    from agent.model_metadata import estimate_messages_tokens_rough

    wire_total = estimate_messages_tokens_rough(messages)
    if not any(has_wire_sidecar(m) for m in messages):
        return wire_total, 0
    injected = 0
    for m in messages:
        if not has_wire_sidecar(m):
            continue
        plain = {k: v for k, v in m.items() if k != "api_content"}
        delta = estimate_messages_tokens_rough([m]) - estimate_messages_tokens_rough([plain])
        if delta > 0:
            injected += delta
    injected = min(injected, wire_total)
    return wire_total - injected, injected
