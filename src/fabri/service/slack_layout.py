"""Block Kit layout for a bot's answer in a Slack thread.

``reply_blocks`` builds one shape that reads at a glance, top to bottom:

    header      a short bold title (plain text)
    chips       a context line of small labels: kind, priority, area
    body        the answer itself (mrkdwn section)
    facts       "Label / value" pairs in Slack's two column grid
    footer      a grey context line: what was checked, how long it took
    divider + actions   buttons, plus an optional overflow ("..." menu)
    hint        a grey context line under the buttons

Every part is optional except the body. ``reply_text`` gives the matching
plain text for the message's ``text`` field, which Slack shows in
notifications and in clients that cannot draw blocks.

Slack rejects a whole message when one block breaks a limit, so this module
cuts text to the limit (with "...") and drops extras past a count limit
instead of letting the post fail. The limits are the module constants below.

Text goes into mrkdwn as given, so a caller can pass links and mentions it
built. Run anything that came from a model or a third party through
``escape_text`` first: it escapes ``&``, ``<`` and ``>``, which is what stops
Slack from reading a mention or a link in it.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

HEADER_TEXT_MAX = 150
SECTION_TEXT_MAX = 3000
FIELD_TEXT_MAX = 2000
FIELDS_MAX = 10
CONTEXT_TEXT_MAX = 2000
CONTEXT_ELEMENTS_MAX = 10
ACTION_ELEMENTS_MAX = 25
BUTTON_TEXT_MAX = 75
BUTTON_VALUE_MAX = 2000
ACTION_ID_MAX = 255
BLOCK_ID_MAX = 255
OVERFLOW_OPTIONS_MIN = 2
OVERFLOW_OPTIONS_MAX = 5
OPTION_TEXT_MAX = 75
OPTION_VALUE_MAX = 150
BLOCKS_MAX = 50
# chat.postMessage truncates ``text`` past this; keep the fallback under it.
FALLBACK_TEXT_MAX = 4000


def escape_text(text: str) -> str:
    """Escape ``&``, ``<`` and ``>`` the way Slack's mrkdwn expects."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def cut(text: str, limit: int) -> str:
    """Return ``text`` at most ``limit`` characters long, ending in "..." when cut."""
    if len(text) <= limit:
        return text
    return text[: max(limit - 3, 0)].rstrip() + "..."[: limit]


@dataclass(frozen=True)
class Button:
    """One button in the actions row. ``style`` is "primary", "danger" or None."""

    action_id: str
    text: str
    value: str = ""
    style: str | None = None
    url: str | None = None

    def block(self) -> dict[str, object]:
        out: dict[str, object] = {
            "type": "button",
            "action_id": self.action_id[:ACTION_ID_MAX],
            "text": {"type": "plain_text", "text": cut(self.text, BUTTON_TEXT_MAX), "emoji": True},
        }
        if self.value:
            out["value"] = self.value[:BUTTON_VALUE_MAX]
        if self.style in ("primary", "danger"):
            out["style"] = self.style
        if self.url:
            out["url"] = self.url
        return out


@dataclass(frozen=True)
class Overflow:
    """The "..." menu at the end of the actions row: (value, label) choices.

    Slack needs two to five options. With fewer than two the menu is left
    out; past five the rest are dropped.
    """

    action_id: str
    options: Sequence[tuple[str, str]]

    def block(self) -> dict[str, object] | None:
        options = list(self.options)[:OVERFLOW_OPTIONS_MAX]
        if len(options) < OVERFLOW_OPTIONS_MIN:
            return None
        return {
            "type": "overflow",
            "action_id": self.action_id[:ACTION_ID_MAX],
            "options": [
                {"text": {"type": "plain_text", "text": cut(label, OPTION_TEXT_MAX)},
                 "value": value[:OPTION_VALUE_MAX]}
                for value, label in options
            ],
        }


def header_block(text: str, block_id: str | None = None) -> dict[str, object]:
    block: dict[str, object] = {
        "type": "header",
        "text": {"type": "plain_text", "text": cut(" ".join(text.split()), HEADER_TEXT_MAX), "emoji": True},
    }
    return _with_id(block, block_id)


def section_block(text: str, block_id: str | None = None) -> dict[str, object]:
    block: dict[str, object] = {"type": "section", "text": {"type": "mrkdwn", "text": cut(text, SECTION_TEXT_MAX)}}
    return _with_id(block, block_id)


