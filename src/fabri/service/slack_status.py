"""The "<app> is working..." line Slack shows under a thread while a run lasts.

Slack draws the line from ``assistant.threads.setStatus`` (see
``slack_notify.set_slack_thread_status``). It is a hint, not a message, so
``StatusLight`` treats it as optional:

- A failed or refused call never fails the run. The first one turns the light
  off for the rest of the run, so a workspace without the feature costs one
  call, not one per step.
- Calls are paced. A new step goes out at most every ``min_gap_s`` seconds,
  and the same step is resent every ``refresh_s`` seconds, well inside the
  two minutes after which Slack drops the line by itself.
- ``clear()`` sends an empty status once. Posting the final reply clears the
  line too, so calling it after the reply is harmless.

The light keeps no timer of its own. A caller that wants the refresh calls
``show()`` again from whatever heartbeat it already has (``ProgressMessage``
in ``slack_progress`` does this from its ``beat()``).
"""
from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Sequence

_LOG = logging.getLogger("fabri")

# (channel, thread_ts, status, loading_messages) -> False or raise on refusal.
SetStatus = Callable[[str, str, str, Sequence[str]], "bool | None"]

DEFAULT_STATUS = "is working..."
MIN_GAP_S = 10.0
REFRESH_S = 60.0
# Slack shows one short line; a longer step is cut at a word.
LINE_CHARS = 120

_EMOJI = re.compile(r":[a-z0-9_+'-]+:")
_MARKS = re.compile(r"[*_`~]")


def status_line(text: str) -> str:
    """Return ``text`` as one plain line for a loading message.

    Keeps the first non-empty line, drops emoji codes and mrkdwn marks, folds
    whitespace and cuts it to LINE_CHARS at a word with "...".
    """
    first = next((line.strip() for line in text.splitlines() if line.strip()), "")
    line = " ".join(_MARKS.sub("", _EMOJI.sub("", first)).split())
    if len(line) > LINE_CHARS:
        cut = line[: LINE_CHARS - 3].rsplit(" ", 1)[0] or line[: LINE_CHARS - 3]
        line = cut.rstrip(",;:") + "..."
    return line


class StatusLight:
    """Keep "<app> <status>" under one thread while a run lasts. Thread safe."""

    def __init__(
        self,
        set_status: SetStatus,
        channel: str,
        thread_ts: str,
        *,
        status: str = DEFAULT_STATUS,
        min_gap_s: float = MIN_GAP_S,
        refresh_s: float = REFRESH_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._set_status = set_status
        self._channel = channel
        self._thread_ts = thread_ts
        self._status = status
        self._min_gap_s = min_gap_s
        self._refresh_s = refresh_s
        self._clock = clock
        self._lock = threading.Lock()
        self._line = ""
        self._sent_line: str | None = None
        self._sent_at: float | None = None
        self._off = False

    @property
    def off(self) -> bool:
        """True once Slack refused a call or the light was cleared."""
        return self._off

    def show(self, step: str = "") -> None:
        """Show ``step`` as the loading line, when pacing allows a call now.

        An empty ``step`` keeps the last one, which makes ``show()`` the
        refresh call. A step skipped for pacing is kept and goes out on the
        next call that is allowed.
        """
        line = status_line(step)
        with self._lock:
            if line:
                self._line = line
            if self._off:
                return
            now = self._clock()
            if self._sent_at is not None:
                gap = now - self._sent_at
                if gap < self._min_gap_s:
                    return
                if self._line == self._sent_line and gap < self._refresh_s:
                    return
            self._send(self._status, [self._line] if self._line else [], now)

    def clear(self) -> None:
        """Remove the line. Safe to call twice, and after a refused call."""
        with self._lock:
            if self._off:
                return
            self._off = True
            if self._sent_at is None:
                return
            self._send("", [], self._clock())

    def _send(self, status: str, messages: list[str], now: float) -> None:
        try:
            accepted = self._set_status(self._channel, self._thread_ts, status, messages)
        except Exception as error:  # noqa: BLE001 -- the light never fails the run
            accepted = False
            _LOG.info("Slack thread status turned off: %s", type(error).__name__)
        if accepted is False:
            self._off = True
            return
        self._sent_line = messages[0] if messages else ""
        self._sent_at = now


def slack_status_light(
    slack_cfg: dict, channel: str, thread_ts: str, *, status: str = DEFAULT_STATUS
) -> StatusLight:
    """A StatusLight that calls Slack through ``slack_notify`` with ``slack_cfg``."""
    from fabri.service.slack_notify import set_slack_thread_status

    def set_status(channel: str, thread_ts: str, status: str, messages: Sequence[str]) -> bool:
        return set_slack_thread_status(slack_cfg, channel, thread_ts, status, list(messages))

    return StatusLight(set_status, channel, thread_ts, status=status)
