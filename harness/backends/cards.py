"""The card of a stored approval, read again (`card_text` writes it)."""

from __future__ import annotations

from ..policy import canonical_args
from . import claude, codex
from .card_text import beside, in_former_form


def beside_call(tool: str, args: dict, detail: str) -> tuple[str, str] | None:
    """What a hosted CLI's approval card says beside the call itself: the card's words for it and the text, ("", "")
    for nothing. None when `detail` is not the card of this call, or has something else on it."""
    make = codex.call_card if tool in ("exec_command", "apply_patch") else claude.call_card
    try:
        card = make(tool, args)
    except (AttributeError, KeyError, TypeError):  # arguments stored in another form
        return None
    return beside(detail, card)


# What a Codex command's arguments name beside the ones that were stored with a card in the former form.
_NAMED_SINCE = ("environment", "from_item", "port")


def about_call(approval: dict, tool: str, args: dict) -> bool:
    """Whether a stored approval is about this call, whatever its card showed. This never lets a call run (an approval
    answers a request by its equal arguments and its card): it is for a denial that still holds, and for a card that a
    new one replaces."""
    if approval["tool"] != tool:
        return False
    stored = approval["args"]
    if tool == "exec_command" and in_former_form(approval["detail"]):
        args = {key: value for key, value in args.items() if key in stored or key not in _NAMED_SINCE}
    return canonical_args(stored) == canonical_args(args)
