from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterator

from fabri.tools.manifest_schema import ToolManifest
from fabri.tools.result import tool_error, tool_ok

if TYPE_CHECKING:
    from fabri.sandbox import Sandbox

ToolHandler = Callable[[dict], dict]
# approver(name, args, manifest) -> True to run the call. Asked for every
# call to a tool whose approval class is `always_approve`.
Approver = Callable[[str, dict, ToolManifest], bool]


class ApprovalRefused(Exception):
    """An approver raises this to deny a call without asking anyone, with a
    reason the registry returns to the model as the tool error."""


BATCH_TOOL_NAME = "batch"
SPAWN_TOOL_NAME = "spawn_subagent"
SPAWN_SUMMARY_ENV = "FABRI_SPAWN_SUMMARY_MAX_TOKENS"


def is_spawn_tool(name: str, manifest: ToolManifest) -> bool:
    """True for spawn_subagent under any name: the bundled name, or a manifest
    that runs the spawn_subagent.py script."""
    if name == SPAWN_TOOL_NAME:
        return True
    return any(Path(str(part)).name == "spawn_subagent.py" for part in manifest.command or ())
# Nested batches multiply fan-out unpredictably; spawn_subagent + ask_user
# have side effects that don't belong inside an opaque batch result.
BATCH_FORBIDDEN_NESTED = frozenset({BATCH_TOOL_NAME, "spawn_subagent", "ask_user"})


