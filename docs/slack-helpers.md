# Slack status, progress and reply layout

Three small modules for a host that answers in Slack threads. They only build
payloads and pace calls; they do not route events or run agents. Each one
takes a plain callable for the Slack call, so it works with `slack_notify`,
your own client, or a fake in tests.

| Module | What it gives you |
|---|---|
| `fabri.service.slack_status` | `StatusLight`: the "<App> is working..." line under a thread |
| `fabri.service.slack_progress` | `ProgressMessage`: one acknowledgement message edited in place with a progress bar |
| `fabri.service.slack_layout` | `reply_blocks` / `reply_text`: a Block Kit layout for the final answer |

## Thread status: `StatusLight`

Slack shows a grey "<App> is working..." line under a thread when the app
calls `assistant.threads.setStatus`. The call needs only `chat:write` and
works in ordinary channel threads. Slack removes the line when the app posts a
reply in the thread (an edit does not count) or after two minutes without a
call. Up to 10 `loading_messages` rotate in place of the status text.

```python
from fabri.service.slack_status import slack_status_light

light = slack_status_light(slack_cfg, channel, thread_ts, status="is working...")
light.show("Reading the logs")   # paced; safe to call on every step
...
light.clear()                    # or just post the reply
```

- At most one call per 10 seconds for a new step, and the same step is resent
  every 60 seconds so the line does not expire during a long run. Call
  `show()` with no argument from a timer to get that refresh.
- The first refused or failed call turns the light off for the rest of the
  run. It never raises.
- `clear()` sends `status=""` once, and only when something was shown.

The raw call is `slack_notify.set_slack_thread_status(slack_cfg, channel,
thread_ts, status, loading_messages)`, which returns False on refusal.

## Live progress: `ProgressMessage`

Post an acknowledgement ("On it"), then edit that one message as the run moves
on instead of posting a message per step:

```
*Working on it* :hourglass_flowing_sand:
`▰▰▰▱▱▱▱▱`  step 3 of about 8
Reading src/app.py
_(1m 05s so far)_
```

```python
from fabri.service.slack_progress import slack_progress

progress = slack_progress(slack_cfg, channel, thread_ts, ack_ts)
progress.step("Reading src/app.py")   # call per tool step
progress.beat()                       # call from a timer, every few seconds
```

- Edits go out at most every 2 seconds. A step that arrives sooner is held
  and sent by the next `step()` or `beat()`.
- A repeated step is skipped, and edits stop after 30, so a long run cannot
  hit Slack's edit limits.
- After 15 seconds without an edit, `beat()` rewrites the last step with the
  time so far.
- `slack_progress` also drives a `StatusLight` for the same thread; pass
  `app_status=None` to skip it.
- Failed edits are logged, never raised. Posting the final answer is left to
  you; `progress.elapsed()` gives the seconds for a "took 1m 05s" footer.

## Reply layout: `reply_blocks`

```python
from fabri.service.slack_layout import Button, Overflow, escape_text, reply_blocks, reply_text

blocks = reply_blocks(
    escape_text(answer),
    title="Login fails on Safari",
    chips=[":beetle: *Bug*", ":file_folder: Auth"],
    facts=[("Where", "`auth/session.py`"), ("Since", "1.4.2")],
    footer=":white_check_mark: Checked the code  ·  took 41s",
    buttons=[Button("open_ticket", "Open ticket", value="run:12", style="primary")],
    overflow=Overflow("more", [("not_bug", "Not a bug"), ("dup", "Already reported")]),
    hint="React :+1: or :-1: to rate this answer",
)
text = reply_text(escape_text(answer), title="Login fails on Safari")
post_slack_message(slack_cfg, text, channel, thread_ts, blocks=blocks)
```

The order is header, chips, body, facts grid, any `extra` blocks, footer, then
a divider, the buttons with the overflow menu last, and the hint. Only the body
is required. Block ids are `<block_prefix>_title`, `_chips`, `_body`,
`_facts`, `_footer`, `_actions` and `_hint` (prefix `reply` by default).

Slack rejects the whole message when one block breaks a limit, so the builder
cuts or drops instead:

| Limit | Value | What happens past it |
|---|---|---|
| Header text | 150 chars | cut with "..." |
| Section text | 3000 chars | cut with "..." |
| Field text | 2000 chars | cut with "..." |
| Fields per section | 10 | extra facts go on a context line under the grid |
| Context text / elements | 2000 chars / 10 | cut / dropped |
| Buttons per actions block | 25 | dropped, overflow menu kept |
| Button text / value | 75 / 2000 chars | cut |
| Overflow options | 2 to 5 | menu left out under 2, extras dropped over 5 |
| Blocks per message | 50 | `extra` blocks are dropped first |
| Fallback `text` | 4000 chars | cut |

Text goes into mrkdwn as given, so your own links and mentions work. Pass
anything from a model or a user through `escape_text`, which escapes `&`, `<`
and `>` so Slack cannot read a mention or link in it.
