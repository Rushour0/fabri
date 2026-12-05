"""End-to-end tests for O1 structured output through run_agent, driven by a
ScriptedLLMBackend (no live LLM). Exercises the validate-then-retry path, the
three error strategies, and the new Outcome.INVALID_OUTPUT. A live Qdrant is
required, matching the rest of the e2e suite."""
import os
import uuid
from pathlib import Path

from fabri import QdrantMemoryStore, ScriptedLLMBackend, ToolRegistry, run_agent
from fabri.core.llm import LLMResponse, LLMUsage
from fabri.core.outcome import Outcome
from fabri.events import EventType
from fabri.orchestrator.traces import read_trace

EXAMPLES_DIR = Path(__file__).resolve().parent.parent / "src" / "fabri" / "tools" / "examples"

SCHEMA = {
    "type": "object",
    "required": ["answer", "confidence"],
    "properties": {"answer": {"type": "string"}, "confidence": {"type": "number"}},
}


def _tools(tmp_path: Path) -> ToolRegistry:
    os.environ["FABRI_SANDBOX_ROOT"] = str(tmp_path)
    return ToolRegistry(EXAMPLES_DIR)


def _store() -> QdrantMemoryStore:
    return QdrantMemoryStore(collection=f"so_{uuid.uuid4().hex[:10]}")


def _structured_events(session_id: str) -> list[dict]:
    return [e for e in read_trace(session_id)
            if e.get("type") == EventType.STRUCTURED_OUTPUT.value]


def _final_event(session_id: str) -> dict:
    return next(
        event
        for event in read_trace(session_id)
        if event.get("type") == EventType.FINAL.value
    )


def test_valid_first_try(tmp_path):
    script = [LLMResponse(final_text='{"answer": "42", "confidence": 0.9}')]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA,
    )
    assert out["success"] is True
    assert out["outcome"] == Outcome.SUCCESS.value
    assert out["structured_output"] == {"answer": "42", "confidence": 0.9}
    evs = _structured_events(out["session_id"])
    assert len(evs) == 1 and evs[0]["valid"] is True


def test_trailing_agent_memory_validates_but_stays_in_final_trace(tmp_path):
    full_text = (
        '{"answer": "42", "confidence": 0.9}\n\n'
        "<!-- AGENT_MEMORY -->\n"
        "TASK: answer q\n"
        "OUTCOME: success\n"
        "INSIGHTS:\n- exact answer retained\n"
        "OPEN LOOPS:\n- none"
    )
    out = run_agent(
        "q",
        ScriptedLLMBackend([LLMResponse(final_text=full_text)]),
        _tools(tmp_path),
        _store(),
        response_schema=SCHEMA,
    )

    assert out["success"] is True
    assert out["structured_output"] == {"answer": "42", "confidence": 0.9}
    assert out["final_text"] == '{"answer": "42", "confidence": 0.9}'
    assert _final_event(out["session_id"])["text"] == full_text


def test_marker_free_structured_answer_is_byte_identical(tmp_path):
    answer = '  {"answer": "42", "confidence": 0.9}\n'
    out = run_agent(
        "q",
        ScriptedLLMBackend([LLMResponse(final_text=answer)]),
        _tools(tmp_path),
        _store(),
        response_schema=SCHEMA,
    )

    assert out["success"] is True
    assert out["final_text"] == answer
    assert _final_event(out["session_id"])["text"] == answer


def test_strict_rejects_invalid_payload_before_trailing_agent_memory(tmp_path):
    invalid = (
        '{"answer": "42"}\n'
        "<!-- AGENT_MEMORY -->\n"
        "TASK: answer q\nOUTCOME: success"
    )
    out = run_agent(
        "q",
        ScriptedLLMBackend([LLMResponse(final_text=invalid)]),
        _tools(tmp_path),
        _store(),
        response_schema=SCHEMA,
        response_retries=0,
        error_strategy="strict",
    )

    assert out["success"] is False
    assert out["outcome"] == Outcome.INVALID_OUTPUT.value
    assert out["structured_output"] is None
    assert _structured_events(out["session_id"])[0]["valid"] is False


def test_invalid_then_valid_after_one_retry(tmp_path):
    # First answer is missing `confidence`; the loop re-prompts and the model
    # corrects on the retry.
    script = [
        LLMResponse(final_text='{"answer": "42"}'),
        LLMResponse(final_text='{"answer": "42", "confidence": 0.8}'),
    ]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=1,
    )
    assert out["success"] is True
    assert out["structured_output"] == {"answer": "42", "confidence": 0.8}
    evs = _structured_events(out["session_id"])
    assert [e["valid"] for e in evs] == [False, True]
    assert evs[0]["attempt"] == 0 and evs[1]["attempt"] == 1


