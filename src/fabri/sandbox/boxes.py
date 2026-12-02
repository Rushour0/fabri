"""Dev boxes: machines fabri reaches over SSH to run work on.

A dev box is any host you can already `ssh` into with a key: a cloud VM, a
machine under your desk, a CI runner. Register it once and agents that list
it under `tools.boxes` get `box_run`, `box_put` and `box_get`:

    fabri box add gpu1 --host 203.0.113.7 --user ubuntu --key ~/.ssh/gpu1.pem
    fabri box test gpu1

The registry is a JSON file, `boxes.json`, in `fabri.paths.user_dir()`. It
stores the key's path, never its contents. fabri keeps its own
`known_hosts` file next to it, so trusting a new box does not touch
`~/.ssh/known_hosts`.

Every connection shells out to the system `ssh` and `scp` with:

- `BatchMode=yes`: never prompt for a password or passphrase; a box that
  needs one fails fast instead of hanging an agent.
- `StrictHostKeyChecking=accept-new`: the first connection records the host
  key, and a changed key later is refused.
- `ConnectTimeout` and `ServerAliveInterval`, so a dead box or a dropped
  link ends the call instead of holding it open.

A command's timeout stops the local `ssh`. A remote process that ignores the
hangup can keep running on the box; use `timeout` in the command itself when
that matters.

Every function that runs something takes a `runner`, so tests pass a fake
and nothing here needs a network.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

from fabri import paths

REGISTRY_FILE = "boxes.json"
KNOWN_HOSTS_FILE = "known_hosts"
CONNECT_TIMEOUT_S = 10
SERVER_ALIVE_INTERVAL_S = 15
SERVER_ALIVE_COUNT_MAX = 3
DEFAULT_WORKDIR = "~/fabri-work"
# Exit code box_run reports when the workdir cannot be made or entered.
WORKDIR_EXIT = 97

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_HOST = re.compile(r"^[A-Za-z0-9_.:%\[\]-]{1,253}$")
_USER = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")


class BoxError(ValueError):
    """A box definition is invalid, or the named box is not registered."""


@dataclass
class RunResult:
    returncode: int
    stdout: str
    stderr: str


# runner(argv, timeout_s) -> RunResult. Raises subprocess.TimeoutExpired on timeout.
Runner = Callable[[Sequence[str], float], RunResult]


def subprocess_runner(argv: Sequence[str], timeout_s: float) -> RunResult:
    """The real runner: run argv with no stdin and capture its output."""
    proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout_s,
                          stdin=subprocess.DEVNULL, errors="replace")
    return RunResult(proc.returncode, proc.stdout, proc.stderr)


@dataclass
class Box:
    name: str
    host: str
    user: str | None = None
    key: str | None = None
    port: int = 22
    workdir: str = DEFAULT_WORKDIR
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not _NAME.match(self.name or ""):
            raise BoxError(f"box name {self.name!r} must be 1-64 letters, digits, '.', '_' or '-'")
        if not _HOST.match(self.host or "") or self.host.startswith("-"):
            raise BoxError(f"host {self.host!r} is not a hostname or IP address")
        if self.user is not None and not _USER.match(self.user):
            raise BoxError(f"user {self.user!r} is not a valid login name")
        if not isinstance(self.port, int) or not 0 < self.port < 65536:
            raise BoxError(f"port {self.port!r} must be between 1 and 65535")
        if not self.workdir or "\n" in self.workdir or "\0" in self.workdir:
            raise BoxError("workdir must be a non-empty single-line path")

    @property
    def destination(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def to_dict(self) -> dict:
        data = asdict(self)
        if not data["extra"]:
            data.pop("extra")
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Box":
        return cls(name=data["name"], host=data["host"], user=data.get("user"), key=data.get("key"),
                   port=int(data.get("port", 22)), workdir=data.get("workdir") or DEFAULT_WORKDIR,
                   extra=dict(data.get("extra") or {}))


def key_warning(key: str | Path) -> str | None:
    """A warning when the key file can be read or written by group or others.

    `ssh` itself refuses such a key ("UNPROTECTED PRIVATE KEY FILE"), so this
    says so at `fabri box add` time instead of at the first run. None when
    the mode is fine or the platform has no POSIX modes."""
    if os.name != "posix":
        return None
    mode = stat.S_IMODE(Path(key).stat().st_mode)
    if mode & 0o077:
        return (f"key {key} has mode {mode:o}; group or others can access it and ssh will refuse it. "
                f"Fix with: chmod 600 {shlex.quote(str(key))}")
    return None


class BoxRegistry:
    """The registered boxes, kept in one JSON file. Writes are atomic."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else paths.user_dir()

    @property
    def path(self) -> Path:
        return self.root / REGISTRY_FILE

    @property
    def known_hosts(self) -> Path:
        return self.root / KNOWN_HOSTS_FILE

    def _load(self) -> dict[str, Box]:
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        return {name: Box.from_dict({**entry, "name": name}) for name, entry in (data.get("boxes") or {}).items()}

    def _save(self, boxes: dict[str, Box]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        body = {"boxes": {name: {k: v for k, v in box.to_dict().items() if k != "name"}
                          for name, box in sorted(boxes.items())}}
        tmp = self.path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(body, handle, indent=2)
            handle.write("\n")
        os.replace(tmp, self.path)

    def list(self) -> list[Box]:
        return sorted(self._load().values(), key=lambda box: box.name)

    def get(self, name: str) -> Box:
        box = self._load().get(name)
        if box is None:
            raise BoxError(f"no box named {name!r}; add one with `fabri box add {name} --host <host>`")
        return box

    def add(self, box: Box, *, replace: bool = False) -> None:
        boxes = self._load()
        if box.name in boxes and not replace:
            raise BoxError(f"box {box.name!r} already exists; pass --replace to overwrite it")
        boxes[box.name] = box
        self._save(boxes)

    def remove(self, name: str) -> bool:
        boxes = self._load()
        if boxes.pop(name, None) is None:
            return False
        self._save(boxes)
        return True


def ssh_options(box: Box, known_hosts: Path, connect_timeout_s: int = CONNECT_TIMEOUT_S) -> list[str]:
    """The `-o` options and key flag shared by ssh and scp."""
    opts = [
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={connect_timeout_s}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", f"ServerAliveInterval={SERVER_ALIVE_INTERVAL_S}",
        "-o", f"ServerAliveCountMax={SERVER_ALIVE_COUNT_MAX}",
    ]
    if box.key:
        # IdentitiesOnly stops ssh offering every agent key first, which can
        # trip a server's MaxAuthTries before the right key is tried.
        opts += ["-o", "IdentitiesOnly=yes", "-i", box.key]
    return opts


def _remote_path(path: str) -> str:
    """Quote a remote path for the shell, keeping a leading `~/` expandable."""
    if path == "~":
        return "~"
    if path.startswith("~/"):
        return "~/" + shlex.quote(path[2:])
    return shlex.quote(path)


def remote_script(box: Box, command: str) -> str:
    """The script sent to the box: make and enter the workdir, then run `command`.

    The command is on its own line after `|| exit`, so a `;` in it cannot run
    anything when the workdir step failed."""
    workdir = _remote_path(box.workdir)
    return f"mkdir -p {workdir} && cd {workdir} || exit {WORKDIR_EXIT}\n{command}"


def ssh_argv(box: Box, command: str, known_hosts: Path, connect_timeout_s: int = CONNECT_TIMEOUT_S) -> list[str]:
    """argv for running `command` in the box's workdir.

    `--` ends ssh's options before the destination, so neither the host nor
    the command can be read as an ssh flag."""
    return ["ssh", *ssh_options(box, known_hosts, connect_timeout_s), "-p", str(box.port), "--",
            box.destination, remote_script(box, command)]


def resolve_remote(box: Box, path: str) -> str:
    """A remote path as given when absolute or `~`-based, else under the workdir."""
    if not path or "\n" in path or "\0" in path:
        raise BoxError("remote path must be a non-empty single-line path")
    if path.startswith("/") or path == "~" or path.startswith("~/"):
        return path
    return f"{box.workdir.rstrip('/')}/{path}"


def scp_argv(box: Box, source: str, target: str, known_hosts: Path, *, upload: bool,
             connect_timeout_s: int = CONNECT_TIMEOUT_S) -> list[str]:
    """argv for copying one file. With `upload`, `source` is local and `target`
    remote; otherwise the other way round. Remote paths go through
    `resolve_remote`."""
    if upload:
        endpoints = [source, f"{box.destination}:{resolve_remote(box, target)}"]
    else:
        endpoints = [f"{box.destination}:{resolve_remote(box, source)}", target]
    # -s: the SFTP protocol. The old scp protocol hands the remote path to a
    # shell on the box, where spaces and `;` in a file name would be run.
    return ["scp", "-q", "-s", *ssh_options(box, known_hosts, connect_timeout_s), "-P", str(box.port), "--",
            *endpoints]


def cap_output(text: str, max_bytes: int) -> tuple[str, bool]:
    """`text` cut to `max_bytes` UTF-8 bytes, and whether it was cut."""
    raw = text.encode("utf-8", errors="replace")
    if len(raw) <= max_bytes:
        return text, False
    return raw[:max_bytes].decode("utf-8", errors="ignore"), True


def run_on_box(box: Box, command: str, *, known_hosts: Path, timeout_s: float = 60.0,
               max_output_bytes: int = 50_000, runner: Runner = subprocess_runner) -> dict:
    """Run `command` on `box` and return exit code, capped output and seconds.

    Exit code 255 is ssh's own failure (unreachable box, refused key, changed
    host key); `ssh_error` is set then so the caller can tell it from the
    command's own exit code. A timeout returns `timed_out: True`."""
    argv = ssh_argv(box, command, known_hosts)
    started = time.monotonic()
    try:
        proc = runner(argv, timeout_s)
    except subprocess.TimeoutExpired:
        return {"box": box.name, "exit_code": None, "timed_out": True, "stdout": "", "stderr": "",
                "seconds": round(time.monotonic() - started, 3)}
    stdout, out_cut = cap_output(proc.stdout or "", max_output_bytes)
    stderr, err_cut = cap_output(proc.stderr or "", max_output_bytes)
    result = {"box": box.name, "exit_code": proc.returncode, "timed_out": False,
              "stdout": stdout, "stderr": stderr, "stdout_truncated": out_cut, "stderr_truncated": err_cut,
              "seconds": round(time.monotonic() - started, 3)}
    if proc.returncode == 255:
        result["ssh_error"] = True
    if proc.returncode == WORKDIR_EXIT:
        result["workdir_error"] = f"could not create or enter {box.workdir} (or the command exited {WORKDIR_EXIT})"
    return result


def copy_file(box: Box, source: str, target: str, *, upload: bool, known_hosts: Path,
              timeout_s: float = 120.0, runner: Runner = subprocess_runner) -> dict:
    """Copy one file to or from `box` with scp."""
    argv = scp_argv(box, source, target, known_hosts, upload=upload)
    started = time.monotonic()
    try:
        proc = runner(argv, timeout_s)
    except subprocess.TimeoutExpired:
        return {"box": box.name, "ok": False, "timed_out": True, "seconds": round(time.monotonic() - started, 3)}
    stderr, _ = cap_output(proc.stderr or "", 4_000)
    return {"box": box.name, "ok": proc.returncode == 0, "exit_code": proc.returncode, "stderr": stderr,
            "seconds": round(time.monotonic() - started, 3)}


# Prints one number, or nothing on a system without /proc/meminfo.
FREE_MEMORY_COMMAND = "awk '/^MemAvailable:/ {print int($2 / 1024)}' /proc/meminfo 2>/dev/null; true"
PROBE_TIMEOUT_S = 15.0


@dataclass
class Probe:
    """Whether a box answered, and its free memory when it reports one."""

    ok: bool
    free_mb: int | None = None
    error: str = ""


def probe_box(box: Box, *, known_hosts: Path, timeout_s: float = PROBE_TIMEOUT_S,
              runner: Runner = subprocess_runner) -> Probe:
    """Read the memory free on `box`. Changes nothing on it. Never raises."""
    argv = ["ssh", *ssh_options(box, known_hosts), "-p", str(box.port), "--", box.destination,
            FREE_MEMORY_COMMAND]
    try:
        proc = runner(argv, timeout_s)
    except subprocess.TimeoutExpired:
        return Probe(False, error=f"timed out after {timeout_s:g}s")
    except OSError as e:
        return Probe(False, error=str(e))
    if proc.returncode != 0:
        return Probe(False, error=(proc.stderr or "").strip()[:200] or f"ssh exited {proc.returncode}")
    text = (proc.stdout or "").strip()
    return Probe(True, free_mb=int(text) if text.isascii() and text.isdigit() else None)


def check_box(box: Box, *, known_hosts: Path, timeout_s: float = 30.0,
             runner: Runner = subprocess_runner,
             clock: Callable[[], float] = time.monotonic) -> dict:
    """Run `true` then `uname -a` on `box`. Returns ok, the round trip of
    `true` in milliseconds (connection setup included), and uname's line or
    ssh's error."""
    argv = ["ssh", *ssh_options(box, known_hosts), "-p", str(box.port), "--", box.destination]
    started = clock()
    try:
        first = runner([*argv, "true"], timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {timeout_s:g}s"}
    latency_ms = round((clock() - started) * 1000)
    if first.returncode != 0:
        return {"ok": False, "latency_ms": latency_ms,
                "error": (first.stderr or "").strip() or f"ssh exited {first.returncode}"}
    try:
        second = runner([*argv, "uname -a"], timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "latency_ms": latency_ms, "error": "uname -a timed out"}
    if second.returncode != 0:
        return {"ok": False, "latency_ms": latency_ms,
                "error": (second.stderr or "").strip() or f"uname exited {second.returncode}"}
    return {"ok": True, "latency_ms": latency_ms, "uname": (second.stdout or "").strip()}

