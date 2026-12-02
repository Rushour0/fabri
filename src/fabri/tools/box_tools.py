"""`box_run`, `box_put` and `box_get`: agent tools for registered dev boxes.

An agent gets these tools only when its config names the boxes it may use:

    tools:
      boxes: [gpu1, build]          # short form
      # or
      boxes:
        allow: [gpu1, build]
        approval: always_approve    # ask a human before every call

A call may target only a box that is both in that list and in the registry
(`fabri box add`); anything else is refused before ssh runs. The default
approval class is `write`, the same as other tools that change state; set
`always_approve` to send every call through the run's approver (the terminal
prompt under `fabri run`, a Studio card under `fabri serve`).

`box_put` and `box_get` read and write local files only inside the run's
sandbox root, the same path jail the file tools enforce.

See fabri.sandbox.boxes for how the ssh and scp commands are built.
"""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from fabri.sandbox.boxes import (BoxError, BoxRegistry, Runner, copy_file, run_on_box,
                                 subprocess_runner)
from fabri.tools.approval import check_approval
from fabri.tools.manifest_schema import ToolManifest
from fabri.tools.result import tool_error, tool_ok

if TYPE_CHECKING:
    from fabri.tools.registry import ToolRegistry

DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 1800.0
MAX_OUTPUT_BYTES = 50_000
BOX_TOOL_NAMES = ("box_run", "box_put", "box_get")


def parse_boxes_config(raw: object) -> tuple[tuple[str, ...], str]:
    """(allowed box names, approval class) from a `tools.boxes` value."""
    if raw is None:
        return (), "write"
    if isinstance(raw, (list, tuple)):
        names, approval = raw, "write"
    elif isinstance(raw, Mapping):
        names, approval = raw.get("allow") or [], raw.get("approval") or "write"
        unknown = set(raw) - {"allow", "approval"}
        if unknown:
            raise ValueError(f"tools.boxes has unknown key(s): {', '.join(sorted(unknown))}")
    else:
        raise ValueError("tools.boxes must be a list of box names or a mapping with `allow`")
    if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) and n for n in names):
        raise ValueError("tools.boxes allow list must hold box names")
    if approval == "read":
        raise ValueError("tools.boxes approval must be write or always_approve; box tools change state")
    return tuple(dict.fromkeys(names)), check_approval(approval)


def _manifests(allowed: tuple[str, ...], approval: str) -> dict[str, ToolManifest]:
    box_prop = {"type": "string", "enum": list(allowed), "description": "A registered dev box name"}
    return {
        "box_run": ToolManifest(
            name="box_run", title="Run a command on a dev box",
            description=("Run a shell command on a registered dev box over ssh, in that box's work "
                         "directory. Returns exit_code, stdout and stderr (each capped at 50KB). exit_code "
                         "255 with ssh_error means ssh itself failed."),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop,
                "command": {"type": "string"},
                "timeout_s": {"type": "number", "description": f"Seconds, default {DEFAULT_TIMEOUT_S:g}, "
                                                               f"max {MAX_TIMEOUT_S:g}"}},
                "required": ["box", "command"]}),
        "box_put": ToolManifest(
            name="box_put", title="Copy a file to a dev box",
            description=("Copy one file from the sandbox to a dev box with scp. A relative remote_path is "
                         "under the box's work directory."),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop, "local_path": {"type": "string"}, "remote_path": {"type": "string"}},
                "required": ["box", "local_path", "remote_path"]}),
        "box_get": ToolManifest(
            name="box_get", title="Copy a file from a dev box",
            description=("Copy one file from a dev box into the sandbox with scp. A relative remote_path is "
                         "under the box's work directory."),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop, "remote_path": {"type": "string"}, "local_path": {"type": "string"}},
                "required": ["box", "remote_path", "local_path"]}),
    }


