"""The card of a stored approval, read again (`card_text` writes it)."""

from __future__ import annotations

from . import claude, codex
from .card_text import beside


def beside_call(tool: str, args: dict, detail: str) -> tuple[str, str] | None:
    """What a hosted CLI's approval card says beside the call itself: the card's words for it and the text, ("", "")
    for nothing. None when `detail` is not the card of this call, or has something else on it."""
    make = codex.call_card if tool in ("exec_command", "apply_patch") else claude.call_card
    try:
        card = make(tool, args)
    except (AttributeError, KeyError, TypeError):  # arguments stored in another form
        return None
    return beside(detail, card)
