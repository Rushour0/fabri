"""`box_run`, `box_write`, `box_put` and `box_get`: agent tools for registered dev boxes.

An agent gets these tools only when its config names the boxes it may use:

    tools:
      boxes: [gpu1, build]          # short form
      # or
      boxes:
        allow: [gpu1, build]
        approval: always_approve    # ask a human before every call
        prefer: true                # box first, local second

A call may target only a box that is both in that list and in the registry
(`fabri box add`); anything else is refused before ssh runs. The default
approval class is `write`, the same as other tools that change state; set
`always_approve` to send every call through the run's approver (the terminal
prompt under `fabri run`, a Studio card under `fabri serve`).

`box_put` and `box_get` read and write local files only inside the run's
sandbox root, the same path jail the file tools enforce.

With `prefer: true` the agent may leave `box` out. fabri then picks the box
that answers with the most free memory and keeps it for the run, so files
stay in one place. Local shell and file-changing tools are refused while a box
answers, and allowed when none does.

See fabri.sandbox.boxes for how the ssh and scp commands are built.
"""
from __future__ import annotations

import logging
import posixpath
import shlex
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING

from fabri.sandbox.boxes import (Box, BoxError, BoxRegistry, Runner, copy_file, probe_box,
                                 resolve_remote, run_on_box, subprocess_runner)
from fabri.tools.approval import check_approval
from fabri.tools.manifest_schema import ToolManifest
from fabri.tools.result import tool_error, tool_ok

if TYPE_CHECKING:
    from fabri.tools.registry import ToolRegistry

DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 1800.0
MAX_OUTPUT_BYTES = 50_000
BOX_TOOL_NAMES = ("box_run", "box_write", "box_put", "box_get")
# Tools that run commands on this machine. Held back while a preferred box answers.
LOCAL_SHELL_TOOLS = frozenset({"bash", "python_exec", "python_eval", "run_shell_safe"})
# Tools that change files on this machine, held back the same way so the files
# and the commands that use them stay on one machine.
LOCAL_WRITE_TOOLS = frozenset({"write_file", "edit_file"})
# After no box answered, wait this long before asking again.
RETRY_SECONDS = 60.0

logger = logging.getLogger(__name__)


def parse_prefer(raw: object) -> bool:
    """Whether a `tools.boxes` value asks for box first."""
    prefer = raw.get("prefer", False) if isinstance(raw, Mapping) else False
    if not isinstance(prefer, bool):
        raise ValueError("tools.boxes prefer must be true or false")
    return prefer


def parse_boxes_config(raw: object) -> tuple[tuple[str, ...], str]:
    """(allowed box names, approval class) from a `tools.boxes` value."""
    if raw is None:
        return (), "write"
    if isinstance(raw, (list, tuple)):
        names, approval = raw, "write"
    elif isinstance(raw, Mapping):
        names, approval = raw.get("allow") or [], raw.get("approval") or "write"
        unknown = set(raw) - {"allow", "approval", "prefer"}
        if unknown:
            raise ValueError(f"tools.boxes has unknown key(s): {', '.join(sorted(unknown))}")
    else:
        raise ValueError("tools.boxes must be a list of box names or a mapping with `allow`")
    if not isinstance(names, (list, tuple)) or not all(isinstance(n, str) and n for n in names):
        raise ValueError("tools.boxes allow list must hold box names")
    if approval == "read":
        raise ValueError("tools.boxes approval must be write or always_approve; box tools change state")
    return tuple(dict.fromkeys(names)), check_approval(approval)