def context_block(texts: Sequence[str], block_id: str | None = None) -> dict[str, object] | None:
    """A grey context line, one element per non-empty text. None when all are empty."""
    elements = [{"type": "mrkdwn", "text": cut(text, CONTEXT_TEXT_MAX)} for text in texts if text]
    if not elements:
        return None
    return _with_id({"type": "context", "elements": elements[:CONTEXT_ELEMENTS_MAX]}, block_id)


def facts_blocks(facts: Sequence[tuple[str, str]], block_id: str | None = None) -> list[dict[str, object]]:
    """Lay (label, value) pairs out as a two column grid.

    The first FIELDS_MAX pairs become fields; any past that go on one grey
    context line under the grid so nothing is lost.
    """
    shown = [(label, value) for label, value in facts if label or value]
    fields = [{"type": "mrkdwn", "text": cut(f"*{label}*\n{value}" if label else value, FIELD_TEXT_MAX)}
              for label, value in shown[:FIELDS_MAX]]
    blocks: list[dict[str, object]] = []
    if fields:
        blocks.append(_with_id({"type": "section", "fields": fields}, block_id))
    rest = shown[FIELDS_MAX:]
    if rest:
        line = "  ·  ".join(f"*{label}* {value}" if label else value for label, value in rest)
        extra = context_block([line])
        if extra is not None:
            blocks.append(extra)
    return blocks


def actions_block(
    buttons: Sequence[Button], overflow: Overflow | None = None, block_id: str | None = None
) -> dict[str, object] | None:
    """The buttons row, with the overflow menu last. None when it would be empty."""
    elements: list[dict[str, object]] = [button.block() for button in buttons]
    menu = overflow.block() if overflow is not None else None
    if menu is not None:
        elements = elements[: ACTION_ELEMENTS_MAX - 1] + [menu]
    if not elements:
        return None
    return _with_id({"type": "actions", "elements": elements[:ACTION_ELEMENTS_MAX]}, block_id)


def reply_blocks(
    body: str,
    *,
    title: str | None = None,
    chips: Sequence[str] = (),
    facts: Sequence[tuple[str, str]] = (),
    footer: str | None = None,
    buttons: Sequence[Button] = (),
    overflow: Overflow | None = None,
    hint: str | None = None,
    extra: Sequence[dict[str, object]] = (),
    block_prefix: str = "reply",
) -> list[dict[str, object]]:
    """Return the blocks for one answer, in the order the module docstring shows.

    ``extra`` blocks (a code snippet, an image) go after the facts. Block ids
    are ``<block_prefix>_title``, ``_chips``, ``_body``, ``_facts``,
    ``_footer``, ``_actions`` and ``_hint``, so an interaction handler can
    find the part it needs. The result never holds more than BLOCKS_MAX
    blocks; the action row and hint are kept and ``extra`` is cut first.
    """
    def bid(part: str) -> str:
        return f"{block_prefix}_{part}"[:BLOCK_ID_MAX]

    head: list[dict[str, object]] = []
    if title and title.strip():
        head.append(header_block(title, bid("title")))
    chip_line = context_block(chips, bid("chips"))
    if chip_line is not None:
        head.append(chip_line)
    head.append(section_block(body, bid("body")))
    head.extend(facts_blocks(facts, bid("facts")))
    middle = list(extra)
    tail: list[dict[str, object]] = []
    footer_line = context_block([footer or ""], bid("footer"))
    if footer_line is not None:
        tail.append(footer_line)
    row = actions_block(buttons, overflow, bid("actions"))
    hint_line = context_block([hint or ""], bid("hint"))
    if row is not None:
        tail.append({"type": "divider"})
        tail.append(row)
        if hint_line is not None:
            tail.append(hint_line)
    room = max(BLOCKS_MAX - len(head) - len(tail), 0)
    return head + middle[:room] + tail


def reply_text(
    body: str,
    *,
    title: str | None = None,
    facts: Sequence[tuple[str, str]] = (),
    footer: str | None = None,
) -> str:
    """The plain fallback for ``text``: title, body, facts one per line, footer."""
    lines: list[str] = []
    if title and title.strip():
        lines.append(f"*{' '.join(title.split())}*")
    lines.append(body)
    fact_lines = [f"{label}: {value}" if label else value for label, value in facts if label or value]
    if fact_lines:
        lines.append("")
        lines.extend(fact_lines)
    if footer:
        lines.append(footer)
    return cut("\n".join(lines), FALLBACK_TEXT_MAX)


def _with_id(block: dict[str, object], block_id: str | None) -> dict[str, object]:
    if block_id:
        block["block_id"] = block_id[:BLOCK_ID_MAX]
    return block