class BoxTools:
    """The handlers behind the three tools, bound to one allow list."""

    def __init__(self, allowed: tuple[str, ...], sandbox_root: str | Path, *,
                 registry: BoxRegistry | None = None, runner: Runner = subprocess_runner) -> None:
        self.allowed = allowed
        self.sandbox_root = Path(sandbox_root).resolve()
        self.registry = registry if registry is not None else BoxRegistry()
        self.runner = runner

    def _box(self, args: dict):
        name = args.get("box")
        if not isinstance(name, str) or name not in self.allowed:
            raise BoxError(f"box {name!r} is not allowed for this agent; allowed: {', '.join(self.allowed)}")
        return self.registry.get(name)

    def _local(self, raw: object) -> Path:
        if not isinstance(raw, str) or not raw:
            raise BoxError("local_path must be a non-empty path")
        path = (self.sandbox_root / raw).resolve()
        if path != self.sandbox_root and self.sandbox_root not in path.parents:
            raise BoxError(f"local_path {raw!r} escapes the sandbox root")
        return path

    def run(self, args: dict) -> dict:
        try:
            box = self._box(args)
            command = args.get("command")
            if not isinstance(command, str) or not command.strip():
                raise BoxError("command must be a non-empty string")
            timeout = args.get("timeout_s", DEFAULT_TIMEOUT_S)
            if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or timeout <= 0:
                raise BoxError("timeout_s must be a positive number")
        except BoxError as e:
            return tool_error(f"box_run: {e}")
        result = run_on_box(box, command, known_hosts=self.registry.known_hosts,
                            timeout_s=min(float(timeout), MAX_TIMEOUT_S),
                            max_output_bytes=MAX_OUTPUT_BYTES, runner=self.runner)
        if result["timed_out"]:
            return tool_error(f"box_run: timed out after {min(float(timeout), MAX_TIMEOUT_S):g}s on {box.name}",
                              result=result)
        if result.get("ssh_error"):
            return tool_error(f"box_run: ssh to {box.name} failed: {result['stderr'].strip()[:500]}",
                              result=result)
        # A nonzero exit from the command is a result, not a tool failure:
        # the model reads exit_code the same way it does for bash.
        return tool_ok(result)

    def put(self, args: dict) -> dict:
        try:
            box = self._box(args)
            local = self._local(args.get("local_path"))
            if not local.is_file():
                raise BoxError(f"local_path {args.get('local_path')!r} is not a file")
            remote = str(args.get("remote_path") or "")
            result = copy_file(box, str(local), remote, upload=True,
                               known_hosts=self.registry.known_hosts, runner=self.runner)
        except BoxError as e:
            return tool_error(f"box_put: {e}")
        return tool_ok(result) if result["ok"] else tool_error(f"box_put: copy to {box.name} failed", result=result)

    def get(self, args: dict) -> dict:
        try:
            box = self._box(args)
            local = self._local(args.get("local_path"))
            local.parent.mkdir(parents=True, exist_ok=True)
            remote = str(args.get("remote_path") or "")
            result = copy_file(box, remote, str(local), upload=False,
                               known_hosts=self.registry.known_hosts, runner=self.runner)
        except BoxError as e:
            return tool_error(f"box_get: {e}")
        return tool_ok(result) if result["ok"] else tool_error(f"box_get: copy from {box.name} failed",
                                                                result=result)


def register_box_tools(registry: "ToolRegistry", boxes_cfg: object, sandbox_root: str | Path, *,
                       box_registry: BoxRegistry | None = None, runner: Runner = subprocess_runner) -> list[str]:
    """Register the box tools when `boxes_cfg` allows at least one box.

    Returns the tool names registered (none when the config lists no boxes).
    Names in the config that are not registered yet are kept: the call fails
    with a clear error, and the config stays portable between machines."""
    allowed, approval = parse_boxes_config(boxes_cfg)
    if not allowed:
        return []
    tools = BoxTools(allowed, sandbox_root, registry=box_registry, runner=runner)
    manifests = _manifests(allowed, approval)
    handlers = {"box_run": tools.run, "box_put": tools.put, "box_get": tools.get}
    for name in BOX_TOOL_NAMES:
        registry.register_callable(manifests[name], handlers[name])
    return list(BOX_TOOL_NAMES)