class BoxPicker:
    """Pick one box for a run: most free memory among those that answer. Thread safe."""

    def __init__(self, allowed: tuple[str, ...], registry: BoxRegistry, runner: Runner,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._allowed = allowed
        self._registry = registry
        self._runner = runner
        self._clock = clock
        self._lock = threading.Lock()
        self._current: str | None = None
        self._last: str | None = None
        self._none_until: float | None = None

    def pick(self) -> Box | None:
        """The run's box, or None when no allowed box answers."""
        with self._lock:
            if self._current is not None:
                try:
                    return self._registry.get(self._current)
                except BoxError:  # removed while in use
                    self._current = None
            if self._none_until is not None and self._clock() < self._none_until:
                return None
            boxes = []
            for name in self._allowed:
                try:
                    boxes.append(self._registry.get(name))
                except BoxError as e:
                    logger.info("skipping box: %s", e)
            chosen = self._best(boxes)
            if chosen is None:
                self._none_until = self._clock() + RETRY_SECONDS
                return None
            self._current = self._last = chosen.name
            self._none_until = None
            return chosen

    def _best(self, boxes: list[Box]) -> Box | None:
        if not boxes:
            return None

        def probe(box: Box):
            return probe_box(box, known_hosts=self._registry.known_hosts, runner=self._runner)

        with ThreadPoolExecutor(max_workers=min(8, len(boxes))) as pool:
            probes = list(pool.map(probe, boxes))
        up = [(box, p) for box, p in zip(boxes, probes) if p.ok]
        if not up:
            return None
        # A box this run already used holds its files, so it wins if it is back.
        # max() keeps the first of equals, so config order breaks ties.
        return max(up, key=lambda bp: (bp[0].name == self._last,
                                       -1 if bp[1].free_mb is None else bp[1].free_mb))[0]

    def reset(self) -> None:
        """Forget everything, for a new run."""
        with self._lock:
            self._current = self._last = self._none_until = None

    def use(self, name: str) -> None:
        """Keep a box the agent named, unless the run already has one."""
        with self._lock:
            if self._current is None:
                self._current = self._last = name
                self._none_until = None

    def lost(self, name: str) -> None:
        """Forget a box whose connection failed, so the next call probes again."""
        with self._lock:
            if self._current == name:
                self._current = None

    def gate(self, tool: str) -> str | None:
        """Why a local tool must not run now, or None."""
        if tool in LOCAL_SHELL_TOOLS:
            instead = "box_run"
        elif tool in LOCAL_WRITE_TOOLS:
            instead = "box_write or box_run"
        else:
            return None
        box = self.pick()
        if box is None:
            return None
        return f"box {box.name} is available and boxes come first; use {instead} instead"


def _manifests(allowed: tuple[str, ...], approval: str, prefer: bool = False) -> dict[str, ToolManifest]:
    box_prop = {"type": "string", "enum": list(allowed), "description": "A registered dev box name"}
    need_box = ["box"]
    first = ""
    if prefer:
        box_prop["description"] += ". Leave it out to use the run's box, picked by free memory"
        need_box = []
        first = (" Run commands here first. Local shell and write tools are refused while a box answers; "
                 "use them only when this reports that no box answered.")
    return {
        "box_run": ToolManifest(
            name="box_run", title="Run a command on a dev box",
            description=("Run a shell command on a registered dev box over ssh, in that box's work "
                         "directory. Returns exit_code, stdout and stderr (each capped at 50KB). exit_code "
                         "255 with ssh_error means ssh itself failed. Files on a box are separate from "
                         "local files: create them with box_write, read them with box_run, or copy with box_put and "
                         "box_get. write_file and read_file never touch a box." + first),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop,
                "command": {"type": "string"},
                "timeout_s": {"type": "number", "description": f"Seconds, default {DEFAULT_TIMEOUT_S:g}, "
                                                               f"max {MAX_TIMEOUT_S:g}"}},
                "required": [*need_box, "command"]}),
        "box_write": ToolManifest(
            name="box_write", title="Write a file on a dev box",
            description=("Write text to a file on a dev box, replacing it if it exists. A relative remote_path "
                         "is under the box's work directory. Missing parent directories are created."),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop, "remote_path": {"type": "string"}, "content": {"type": "string"}},
                "required": [*need_box, "remote_path", "content"]}),
        "box_put": ToolManifest(
            name="box_put", title="Copy a file to a dev box",
            description=("Copy one file from the sandbox to a dev box with scp. A relative remote_path is "
                         "under the box's work directory."),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop, "local_path": {"type": "string"}, "remote_path": {"type": "string"}},
                "required": [*need_box, "local_path", "remote_path"]}),
        "box_get": ToolManifest(
            name="box_get", title="Copy a file from a dev box",
            description=("Copy one file from a dev box into the sandbox with scp. A relative remote_path is "
                         "under the box's work directory."),
            command=[], output_schema={"type": "object"}, timeout_s=MAX_TIMEOUT_S, approval=approval,
            input_schema={"type": "object", "properties": {
                "box": box_prop, "remote_path": {"type": "string"}, "local_path": {"type": "string"}},
                "required": [*need_box, "remote_path", "local_path"]}),
    }


