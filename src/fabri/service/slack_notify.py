"""Best-effort outbound Slack notifications for human-in-the-loop questions."""
from __future__ import annotations

import json
import logging
import os
import urllib.request


_LOG = logging.getLogger("fabri")
_CHAT_POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
_CHAT_UPDATE_URL = "https://slack.com/api/chat.update"
_SET_STATUS_URL = "https://slack.com/api/assistant.threads.setStatus"
# Slack rotates at most this many loading messages in place of the status.
THREAD_STATUS_MESSAGES_MAX = 10


def _post_message(
    slack_cfg: dict, payload: dict, url: str = _CHAT_POST_MESSAGE_URL
) -> dict | None:
    """Post a Slack message (or edit one, with ``url``) and return Slack's
    response on success."""
    if not slack_cfg.get("enabled"):
        return None

    token_env = slack_cfg.get("bot_token_env", "SLACK_BOT_TOKEN")
    token = slack_cfg.get("bot_token") or os.environ.get(token_env)
    if not token:
        _LOG.warning("Slack notification skipped: token environment variable %s is unset", token_env)
        return None

    try:
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            result = json.loads(response.read().decode("utf-8"))
    except Exception:
        _LOG.warning("Slack message post failed", exc_info=True)
        return None

    if not isinstance(result, dict) or not result.get("ok"):
        _LOG.warning(
            "Slack message was rejected: %s",
            result.get("error", "unknown error") if isinstance(result, dict) else "invalid response",
        )
        return None
    return result


def post_slack_message(
    slack_cfg: dict,
    text: str,
    channel: str,
    thread_ts: str | None = None,
    blocks: list | None = None,
) -> bool:
    """Best-effort post of one message to a Slack channel or thread.

    ``text`` stays required with ``blocks``: Slack shows it in notifications
    and to clients that cannot render blocks.
    """
    payload: dict = {"channel": channel, "text": text}
    if thread_ts is not None:
        payload["thread_ts"] = thread_ts
    if blocks is not None:
        payload["blocks"] = blocks
    return _post_message(slack_cfg, payload) is not None


def update_slack_message(
    slack_cfg: dict,
    channel: str,
    ts: str,
    text: str,
    blocks: list | None = None,
) -> bool:
    """Best-effort edit of a message the bot posted, through chat.update."""
    payload: dict = {"channel": channel, "ts": ts, "text": text}
    if blocks is not None:
        payload["blocks"] = blocks
    return _post_message(slack_cfg, payload, _CHAT_UPDATE_URL) is not None


def set_slack_thread_status(
    slack_cfg: dict,
    channel: str,
    thread_ts: str,
    status: str,
    loading_messages: list[str] | tuple[str, ...] = (),
) -> bool:
    """Show "<app name> <status>" under a thread, or clear it with ``status=""``.

    Uses ``assistant.threads.setStatus``. It needs only the ``chat:write``
    scope and works in ordinary channel threads. Slack clears the line by
    itself when the app posts a reply in the thread (an edit does not count)
    or after two minutes with no new call. ``loading_messages`` (at most 10)
    rotate in place of the status text. Returns False when Slack refuses the
    call, for example in a workspace where the feature is off.
    """
    if not thread_ts:
        return False
    payload: dict = {"channel_id": channel, "thread_ts": thread_ts, "status": status}
    messages = [text for text in loading_messages if text][:THREAD_STATUS_MESSAGES_MAX]
    if status and messages:
        payload["loading_messages"] = messages
    return _post_message(slack_cfg, payload, _SET_STATUS_URL) is not None


def open_slack_thread(slack_cfg: dict, channel: str, text: str) -> str | None:
    """Post a root message and return its timestamp for use as a thread root."""
    result = _post_message(slack_cfg, {"channel": channel, "text": text})
    ts = result.get("ts") if result is not None else None
    return ts if isinstance(ts, str) else None


def post_ask_user_question(
    slack_cfg: dict,
    *,
    session_id: str,
    question: str,
    question_id: str,
    options: list | None = None,
    default: str | None = None,
) -> bool:
    """Best-effort post of an ask_user question to Slack.

    Returns ``True`` only when Slack accepts the message. Notification failures
    are logged and never allowed to interrupt the running agent.
    """
    target = slack_cfg.get("default_channel") or slack_cfg.get("default_user")
    if not target:
        return False

    text_lines = [
        "Fabri agent needs input.",
        f"Session ID: {session_id}",
        f"Question ID: {question_id}",
        f"Question: {question}",
    ]
    if options:
        text_lines.append("Options: " + ", ".join(str(option) for option in options))
    if default is not None:
        text_lines.append(f"Default: {default}")
    studio_base_url = slack_cfg.get("studio_base_url")
    if studio_base_url:
        text_lines.append(f"Answer in Studio: {studio_base_url}")

    return _post_message(
        slack_cfg, {"channel": target, "text": "\n".join(text_lines)}
    ) is not None