class ToolRegistry:
    def __init__(
        self,
        manifest_dir: Path | list[Path],
        sandbox_root: str | None = None,
        sandbox: "Sandbox | None" = None,
        approver: Approver | None = None,
    ):
        dirs = [manifest_dir] if isinstance(manifest_dir, Path) else list(manifest_dir)
        self.manifest_dirs = dirs
        # Threaded into the subprocess env= per invocation rather than
        # mutating os.environ, so two concurrent registries don't clobber
        # each other's root.
        self.sandbox_root = sandbox_root
        # Lazy import: fabri.sandbox imports from fabri.tools, so a
        # top-level import here would cycle.
        if sandbox is None:
            from fabri.sandbox import LocalSandbox

            sandbox = LocalSandbox()
        self.sandbox = sandbox
        self.tools: dict[str, ToolManifest] = {}
        self._callables: dict[str, ToolHandler] = {}
        # Hold references to long-lived backing objects (e.g. MCPStdioClient
        # subprocesses) so they aren't GC'd while their handlers are live.
        self._owned_resources: list[object] = []
        # Names a tool asked the agent loop to expose mid-run (see
        # request_exposure). Drained by the loop after each tool step.
        self._exposed: list[str] = []
        # Tools marked `always_approve` run only when the approver says yes.
        # With no approver they are refused: a human has to be in the loop.
        self.approver = approver
        self._broker_gated_names: set[str] = set()
        self._call_gates: list[Callable[[str], str | None]] = []
        self._run_hooks: list[Callable[[], None]] = []
        self._runs_lock = threading.Lock()
        self._active_runs = 0
        # Token budget for a spawned child's summary; build_tools sets it from
        # tools.spawn_summary_max_tokens. None lets the spawn use its default.
        self.spawn_summary_max_tokens: int | None = None
        # Per tool: calls, failures, refused (approval or bad args), seconds.
        self.usage: dict[str, dict[str, float]] = {}
        for manifest_dir in dirs:
            for path in sorted(manifest_dir.glob("*.json")):
                manifest = ToolManifest.from_file(path)
                self.tools[manifest.name] = manifest

    def register(self, manifest: ToolManifest) -> None:
        """Add a manifest built programmatically rather than discovered from
        a manifest_dir (e.g. agent-as-tool manifests)."""
        self.tools[manifest.name] = manifest

    def register_callable(
        self,
        manifest: ToolManifest,
        handler: ToolHandler,
        owns: object | None = None,
    ) -> None:
        """Register a tool whose invocation is an in-process callable instead
        of a subprocess. `handler(args)` must return a tool-result dict
        (`{ok, result?, error?}` — use tool_ok/tool_error helpers).

        `owns`, if given, is held on the registry so the handler's backing
        resource isn't GC'd while it's registered.
        """
        self.tools[manifest.name] = manifest
        self._callables[manifest.name] = handler
        if owns is not None:
            self._owned_resources.append(owns)

    def add_call_gate(self, gate: Callable[[str], str | None]) -> None:
        """Add a check run before every call. It returns why the call must not
        run now, or None. The first refusal wins; a gate that raises refuses."""
        self._call_gates.append(gate)

    def add_run_hook(self, hook: Callable[[], None]) -> None:
        """Add a callable run when an agent run starts and no other is active."""
        self._run_hooks.append(hook)

    @contextmanager
    def run_scope(self) -> Iterator[None]:
        """Hold around one agent run. Run hooks fire only when no other run is
        active, so runs that overlap share one state."""
        with self._runs_lock:
            if self._active_runs == 0:
                for hook in self._run_hooks:
                    hook()
            self._active_runs += 1
        try:
            yield
        finally:
            with self._runs_lock:
                self._active_runs -= 1

    def list(self) -> list[ToolManifest]:
        return list(self.tools.values())

    def canonical_name(self, name: str) -> str | None:
        """Return the registered name for `name`, following manifest aliases
        (for example an OpenAPI operation_id). None when nothing matches."""
        if name in self.tools:
            return name
        for manifest in self.tools.values():
            if name in (manifest.aliases or ()):
                return manifest.name
        return None

    def request_exposure(self, names: list[str]) -> None:
        """Ask the agent loop to add these tools to the provider tool list
        for the rest of the run. Used by discovery tools such as find_tools
        when tool retrieval narrowed the visible set."""
        for name in names:
            canonical = self.canonical_name(name)
            if canonical and canonical not in self._exposed:
                self._exposed.append(canonical)

    def pop_exposed(self) -> list[str]:
        names, self._exposed = self._exposed, []
        return names

    def invoke(self, name: str, args: dict) -> dict:
        if name == BATCH_TOOL_NAME and BATCH_TOOL_NAME in self.tools:
            # The batch call is checked like any other call (its own approval
            # class, its required arguments) before any inner call runs. Each
            # inner call is then checked on its own when invoke_batch hands it
            # back to invoke(). The batch row's seconds include its inner calls.
            name = BATCH_TOOL_NAME
            run = lambda: self.invoke_batch(args.get("calls") or [])  # noqa: E731
        else:
            canonical = self.canonical_name(name)
            if canonical is None:
                return tool_error(f"unknown tool: {name}")
            name = canonical
            run = None
        manifest = self.tools[name]
        stats = self.usage.setdefault(name, {"calls": 0, "failures": 0, "refused": 0, "seconds": 0.0})
        stats["calls"] += 1
        refusal = self._check_call(name, args, manifest)
        if refusal is not None:
            stats["refused"] += 1
            return refusal
        t0 = time.monotonic()
        try:
            result = run() if run is not None else self._run(name, args, manifest)
        finally:
            stats["seconds"] += time.monotonic() - t0
        if not result.get("ok"):
            stats["failures"] += 1
        return result

    def usage_snapshot(self) -> dict[str, dict[str, float]]:
        return {name: dict(stats) for name, stats in self.usage.items()}

    def usage_since(self, snapshot: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
        """Usage added after `snapshot` (from usage_snapshot), for tools that
        were called. A registry shared by several runs reports each run's own
        share this way."""
        out = {}
        for name, stats in self.usage.items():
            before = snapshot.get(name, {})
            delta = {k: v - before.get(k, 0) for k, v in stats.items()}
            if delta["calls"]:
                delta["seconds"] = round(delta["seconds"], 3)
                out[name] = delta
        return out

    def mark_broker_gated(self, name: str) -> None:
        """Record that `name` sends through the credential broker, which asks a
        human itself before any always_approve request. Only the source
        builder calls this, and only when it wired the tool to a live broker
        client, so a callable cannot opt itself out of the approver."""
        self._broker_gated_names.add(name)

    def _broker_gated(self, name: str) -> bool:
        """True only for names the source builder marked with
        `mark_broker_gated`. Manifest (subprocess) tools and every other
        callable are gated here as before."""
        return name in self._broker_gated_names

    def _check_call(self, name: str, args: object, manifest: ToolManifest) -> dict | None:
        """An error result when the call must not run, else None. The approver
        step is skipped for a broker-gated handler (see `_broker_gated`); the
        manifest still shows the class for lint and Studio. Arguments too long
        to show in full on an approval card are refused before any approver
        is called."""
        if not isinstance(args, dict):
            return tool_error(f"{name}: arguments must be a JSON object")
        missing = [k for k in (manifest.input_schema or {}).get("required") or [] if k not in args]
        if missing:
            return tool_error(f"{name}: missing required argument(s): {', '.join(missing)}")
        # Before the approver: do not ask a human about a call that will not run.
        for gate in self._call_gates:
            try:
                reason = gate(name)
            except Exception as e:  # noqa: BLE001 -- a broken gate means no
                return tool_error(f"{name}: call check failed ({type(e).__name__}); the call was not made")
            if reason is not None:
                return tool_error(f"{name}: {reason}")
        if manifest.approval == "always_approve" and not self._broker_gated(name):
            if self.approver is None:
                return tool_error(f"{name} needs human approval and no approver is configured; "
                                  "the call was not made")
            # Checked here, not only in describe_call: a custom approver that
            # never builds a card must not approve arguments no card could show.
            from fabri.tools.approver import check_fits_card
            try:
                check_fits_card(args)
            except ApprovalRefused as e:
                return tool_error(f"{name}: {e}")
            try:
                approved = bool(self.approver(name, args, manifest))
            except ApprovalRefused as e:
                return tool_error(f"{name}: {e}")
            except Exception as e:  # noqa: BLE001 -- a broken approver means no
                return tool_error(f"{name}: approval check failed ({type(e).__name__}); the call was not made")
            if not approved:
                return tool_error(f"{name}: a human declined this call; it was not made")
        return None

    def _run(self, name: str, args: dict, manifest: ToolManifest) -> dict:
        if name in self._callables:
            try:
                return self._callables[name](args)
            except Exception as e:
                return tool_error(f"{name}: handler raised {type(e).__name__}: {e}")
        extra_env = {"FABRI_SANDBOX_ROOT": self.sandbox_root} if self.sandbox_root else {}
        # Forward an inherited tool ceiling explicitly so sandboxes that do
        # not copy os.environ (DockerSandbox) still pass it to sub-agents.
        import os

        from fabri.tools.tool_scope import CEILING_ENV
        if CEILING_ENV in os.environ:
            extra_env[CEILING_ENV] = os.environ[CEILING_ENV]
        if is_spawn_tool(name, manifest):
            # The spawn drops any requested tool_scope entry this registry
            # lacks (see fabri.tools.tool_scope), and caps the child's summary
            # with this run's budget (see fabri.tools.subagent_envelope).
            import json

            from fabri.tools.tool_scope import PARENT_TOOLS_ENV
            extra_env[PARENT_TOOLS_ENV] = json.dumps(sorted(self.tools))
            if self.spawn_summary_max_tokens is not None:
                extra_env[SPAWN_SUMMARY_ENV] = str(self.spawn_summary_max_tokens)
        return self.sandbox.run_tool(manifest, args, extra_env=extra_env or None)

    def invoke_batch(self, calls: list[dict]) -> dict:
        """Dispatch a list of `{name, args}` calls inside one tool invocation.
        Returns `{"ok": True, "result": {"results": [...]}}` where each entry
        is the standard `{ok, result?, error?}` shape — a per-call failure
        does NOT short-circuit the batch (the model gets every result and
        decides what to do). Nested batches and side-effecting meta-tools
        are refused with a clear error so the model retries with the
        flattened calls instead."""
        if not isinstance(calls, list):
            return tool_error("batch: `calls` must be a list of {name, args} objects")
        results: list[dict] = []
        for entry in calls:
            if not isinstance(entry, dict) or "name" not in entry:
                results.append(tool_error("batch entry malformed: expected {name, args}"))
                continue
            inner_name = entry["name"]
            if inner_name in BATCH_FORBIDDEN_NESTED:
                results.append(tool_error(
                    f"batch refuses to dispatch {inner_name!r}: nested batch or "
                    f"side-effecting meta-tools are not allowed."
                ))
                continue
            results.append(self.invoke(inner_name, entry.get("args") or {}))
        return tool_ok({"results": results})
