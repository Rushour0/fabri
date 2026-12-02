"""ProgressMessage: one edited message, paced, capped, never raising."""
from __future__ import annotations

import pytest

from fabri.service.slack_progress import ProgressMessage, elapsed_text, progress_text
from fabri.service.slack_status import StatusLight

pytestmark = pytest.mark.unit


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _progress(clock: Clock, edits: list[str], **kw) -> ProgressMessage:
    def update(text: str) -> bool:
        edits.append(text)
        return True

    return ProgressMessage(update, clock=clock, min_gap_s=2.0, heartbeat_s=15.0, **kw)


def test_progress_text_shape():
    text = progress_text(3, "Reading a.py", title="*T*", elapsed=65)
    lines = text.splitlines()
    assert lines[0] == "*T*"
    assert lines[1] == "`▰▰▰▱▱▱▱▱`  step 3 of about 8"
    assert lines[2] == "Reading a.py"
    assert lines[3] == "_(1m 05s so far)_"
    # Past the typical length the bar grows and is never full.
    assert "step 9 of about 11" in progress_text(9, "x")
    assert elapsed_text(45) == "45s"


def test_steps_are_paced_and_held_step_goes_out_on_beat():
    clock, edits = Clock(), []
    progress = _progress(clock, edits)
    progress.step("one")
    clock.now = 1.0
    progress.step("two")  # within min gap: held
    assert len(edits) == 1
    clock.now = 2.5
    progress.beat()
    assert len(edits) == 2 and "two" in edits[-1] and "step 2" in edits[-1]


def test_repeated_step_is_skipped():
    clock, edits = Clock(), []
    progress = _progress(clock, edits)
    progress.step("one")
    clock.now = 10.0
    progress.step("one")
    assert len(edits) == 1 and progress.steps == 1


def test_heartbeat_adds_elapsed_after_quiet_spell():
    clock, edits = Clock(), []
    progress = _progress(clock, edits)
    progress.step("slow step")
    clock.now = 14.0
    progress.beat()
    assert len(edits) == 1
    clock.now = 20.0
    progress.beat()
    assert len(edits) == 2 and edits[-1].endswith("_(20s so far)_")


def test_max_edits_caps_the_edits():
    clock, edits = Clock(), []
    progress = _progress(clock, edits, max_edits=3)
    for i in range(10):
        clock.now = i * 5.0
        progress.step(f"step {i}")
    assert len(edits) == 3 and progress.steps == 10


def test_failing_update_never_raises():
    def update(text: str):
        raise RuntimeError("slack down")

    progress = ProgressMessage(update, clock=Clock())
    progress.step("one")
    progress.beat()
    assert progress.edits == 1


def test_status_light_follows_steps_and_beats():
    clock, edits, calls = Clock(), [], []

    def set_status(channel, thread_ts, status, messages):
        calls.append(list(messages))
        return True

    light = StatusLight(set_status, "C1", "1.0", clock=clock)
    progress = _progress(clock, edits, status=light)
    progress.step("one")
    clock.now = 61.0
    progress.beat()
    assert calls == [["one"], ["one"]]
