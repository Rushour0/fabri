"""One acknowledgement message, edited in place to show a run's progress.

A bot that answers in a thread usually posts a quick "On it" first. While the
run goes on, ``ProgressMessage`` edits that one message instead of posting a
new one per step, so the thread stays short:

    *Working on it* :hourglass_flowing_sand:
    `▰▰▰▱▱▱▱▱`  step 3 of about 8
    Reading src/app.py
    _(1m 05s so far)_

Rules it keeps:

- Edits are paced: at most one every ``min_gap_s`` seconds. A step that
  arrives sooner is held and goes out on the next allowed step or ``beat()``.
- A step that repeats the last one is skipped, and after ``max_edits`` edits
  new steps are dropped, so a long run cannot flood Slack's edit limits.
- ``beat()`` is for the caller's own timer: after ``heartbeat_s`` with no
  edit it rewrites the last step with the time so far, so a slow step still
  looks alive. It also refreshes an attached ``StatusLight``.
- Nothing here raises. A failed edit is logged and the run goes on.

The final answer is not this module's job. Post it as a new reply (that also
clears Slack's thread status) or edit the message one last time yourself.
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from fabri.service.slack_status import StatusLight

_LOG = logging.getLogger("fabri")

# text -> False when the edit failed. Bind the channel and message ts in it.
Update = Callable[[str], "bool | None"]

DEFAULT_TITLE = "*Working on it* :hourglass_flowing_sand:"
TYPICAL_STEPS = 8
MIN_GAP_S = 2.0
HEARTBEAT_S = 15.0
MAX_EDITS = 30


def elapsed_text(seconds: float) -> str:
    """Return "45s" or "1m 05s"."""
    whole = max(0, int(seconds))
    return f"{whole // 60}m {whole % 60:02d}s" if whole >= 60 else f"{whole}s"


def progress_text(
    step: int,
    line: str,
    *,
    title: str = DEFAULT_TITLE,
    elapsed: float | None = None,
    typical_steps: int = TYPICAL_STEPS,
) -> str:
    """Return the message text: title, a bar, the current step and the time.

    The bar's length is ``typical_steps`` and grows when a run goes past it,
    so it never shows full while work continues.
    """
    total = max(typical_steps, step + 2)
    filled = min(max(step, 0), total)
    bar = "▰" * filled + "▱" * (total - filled)
    text = f"{title}\n`{bar}`  step {step} of about {total}\n{line}"
    if elapsed is not None:
        text += f"\n_({elapsed_text(elapsed)} so far)_"
    return text


class ProgressMessage:
    """Edit one message as a run moves through its steps. Thread safe."""

    def __init__(
        self,
        update: Update,
        *,
        title: str = DEFAULT_TITLE,
        status: StatusLight | None = None,
        typical_steps: int = TYPICAL_STEPS,
        min_gap_s: float = MIN_GAP_S,
        heartbeat_s: float = HEARTBEAT_S,
        max_edits: int = MAX_EDITS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._update = update
        self._title = title
        self._status = status
        self._typical_steps = typical_steps
        self._min_gap_s = min_gap_s
        self._heartbeat_s = heartbeat_s
        self._max_edits = max_edits
        self._clock = clock
        self._lock = threading.Lock()
        self._started = clock()
        self._steps = 0
        self._edits = 0
        self._line: str | None = None
        self._shown: str | None = None
        self._edited_at: float | None = None

    @property
    def steps(self) -> int:
        """How many distinct steps were reported, shown or not."""
        return self._steps

    @property
    def edits(self) -> int:
        """How many edits were sent."""
        return self._edits

    def elapsed(self) -> float:
        """Seconds since the message was made, for a footer such as "took 1m 05s"."""
        return self._clock() - self._started

    def step(self, line: str) -> None:
        """Report the run's current step, for example "Reading src/app.py"."""
        line = line.strip()
        if not line:
            return
        try:
            with self._lock:
                if line == self._line:
                    return
                self._steps += 1
                self._line = line
                now = self._clock()
                if self._edited_at is None or now - self._edited_at >= self._min_gap_s:
                    self._edit(now, elapsed=None)
            if self._status is not None:
                self._status.show(line)
        except Exception as error:  # noqa: BLE001 -- progress never fails the run
            _LOG.warning("Slack progress step failed: %s", type(error).__name__)

    def beat(self) -> None:
        """Call from a timer. Sends a held step, or the time so far after a quiet spell."""
        try:
            with self._lock:
                now = self._clock()
                since = now - (self._edited_at if self._edited_at is not None else self._started)
                if self._line is not None and self._line != self._shown and since >= self._min_gap_s:
                    self._edit(now, elapsed=None)
                elif since >= self._heartbeat_s:
                    self._edit(now, elapsed=now - self._started)
            if self._status is not None:
                self._status.show()
        except Exception as error:  # noqa: BLE001 -- progress never fails the run
            _LOG.warning("Slack progress heartbeat failed: %s", type(error).__name__)

    def _edit(self, now: float, *, elapsed: float | None) -> None:
        if self._edits >= self._max_edits:
            return
        line = self._line or "Getting started..."
        text = progress_text(max(self._steps, 1), line, title=self._title,
                             elapsed=elapsed, typical_steps=self._typical_steps)
        self._edits += 1
        self._edited_at = now
        self._shown = self._line
        try:
            accepted = self._update(text)
        except Exception as error:  # noqa: BLE001 -- progress never fails the run
            accepted = False
            _LOG.warning("Slack progress edit raised: %s", type(error).__name__)
        if accepted is False:
            _LOG.info("Slack progress edit was not accepted")


def slack_progress(
    slack_cfg: dict,
    channel: str,
    thread_ts: str,
    message_ts: str,
    *,
    title: str = DEFAULT_TITLE,
    app_status: str | None = "is working...",
) -> ProgressMessage:
    """A ProgressMessage that edits ``message_ts`` through ``slack_notify``.

    With ``app_status`` set it also keeps "<app> <app_status>" under the
    thread; pass None to leave the thread status alone.
    """
    from fabri.service.slack_notify import update_slack_message
    from fabri.service.slack_status import slack_status_light

    def update(text: str) -> bool:
        return update_slack_message(slack_cfg, channel, message_ts, text)

    status = slack_status_light(slack_cfg, channel, thread_ts, status=app_status) if app_status else None
    return ProgressMessage(update, title=title, status=status)