class BoxTools:
    """The handlers behind the box tools, bound to one allow list."""

    def __init__(self, allowed: tuple[str, ...], sandbox_root: str | Path, *,
                 registry: BoxRegistry | None = None, runner: Runner = subprocess_runner,
                 prefer: bool = False) -> None:
        self.allowed = allowed
        self.sandbox_root = Path(sandbox_root).resolve()
        self.registry = registry if registry is not None else BoxRegistry()
        self.runner = runner
        self.picker = BoxPicker(allowed, self.registry, runner) if prefer else None

    def _box(self, args: dict) -> Box:
        name = args.get("box")
        if name is None and self.picker is not None:
            box = self.picker.pick()
            if box is None:
                raise BoxError("no box answered; use local tools for now")
            return box
        if not isinstance(name, str) or name not in self.allowed:
            raise BoxError(f"box {name!r} is not allowed for this agent; allowed: {', '.join(self.allowed)}")
        return self.registry.get(name)

    def _seen(self, box: Box, exit_code: int | None) -> bool:
        """Note whether the box is reachable and return it. Exit 255 can be
        the command's own and a timeout (None) can be a slow command, so both
        ask the box again."""
        up = True
        if exit_code == 255 or (exit_code is None and self.picker is not None):
            up = probe_box(box, known_hosts=self.registry.known_hosts, runner=self.runner).ok
        if self.picker is not None:
            (self.picker.use if up else self.picker.lost)(box.name)
        return up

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
        up = self._seen(box, result["exit_code"])
        if result["timed_out"]:
            return tool_error(f"box_run: timed out after {min(float(timeout), MAX_TIMEOUT_S):g}s on {box.name}",
                              result=result)
        if up:
            result.pop("ssh_error", None)
        else:
            return tool_error(f"box_run: ssh to {box.name} failed: {result['stderr'].strip()[:500]}",
                              result=result)
        # A nonzero exit from the command is a result, not a tool failure:
        # the model reads exit_code the same way it does for bash.
        return tool_ok(result)

    def write(self, args: dict) -> dict:
        try:
            box = self._box(args)
            content = args.get("content")
            if not isinstance(content, str):
                raise BoxError("content must be a string")
            remote = resolve_remote(box, str(args.get("remote_path") or ""))
            # scp needs the directory. A leading ~/ stays unquoted so the remote
            # shell expands it.
            folder = posixpath.dirname(remote) or "/"
            home, _, rest = folder.partition("/")
            quoted = (f"~/{shlex.quote(rest)}" if rest else "~") if home == "~" else shlex.quote(folder)
            made = run_on_box(box, f"mkdir -p -- {quoted}", known_hosts=self.registry.known_hosts,
                              runner=self.runner)
            self._seen(box, made["exit_code"])
            if made["exit_code"] != 0:
                return tool_error(f"box_write: could not make {folder} on {box.name}", result=made)
            with tempfile.TemporaryDirectory() as tmp:
                local = Path(tmp) / "content"
                local.write_bytes(content.encode("utf-8"))
                result = copy_file(box, str(local), remote, upload=True,
                                   known_hosts=self.registry.known_hosts, runner=self.runner)
            self._seen(box, result.get("exit_code"))
        except (BoxError, UnicodeEncodeError) as e:
            return tool_error(f"box_write: {e}")
        return tool_ok(result) if result["ok"] else tool_error(f"box_write: copy to {box.name} failed", result=result)

    def put(self, args: dict) -> dict:
        try:
            box = self._box(args)
            local = self._local(args.get("local_path"))
            if not local.is_file():
                raise BoxError(f"local_path {args.get('local_path')!r} is not a file")
            remote = str(args.get("remote_path") or "")
            result = copy_file(box, str(local), remote, upload=True,
                               known_hosts=self.registry.known_hosts, runner=self.runner)
            self._seen(box, result.get("exit_code"))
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
            self._seen(box, result.get("exit_code"))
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
    prefer = parse_prefer(boxes_cfg)
    if not allowed:
        return []
    tools = BoxTools(allowed, sandbox_root, registry=box_registry, runner=runner, prefer=prefer)
    if tools.picker is not None:
        picker = tools.picker

        def gate(name: str) -> str | None:
            # Hold local tools back only when this agent has the box tool to use
            # instead; `enabled` or a tool scope may have dropped it.
            needed = "box_write" if name in LOCAL_WRITE_TOOLS else "box_run"
            return picker.gate(name) if {needed, "box_run"} & set(registry.tools) else None

        registry.add_call_gate(gate)
        registry.add_run_hook(picker.reset)
    manifests = _manifests(allowed, approval, prefer)
    handlers = {"box_run": tools.run, "box_write": tools.write, "box_put": tools.put, "box_get": tools.get}
    for name in BOX_TOOL_NAMES:
        registry.register_callable(manifests[name], handlers[name])
    return list(BOX_TOOL_NAMES)
