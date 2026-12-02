"""StatusLight pacing, refusal and clear rules, and the setStatus payload."""
from __future__ import annotations

import json
import urllib.request

import pytest

from fabri.service import slack_notify
from fabri.service.slack_status import LINE_CHARS, StatusLight, slack_status_light, status_line

pytestmark = pytest.mark.unit


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class FakeSlack:
    def __init__(self, answers: list[object] | None = None) -> None:
        self.calls: list[tuple[str, str, str, list[str]]] = []
        self.answers = list(answers or [])

    def __call__(self, channel, thread_ts, status, messages):
        self.calls.append((channel, thread_ts, status, list(messages)))
        answer = self.answers.pop(0) if self.answers else True
        if isinstance(answer, Exception):
            raise answer
        return answer


def _light(fake: FakeSlack, clock: Clock) -> StatusLight:
    return StatusLight(fake, "C1", "1.0", status="is working...", clock=clock)


def test_first_show_sends_status_and_step():
    fake, clock = FakeSlack(), Clock()
    _light(fake, clock).show("Reading *src/app.py* :mag:")
    assert fake.calls == [("C1", "1.0", "is working...", ["Reading src/app.py"])]


def test_new_steps_are_held_until_the_min_gap():
    fake, clock = FakeSlack(), Clock()
    light = _light(fake, clock)
    light.show("one")
    clock.now = 4.0
    light.show("two")
    clock.now = 9.9
    light.show("three")
    assert len(fake.calls) == 1
    clock.now = 10.0
    light.show()  # no new step: sends the held one
    assert fake.calls[-1][3] == ["three"]


def test_same_step_is_resent_only_after_refresh():
    fake, clock = FakeSlack(), Clock()
    light = _light(fake, clock)
    light.show("one")
    clock.now = 59.0
    light.show("one")
    assert len(fake.calls) == 1
    clock.now = 60.0
    light.show()
    assert len(fake.calls) == 2 and fake.calls[-1][3] == ["one"]


@pytest.mark.parametrize("refusal", [False, RuntimeError("not_allowed")])
def test_first_refusal_turns_the_light_off(refusal):
    fake, clock = FakeSlack([refusal]), Clock()
    light = _light(fake, clock)
    light.show("one")
    assert light.off
    clock.now = 500.0
    light.show("two")
    light.clear()
    assert len(fake.calls) == 1


def test_clear_sends_empty_status_once():
    fake, clock = FakeSlack(), Clock()
    light = _light(fake, clock)
    light.show("one")
    clock.now = 1.0  # clear is not paced
    light.clear()
    light.clear()
    light.show("after")
    assert fake.calls[-1] == ("C1", "1.0", "", [])
    assert len(fake.calls) == 2


def test_clear_before_any_show_sends_nothing():
    fake = FakeSlack()
    light = _light(fake, Clock())
    light.clear()
    light.show("late")
    assert fake.calls == []


def test_status_line_keeps_first_line_and_cuts_long_text():
    assert status_line("\n  *Bold* `code` :x:\nsecond") == "Bold code"
    long = status_line("word " * 100)
    assert len(long) <= LINE_CHARS and long.endswith("...")


def _capture(monkeypatch, reply: dict) -> list:
    requests: list = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def read(self) -> bytes:
            return json.dumps(reply).encode()

    def fake_urlopen(request, timeout):
        requests.append((request.full_url, json.loads(request.data)))
        return Response()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return requests


def test_set_thread_status_payload(monkeypatch):
    requests = _capture(monkeypatch, {"ok": True})
    cfg = {"enabled": True, "bot_token": "xoxb"}
    messages = [f"m{i}" for i in range(12)] + [""]
    assert slack_notify.set_slack_thread_status(cfg, "C1", "1.0", "is working...", messages)
    assert slack_notify.set_slack_thread_status(cfg, "C1", "1.0", "", ["ignored"])
    url, body = requests[0]
    assert url == "https://slack.com/api/assistant.threads.setStatus"
    assert body["channel_id"] == "C1" and body["thread_ts"] == "1.0"
    assert body["loading_messages"] == [f"m{i}" for i in range(10)]
    assert requests[1][1] == {"channel_id": "C1", "thread_ts": "1.0", "status": ""}
    assert not slack_notify.set_slack_thread_status(cfg, "C1", "", "x")


def test_slack_status_light_turns_off_when_slack_refuses(monkeypatch):
    requests = _capture(monkeypatch, {"ok": False, "error": "missing_scope"})
    light = slack_status_light({"enabled": True, "bot_token": "xoxb"}, "C1", "1.0")
    light.show("step")
    assert light.off and len(requests) == 1