def test_strict_fails_after_retries(tmp_path):
    script = [
        LLMResponse(final_text='{"answer": "42"}'),
        LLMResponse(final_text='still missing confidence'),
    ]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=1, error_strategy="strict",
    )
    assert out["success"] is False
    assert out["outcome"] == Outcome.INVALID_OUTPUT.value
    assert out["structured_output"] is None


def test_strict_zero_retries_fails_immediately(tmp_path):
    script = [LLMResponse(final_text='{"answer": "42"}')]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=0,
    )
    assert out["outcome"] == Outcome.INVALID_OUTPUT.value
    assert len(_structured_events(out["session_id"])) == 1


def test_warn_returns_unvalidated_text_as_success(tmp_path):
    script = [LLMResponse(final_text='{"answer": "42"}')]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=0, error_strategy="warn",
    )
    assert out["success"] is True
    assert out["outcome"] == Outcome.SUCCESS.value
    assert out["final_text"] == '{"answer": "42"}'


def test_fallback_substitutes_configured_value(tmp_path):
    fallback = {"answer": "unknown", "confidence": 0.0}
    script = [LLMResponse(final_text="not even json")]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=0,
        error_strategy="fallback", response_fallback=fallback,
    )
    assert out["success"] is True
    assert out["structured_output"] == fallback


def test_no_schema_is_unchanged_passthrough(tmp_path):
    # No response_schema -> free-text answer, no structured_output, no events.
    script = [LLMResponse(final_text="just a plain answer")]
    out = run_agent("q", ScriptedLLMBackend(script), _tools(tmp_path), _store())
    assert out["success"] is True
    assert out["final_text"] == "just a plain answer"
    assert out["structured_output"] is None
    assert _structured_events(out["session_id"]) == []


# A retry that costs ~$2 on gpt-5-mini pricing, far over the $0.01 cap below.
# The first reply is free so the budget is only breached by the corrective
# retry itself (the case seen in prod: the repair lands after the cap).
_EXPENSIVE = LLMUsage(input_tokens=1_000_000, output_tokens=1_000_000, model="gpt-5-mini")


def test_valid_retry_kept_when_retry_breaches_budget(tmp_path):
    script = [
        LLMResponse(final_text="Here is my answer: 42"),
        LLMResponse(final_text='{"answer": "42", "confidence": 0.8}', usage=_EXPENSIVE),
    ]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=1, error_strategy="strict",
        max_cost_usd=0.01,
    )
    assert out["success"] is True
    assert out["outcome"] == Outcome.SUCCESS.value
    assert out["structured_output"] == {"answer": "42", "confidence": 0.8}
    evs = _structured_events(out["session_id"])
    assert [e["valid"] for e in evs] == [False, True]
    assert [e["attempt"] for e in evs] == [0, 1]
    assert evs[1].get("budget_stopped") is True
    # The rejected first reply is kept so a reader can see why it failed.
    assert evs[0]["text"] == "Here is my answer: 42"
    assert "text" not in evs[1]


def test_invalid_retry_reports_its_own_error_when_budget_breached(tmp_path):
    script = [
        LLMResponse(final_text="not json at all"),
        LLMResponse(final_text='{"answer": "42"}', usage=_EXPENSIVE),
        # Must never be reached: no further retries once over budget.
        LLMResponse(final_text='{"answer": "42", "confidence": 0.8}'),
    ]
    out = run_agent(
        "q", ScriptedLLMBackend(script), _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=2, error_strategy="strict",
        max_cost_usd=0.01,
    )
    assert out["success"] is False
    assert out["outcome"] == Outcome.INVALID_OUTPUT.value
    assert out["structured_output"] is None
    evs = _structured_events(out["session_id"])
    assert [e["valid"] for e in evs] == [False, False]
    assert evs[1]["budget_stopped"] is True
    assert evs[1]["text"] == '{"answer": "42"}'
    # The run fails on the retry's error (missing `confidence`), not the
    # stale attempt-0 "not valid JSON" error.
    failed = next(e for e in read_trace(out["session_id"])
                  if e.get("type") == EventType.FAILED.value)
    assert "confidence" in failed["reason"]
    assert "not valid JSON" not in failed["reason"]


def test_rejected_text_in_trace_is_bounded(tmp_path):
    long_reply = "x" * 5000
    out = run_agent(
        "q", ScriptedLLMBackend([LLMResponse(final_text=long_reply)]),
        _tools(tmp_path), _store(),
        response_schema=SCHEMA, response_retries=0,
    )
    evs = _structured_events(out["session_id"])
    assert evs[0]["text"] == "x" * 2000
