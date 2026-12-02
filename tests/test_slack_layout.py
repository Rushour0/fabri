"""Block Kit reply layout: order, block ids and Slack's limits."""
from __future__ import annotations

import pytest

from fabri.service import slack_layout as layout
from fabri.service.slack_layout import Button, Overflow, reply_blocks, reply_text

pytestmark = pytest.mark.unit


def test_full_reply_order_and_ids():
    blocks = reply_blocks(
        "The answer.",
        title="Login fails on Safari",
        chips=[":beetle: *Bug*", ":file_folder: Auth"],
        facts=[("Where", "auth.py"), ("When", "since 1.2")],
        footer="Checked the code  ·  took 40s",
        buttons=[Button("open", "Open ticket", "run:1", style="primary")],
        overflow=Overflow("more", [("nb", "Not a bug"), ("dup", "Already reported")]),
        hint="React :+1: if this helped",
        block_prefix="ans",
    )
    assert [b["type"] for b in blocks] == [
        "header", "context", "section", "section", "context", "divider", "actions", "context"]
    assert [b.get("block_id") for b in blocks] == [
        "ans_title", "ans_chips", "ans_body", "ans_facts", "ans_footer", None, "ans_actions", "ans_hint"]
    assert blocks[3]["fields"][0]["text"] == "*Where*\nauth.py"
    actions = blocks[6]["elements"]
    assert actions[0]["style"] == "primary" and actions[-1]["type"] == "overflow"


def test_minimal_reply_is_just_the_body():
    assert reply_blocks("hi") == [
        {"type": "section", "text": {"type": "mrkdwn", "text": "hi"}, "block_id": "reply_body"}]


def test_text_limits_are_enforced():
    blocks = reply_blocks("b" * 5000, title="t" * 400, footer="f" * 3000, chips=["c" * 3000])
    assert len(blocks[0]["text"]["text"]) == layout.HEADER_TEXT_MAX
    assert len(blocks[1]["elements"][0]["text"]) == layout.CONTEXT_TEXT_MAX
    assert len(blocks[2]["text"]["text"]) == layout.SECTION_TEXT_MAX
    assert blocks[2]["text"]["text"].endswith("...")
    assert len(blocks[3]["elements"][0]["text"]) == layout.CONTEXT_TEXT_MAX


def test_facts_past_ten_fields_move_to_a_context_line():
    facts = [(f"L{i}", f"v{i}") for i in range(13)]
    blocks = layout.facts_blocks(facts)
    assert len(blocks[0]["fields"]) == layout.FIELDS_MAX
    assert blocks[1]["type"] == "context"
    assert "*L12* v12" in blocks[1]["elements"][0]["text"]


def test_long_field_is_cut():
    blocks = layout.facts_blocks([("L", "x" * 5000)])
    assert len(blocks[0]["fields"][0]["text"]) == layout.FIELD_TEXT_MAX


def test_context_elements_capped_at_ten():
    block = layout.context_block([f"c{i}" for i in range(15)])
    assert len(block["elements"]) == layout.CONTEXT_ELEMENTS_MAX
    assert layout.context_block(["", ""]) is None


def test_overflow_option_limits():
    assert Overflow("m", [("a", "A")]).block() is None
    menu = Overflow("m", [(f"v{i}", "x" * 100) for i in range(8)]).block()
    assert len(menu["options"]) == layout.OVERFLOW_OPTIONS_MAX
    assert len(menu["options"][0]["text"]["text"]) == layout.OPTION_TEXT_MAX


def test_buttons_capped_and_overflow_kept_last():
    buttons = [Button(f"b{i}", "x" * 100, "v" * 3000) for i in range(30)]
    block = layout.actions_block(buttons, Overflow("m", [("a", "A"), ("b", "B")]))
    assert len(block["elements"]) == layout.ACTION_ELEMENTS_MAX
    assert block["elements"][-1]["type"] == "overflow"
    first = block["elements"][0]
    assert len(first["text"]["text"]) == layout.BUTTON_TEXT_MAX
    assert len(first["value"]) == layout.BUTTON_VALUE_MAX
    assert layout.actions_block([]) is None


def test_hint_without_buttons_is_dropped():
    blocks = reply_blocks("hi", hint="React to rate")
    assert [b["type"] for b in blocks] == ["section"]


def test_block_count_never_exceeds_fifty_and_actions_survive():
    extra = [{"type": "divider"} for _ in range(80)]
    blocks = reply_blocks("hi", title="T", extra=extra, buttons=[Button("a", "A")], hint="h")
    assert len(blocks) == layout.BLOCKS_MAX
    assert blocks[-2]["type"] == "actions" and blocks[-1]["block_id"] == "reply_hint"


def test_escape_text_and_fallback():
    assert layout.escape_text("<@U1> & <http://x|y>") == "&lt;@U1&gt; &amp; &lt;http://x|y&gt;"
    text = reply_text("Body", title="  Two   words ", facts=[("Where", "a.py")], footer="took 3s")
    assert text == "*Two words*\nBody\n\nWhere: a.py\ntook 3s"
    assert len(reply_text("x" * 9000)) == layout.FALLBACK_TEXT_MAX
