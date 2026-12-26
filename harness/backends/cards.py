"""The card of a stored approval, read again (`card_text` writes it)."""

from __future__ import annotations

from ..policy import canonical_args
from . import claude, codex
from .card_text import FIELD, beside


def beside_call(tool: str, args: dict, detail: str) -> tuple[str, str] | None:
    """What a hosted CLI's approval card says beside the call itself: the card's words for it and the text, ("", "")
    for nothing. None when `detail` is not the card of this call, or has something else on it."""
    card = _card(tool, args)
    return None if card is None else beside(detail, card)


def _card(tool: str, args: dict) -> str | None:
    make = codex.call_card if tool in ("exec_command", "apply_patch") else claude.call_card
    try:
        return make(tool, args)
    except (AttributeError, KeyError, TypeError):  # arguments stored in another form
        return None


def in_former_form(approval: dict) -> bool:
    """Whether a stored approval's text is not a card of its own call, so that no request can match it any more. How the
    text starts does not say: it can be the model's words alone."""
    card, detail = _card(approval["tool"], approval["args"]), approval["detail"]
    return card is None or not (detail == card or detail.startswith(f"{card}\n{FIELD}"))


def about_call(approval: dict, tool: str, args: dict) -> bool:
    """Whether a stored approval is about this call, whatever its card showed. This never lets a call run (an approval
    answers a request by its equal arguments and its card): it is for a denial that still holds, and for a card that a
    new one replaces."""
    if approval["tool"] != tool:
        return False
    stored = approval["args"]
    if tool == "exec_command":
        # A request names these today; a stored approval may not. A port that a card in today's form leaves out is
        # unknown, and that is another target than a known one.
        since = {"environment", "from_item", *(["port"] if in_former_form(approval) else [])}
        args = {key: value for key, value in args.items() if key in stored or key not in since}
    if tool == "Bash":  # its description is text the model writes about the command, in other words each time
        stored, args = ({key: value for key, value in side.items()
                         if key != "description" or not isinstance(value, str)} for side in (stored, args))
    return canonical_args(stored) == canonical_args(args)
