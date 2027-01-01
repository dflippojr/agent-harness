"""Who wrote each user-role message of a native conversation, and which of them a round reset keeps (#1364).

The model gets the harness's own texts (nudges, the saved state, summaries) in the user role too, so the role doesn't
tell a request from a note. A private key on the message in `sessions.context` does, and goes with it through
checkpoints, rewinds and forks:

- the harness marks what it adds: `harness_message`, and the system message, which shows that marks exist here;
- `message` marks an App's context blocks: the API sends those as information, not as the user's instructions;
- a user message without a mark is a request, whatever its text says.

A conversation from before the marks has none on its system message. There an unmarked message counts only when the
session's event log holds it as a message that was sent (`senders`). `llm` takes the private keys out of each request.
"""

from __future__ import annotations

ORIGIN = "origin"
HARNESS, REQUEST, INFORMATION = "harness", "request", "information"
CARRIED = "carried"    # on a summary: the messages sent to the session that it stands for
LEFT_OUT = "left_out"  # on a harness message: how many messages sent earlier the context no longer has
PRIVATE = frozenset({ORIGIN, CARRIED, LEFT_OUT})
EVENT_ORIGINS = {"user_message": REQUEST, "app_context": INFORMATION}

LIMIT_CHARS_PER_TOKEN = 0.3  # a tenth of the window at 3 characters a token. Not the measured ratio: a limit that moved
                             # with it could cut at a second reset what the first one kept
SHORTEN_MIN_CHARS = 1000     # with less room than this, a request is left out rather than shortened
SHORTENED = "\n[... the middle of this message is left out to save room ...]\n"
KEPT_NOTE = ("The messages that follow are what was sent to you after the first message, oldest first, in the "
             "sender's own words. The notes above may be older than they are. Where the two differ, go by the "
             "messages, and by the newest one first. Earlier ones may be done already: check before you redo one.")
LEFT_OUT_NOTE = "Messages sent earlier that are left out here to save room: {count}."


def harness_message(content: str, **private) -> dict:
    return {"role": "user", "content": content, ORIGIN: HARNESS, **private}


def message(content: str, event: str = "user_message") -> dict:
    """The context entry for what was sent to a session with an event of the type `event`."""
    sent = {"role": "user", "content": content}
    return sent if EVENT_ORIGINS.get(event, REQUEST) == REQUEST else {**sent, ORIGIN: EVENT_ORIGINS[event]}


def for_inbox(content: str, event: str) -> str | dict:
    """An inbox entry of a native session: plain text, or the marked message when it isn't a request."""
    sent = message(content, event)
    return sent if ORIGIN in sent else content


def from_inbox(entries: list[str | dict]) -> list[dict]:
    return [message(entry) if isinstance(entry, str) else entry for entry in entries]


def for_model(messages: list[dict]) -> list[dict]:
    """`messages` as a model server gets them: without the private keys."""
    return [{k: v for k, v in m.items() if k not in PRIVATE} if PRIVATE & m.keys() else m for m in messages]


def recorded(messages: list[dict]) -> bool:
    """Whether this conversation has marked the harness's own messages since it began."""
    return bool(messages) and ORIGIN in messages[0]


def senders(events: list[dict]) -> dict[str, str]:
    """Text -> origin of each message the event log says was sent, for a conversation that isn't `recorded`."""
    out: dict[str, str] = {}
    for event in events:
        origin = EVENT_ORIGINS.get(event["type"])
        if origin and out.get(event["data"].get("content")) != REQUEST:
            out[event["data"].get("content")] = origin
    return out


def sent(messages: list[dict], start: int, end: int, known: dict[str, str] | None = None) -> list[dict]:
    """What was sent to the session in messages[start:end], in order and each with its mark, also what a summary there
    stands for. `known` is `senders` for a conversation that isn't `recorded`."""
    out: list[dict] = []
    unmarked = REQUEST if recorded(messages) else None
    for m in messages[start:end]:
        out.extend(m.get(CARRIED) or [])
        content = m.get("content") or ""
        origin = (m.get(ORIGIN) or unmarked or (known or {}).get(content)) if m.get("role") == "user" else None
        if origin in (REQUEST, INFORMATION):
            out.append({"role": "user", "content": content, ORIGIN: origin})
    return out


def limit_chars(context_tokens: int) -> int:
    return int(LIMIT_CHARS_PER_TOKEN * context_tokens)


def _shorten(text: str, limit: int) -> str:
    keep = limit - len(SHORTENED)
    return text[:keep - keep // 2] + SHORTENED + text[len(text) - keep // 2:]


def within(older: list[dict], newer: list[dict], limit: int) -> tuple[list[dict], int]:
    """(What stays of `older`, how many of them don't). `newer` stays in any case and uses up the limit too, so what one
    reset keeps the next one keeps as well. The newest request of all is never cut. The others get the room that is
    left, newest first; then the newest request that didn't fit is shortened into what is still left. Information, in
    `newer` too, only uses what the requests leave."""
    def size(origin: str) -> int:
        return sum(len(m["content"]) for m in newer if m[ORIGIN] == origin)
    kept: dict[int, dict] = {}
    room = limit - size(REQUEST)

    def fill(origin: str) -> list[int]:
        nonlocal room
        over = []
        for i in reversed(range(len(older))):
            if older[i][ORIGIN] != origin:
                continue
            newest = origin == REQUEST and not kept and not over and not any(m[ORIGIN] == REQUEST for m in newer)
            if newest or len(older[i]["content"]) <= room:
                kept[i] = older[i]
                room -= len(older[i]["content"])
            else:
                over.append(i)
        return over
    over = fill(REQUEST)
    if over and room >= SHORTEN_MIN_CHARS:
        kept[over[0]] = {**older[over[0]], "content": _shorten(older[over[0]]["content"], room)}
        room = 0
    room -= size(INFORMATION)
    fill(INFORMATION)
    return [kept[i] for i in sorted(kept)], len(older) - len(kept)


def standing(kept: list[dict], left_out: int) -> list[dict]:
    """The messages a rewritten context holds for `kept`: a note of the harness, then each of them as it was sent."""
    lines = ([KEPT_NOTE] if kept else []) + ([LEFT_OUT_NOTE.format(count=left_out)] if left_out else [])
    return [harness_message(" ".join(lines), **{LEFT_OUT: left_out}), *kept] if lines else []


def is_note(message: dict) -> bool:
    """Whether this is the note `standing` puts before the messages it keeps."""
    return LEFT_OUT in message and CARRIED not in message
