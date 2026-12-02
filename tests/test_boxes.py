"""Dev box registry, ssh/scp argv, the box tools and the `fabri box` commands.

No network and no real ssh: every run goes through a fake runner."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
from pathlib import Path

import pytest

from fabri import cli
from fabri.sandbox import boxes as boxmod
from fabri.sandbox.boxes import (Box, BoxError, BoxRegistry, RunResult, check_box, key_warning, run_on_box,
                                 scp_argv, ssh_argv)
from fabri.tools.box_tools import BoxPicker, BoxTools, parse_boxes_config, register_box_tools
from fabri.tools.registry import ToolRegistry

pytestmark = pytest.mark.unit


class FakeRunner:
    def __init__(self, results: list[object] | None = None) -> None:
        self.calls: list[tuple[list[str], float]] = []
        self.results = list(results or [])

    def __call__(self, argv, timeout_s):
        self.calls.append((list(argv), timeout_s))
        result = self.results.pop(0) if self.results else RunResult(0, "ok\n", "")
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def registry(tmp_path) -> BoxRegistry:
    reg = BoxRegistry(tmp_path / "home")
    reg.add(Box(name="gpu1", host="203.0.113.7", user="ubuntu", key="/keys/gpu1.pem", port=2222,
                workdir="~/work"))
    reg.add(Box(name="spare", host="spare.example.com"))
    return reg


# --- registry ----------------------------------------------------------------


def test_registry_round_trip(registry):
    again = BoxRegistry(registry.root)
    assert [b.name for b in again.list()] == ["gpu1", "spare"]
    gpu = again.get("gpu1")
    assert (gpu.host, gpu.user, gpu.key, gpu.port, gpu.workdir) == (
        "203.0.113.7", "ubuntu", "/keys/gpu1.pem", 2222, "~/work")
    assert again.get("spare").workdir == boxmod.DEFAULT_WORKDIR
    data = json.loads(registry.path.read_text())
    assert set(data["boxes"]) == {"gpu1", "spare"}
    assert "name" not in data["boxes"]["gpu1"]


def test_registry_stores_key_path_only(registry, tmp_path):
    key = tmp_path / "id.pem"
    key.write_text("-----BEGIN OPENSSH PRIVATE KEY-----\nSECRET\n")
    registry.add(Box(name="k", host="h", key=str(key)))
    assert "SECRET" not in registry.path.read_text()


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_registry_file_is_owner_only(registry):
    assert registry.path.stat().st_mode & 0o077 == 0


def test_registry_add_remove_and_errors(registry):
    with pytest.raises(BoxError, match="already exists"):
        registry.add(Box(name="gpu1", host="other"))
    registry.add(Box(name="gpu1", host="other"), replace=True)
    assert registry.get("gpu1").host == "other"
    assert registry.remove("gpu1") is True
    assert registry.remove("gpu1") is False
    with pytest.raises(BoxError, match="no box named"):
        registry.get("gpu1")


@pytest.mark.parametrize("kwargs", [
    {"name": "-bad", "host": "h"},
    {"name": "has space", "host": "h"},
    {"name": "ok", "host": "-oProxyCommand=x"},
    {"name": "ok", "host": "h; rm"},
    {"name": "ok", "host": "h", "user": "a b"},
    {"name": "ok", "host": "h", "port": 0},
    {"name": "ok", "host": "h", "workdir": "a\nb"},
])
def test_box_validation(kwargs):
    with pytest.raises(BoxError):
        Box(**kwargs)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_key_permission_warning(tmp_path):
    key = tmp_path / "id.pem"
    key.write_text("k")
    key.chmod(0o600)
    assert key_warning(key) is None
    key.chmod(0o644)
    warning = key_warning(key)
    assert warning and "644" in warning and "chmod 600" in warning
    key.chmod(0o640)
    assert key_warning(key)


# --- argv shape --------------------------------------------------------------


def test_ssh_argv_shape(registry):
    box = registry.get("gpu1")
    argv = ssh_argv(box, "ls -la", registry.known_hosts)
    assert argv[0] == "ssh"
    for opt in ("BatchMode=yes", "StrictHostKeyChecking=accept-new", "ConnectTimeout=10",
                f"UserKnownHostsFile={registry.known_hosts}", "ServerAliveInterval=15", "IdentitiesOnly=yes"):
        assert opt in argv and argv[argv.index(opt) - 1] == "-o"
    assert argv[argv.index("-i") + 1] == "/keys/gpu1.pem"
    assert argv[argv.index("-p") + 1] == "2222"
    # `--` ends ssh's options before the destination; the script is one argument.
    dash = argv.index("--")
    assert argv[dash + 1] == "ubuntu@203.0.113.7"
    assert len(argv) == dash + 3
    assert argv[-1] == "mkdir -p ~/work && cd ~/work || exit 97\nls -la"


def test_ssh_argv_without_key_or_user(registry):
    argv = ssh_argv(registry.get("spare"), "true", registry.known_hosts)
    assert "-i" not in argv and "IdentitiesOnly=yes" not in argv
    assert argv[argv.index("--") + 1] == "spare.example.com"


def test_workdir_is_quoted(tmp_path):
    box = Box(name="b", host="h", workdir="~/my dir; rm -rf x")
    script = boxmod.remote_script(box, "pwd")
    assert script.startswith("mkdir -p ~/'my dir; rm -rf x' && cd ~/'my dir; rm -rf x' || exit 97\n")


def test_scp_argv_upload_and_download(registry):
    box = registry.get("gpu1")
    up = scp_argv(box, "/local/a.txt", "out/a.txt", registry.known_hosts, upload=True)
    assert up[:2] == ["scp", "-q"]
    assert up[up.index("-P") + 1] == "2222"
    assert up[-3:] == ["--", "/local/a.txt", "ubuntu@203.0.113.7:~/work/out/a.txt"]
    down = scp_argv(box, "/etc/hostname", "/local/h", registry.known_hosts, upload=False)
    assert down[-2:] == ["ubuntu@203.0.113.7:/etc/hostname", "/local/h"]


# --- running -----------------------------------------------------------------


def test_run_on_box_caps_output_and_flags_ssh_errors(registry):
    box = registry.get("gpu1")
    runner = FakeRunner([RunResult(3, "x" * 100, "err"), RunResult(255, "", "Permission denied")])
    first = run_on_box(box, "make", known_hosts=registry.known_hosts, max_output_bytes=10, runner=runner,
                       timeout_s=5)
    assert first["exit_code"] == 3 and first["stdout"] == "x" * 10 and first["stdout_truncated"]
    assert runner.calls[0][1] == 5
    second = run_on_box(box, "make", known_hosts=registry.known_hosts, runner=runner)
    assert second["ssh_error"] is True


def test_run_on_box_timeout(registry):
    runner = FakeRunner([subprocess.TimeoutExpired("ssh", 1)])
    result = run_on_box(registry.get("gpu1"), "sleep 99", known_hosts=registry.known_hosts, runner=runner)
    assert result["timed_out"] is True and result["exit_code"] is None


def test_check_box_reports_latency_and_uname(registry):
    ticks = iter([0.0, 0.042])
    runner = FakeRunner([RunResult(0, "", ""), RunResult(0, "Linux gpu1 6.1 x86_64\n", "")])
    result = check_box(registry.get("gpu1"), known_hosts=registry.known_hosts, runner=runner,
                       clock=lambda: next(ticks))
    assert result == {"ok": True, "latency_ms": 42, "uname": "Linux gpu1 6.1 x86_64"}
    assert runner.calls[0][0][-1] == "true" and runner.calls[1][0][-1] == "uname -a"
    assert runner.calls[0][0][-2] == "ubuntu@203.0.113.7"


def test_check_box_failure(registry):
    runner = FakeRunner([RunResult(255, "", "Host key verification failed.\n")])
    result = check_box(registry.get("gpu1"), known_hosts=registry.known_hosts, runner=runner)
    assert result["ok"] is False and "Host key verification failed." in result["error"]
    assert len(runner.calls) == 1


# --- tools -------------------------------------------------------------------


def test_parse_boxes_config():
    assert parse_boxes_config(None) == ((), "write")
    assert parse_boxes_config(["a", "b", "a"]) == (("a", "b"), "write")
    assert parse_boxes_config({"allow": ["a"], "approval": "always_approve"}) == (("a",), "always_approve")
    for bad in ("a", {"allow": ["a"], "approval": "read"}, {"allow": ["a"], "extra": 1}, [""]):
        with pytest.raises(ValueError):
            parse_boxes_config(bad)


def test_tool_refuses_unregistered_or_unlisted_boxes(registry, tmp_path):
    runner = FakeRunner()
    tools = BoxTools(("gpu1", "ghost"), tmp_path, registry=registry, runner=runner)
    unlisted = tools.run({"box": "spare", "command": "ls"})
    assert unlisted["ok"] is False and "not allowed" in unlisted["error"]
    ghost = tools.run({"box": "ghost", "command": "ls"})
    assert ghost["ok"] is False and "no box named 'ghost'" in ghost["error"]
    assert runner.calls == []


def test_tool_run_returns_exit_code_and_output(registry, tmp_path):
    runner = FakeRunner([RunResult(1, "out", "boom")])
    tools = BoxTools(("gpu1",), tmp_path, registry=registry, runner=runner)
    result = tools.run({"box": "gpu1", "command": "false", "timeout_s": 99999})
    assert result["ok"] is True
    assert result["result"]["exit_code"] == 1 and result["result"]["stderr"] == "boom"
    assert runner.calls[0][1] == 1800.0


def test_tool_run_ssh_failure_is_a_tool_error(registry, tmp_path):
    runner = FakeRunner([RunResult(255, "", "Connection refused")])
    runner.results.append(RunResult(255, "", "Connection refused"))  # the follow-up check
    result = BoxTools(("gpu1",), tmp_path, registry=registry, runner=runner).run(
        {"box": "gpu1", "command": "ls"})
    assert result["ok"] is False and "Connection refused" in result["error"]


def test_put_and_get_stay_in_the_sandbox(registry, tmp_path):
    root = tmp_path / "sandbox"
    root.mkdir()
    (root / "a.txt").write_text("hi")
    runner = FakeRunner()
    tools = BoxTools(("gpu1",), root, registry=registry, runner=runner)
    assert tools.put({"box": "gpu1", "local_path": "a.txt", "remote_path": "a.txt"})["ok"] is True
    assert runner.calls[0][0][-2:] == [str(root / "a.txt"), "ubuntu@203.0.113.7:~/work/a.txt"]
    escaped = tools.put({"box": "gpu1", "local_path": "../outside", "remote_path": "x"})
    assert escaped["ok"] is False and "escapes the sandbox" in escaped["error"]
    got = tools.get({"box": "gpu1", "remote_path": "/var/log/app.log", "local_path": "logs/app.log"})
    assert got["ok"] is True and (root / "logs").is_dir()
    assert tools.get({"box": "gpu1", "remote_path": "x", "local_path": "/etc/passwd"})["ok"] is False
    assert len(runner.calls) == 2


def test_register_box_tools_opt_in_and_approval(registry, tmp_path):
    empty = ToolRegistry([], sandbox_root=str(tmp_path))
    assert register_box_tools(empty, [], tmp_path, box_registry=registry) == []
    assert not empty.tools
    reg = ToolRegistry([], sandbox_root=str(tmp_path))
    names = register_box_tools(reg, {"allow": ["gpu1"], "approval": "always_approve"}, tmp_path,
                               box_registry=registry, runner=FakeRunner())
    assert names == ["box_run", "box_write", "box_put", "box_get"]
    manifest = reg.tools["box_run"]
    assert manifest.approval == "always_approve"
    assert manifest.input_schema["properties"]["box"]["enum"] == ["gpu1"]
    # No approver configured: the registry's approval gate refuses the call.
    refused = reg.invoke("box_run", {"box": "gpu1", "command": "ls"})
    assert refused["ok"] is False and "needs human approval" in refused["error"]


def test_build_tools_wires_boxes_from_config(tmp_path, monkeypatch):
    from fabri.config import DEFAULT_CONFIG
    from fabri.runtime import build_tools

    monkeypatch.setenv("FABRI_HOME", str(tmp_path / "home"))
    cfg = {**DEFAULT_CONFIG["tools"], "sandbox_root": str(tmp_path), "boxes": ["gpu1"]}
    assert {"box_run", "box_put", "box_get"} <= set(build_tools(cfg).tools)
    assert "box_run" not in build_tools({**cfg, "boxes": []}).tools


def test_enabled_list_limits_box_tools_and_says_so(tmp_path, monkeypatch, caplog):
    from fabri.config import DEFAULT_CONFIG
    from fabri.runtime import build_tools

    monkeypatch.setenv("FABRI_HOME", str(tmp_path / "home"))
    cfg = {**DEFAULT_CONFIG["tools"], "sandbox_root": str(tmp_path), "boxes": ["gpu1"]}
    assert not any(n.startswith("box_") for n in build_tools({**cfg, "enabled": ["read_file"]}).tools)
    assert "lists no box tool" in caplog.text
    caplog.clear()
    names = set(build_tools({**cfg, "enabled": ["read_file", "box_run"]}).tools)
    assert names == {"read_file", "box_run"} and not caplog.text



# --- box first ---------------------------------------------------------------


class ProbeRunner:
    """Answers memory probes per host (None = unreachable); commands return `code`."""

    def __init__(self, free: dict[str, str | None], code: int = 0) -> None:
        self.free, self.code = free, code
        self.probes: list[str] = []
        self.ran: list[str] = []

    def __call__(self, argv, timeout_s):
        host = next(h for h in self.free if any(a == h or a.endswith("@" + h) for a in argv))
        if argv[-1] == boxmod.FREE_MEMORY_COMMAND:
            self.probes.append(host)
            value = self.free[host]
            return RunResult(255, "", "unreachable") if value is None else RunResult(0, value, "")
        self.ran.append(host)
        return RunResult(self.code, "ok", "")


GPU, SPARE = "203.0.113.7", "spare.example.com"


def _prefer(registry, tmp_path, runner) -> ToolRegistry:
    reg = ToolRegistry([], sandbox_root=str(tmp_path))
    register_box_tools(reg, {"allow": ["gpu1", "spare", "ghost"], "prefer": True}, tmp_path,
                       box_registry=registry, runner=runner)
    for name in ("bash", "read_file", "write_file"):
        reg.register_callable(reg.tools["box_run"].__class__(
            name=name, description="", command=[], input_schema={}, output_schema={}),
            lambda args: {"ok": True, "result": "local"})
    return reg


def test_prefer_picks_most_free_memory_and_keeps_it(registry, tmp_path):
    runner = ProbeRunner({GPU: "900\n", SPARE: "4000\n"})
    reg = _prefer(registry, tmp_path, runner)
    assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"
    runner.free[GPU] = "9000"
    assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"
    assert len(runner.probes) == 2


def test_prefer_memory_unknown_is_last_and_probe_is_safe(registry, tmp_path):
    runner = ProbeRunner({GPU: "", SPARE: "0"})
    assert _prefer(registry, tmp_path, runner).invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"


def test_prefer_refuses_local_shell_only_while_a_box_answers(registry, tmp_path):
    reg = _prefer(registry, tmp_path, ProbeRunner({GPU: "900", SPARE: None}))
    refused = reg.invoke("bash", {"command": "ls"})
    assert refused["ok"] is False and "gpu1" in refused["error"]
    assert reg.invoke("read_file", {})["ok"] is True
    assert "box_write" in reg.invoke("write_file", {})["error"]
    runner = ProbeRunner({GPU: None, SPARE: None})
    reg = _prefer(registry, tmp_path, runner)
    assert reg.invoke("bash", {"command": "ls"})["result"] == "local"
    none = reg.invoke("box_run", {"command": "ls"})
    assert none["ok"] is False and "no box answered" in none["error"]
    assert len(runner.probes) == 2  # the miss is remembered


def test_prefer_retries_boxes_after_a_miss(registry):
    now = [0.0]
    runner = ProbeRunner({GPU: None, SPARE: None})
    picker = BoxPicker(("gpu1", "spare"), registry, runner, clock=lambda: now[0])
    assert picker.pick() is None
    runner.free[GPU] = "10"
    assert picker.pick() is None
    now[0] = 61.0
    assert picker.pick().name == "gpu1"


def test_prefer_lost_box_falls_over_and_prefers_the_old_one(registry, tmp_path):
    runner = ProbeRunner({GPU: "900", SPARE: "4000"}, code=255)
    reg = _prefer(registry, tmp_path, runner)
    assert reg.invoke("box_run", {"command": "exit 255"})["result"]["exit_code"] == 255  # box is up
    runner.code, runner.free[GPU] = 0, "9000"
    assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"
    runner.code = 255
    runner.free[SPARE] = None
    assert reg.invoke("box_run", {"command": "ls"})["ok"] is False
    runner.code = 0
    assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "gpu1"


def test_timeout_on_a_dead_box_frees_local_tools(registry, tmp_path):
    runner = ProbeRunner({GPU: "900", SPARE: None})

    def run(argv, timeout_s):
        if argv[-1] != boxmod.FREE_MEMORY_COMMAND:
            runner.free[GPU] = None
            raise subprocess.TimeoutExpired("ssh", 1)
        return runner(argv, timeout_s)

    reg = _prefer(registry, tmp_path, run)
    assert "timed out" in reg.invoke("box_run", {"command": "ls"})["error"]
    assert reg.invoke("bash", {})["ok"] is True


def test_new_run_forgets_the_box_and_a_removed_box_is_safe(registry, tmp_path):
    runner = ProbeRunner({GPU: "900", SPARE: "4000"})
    reg = _prefer(registry, tmp_path, runner)
    reg.invoke("box_run", {"box": "gpu1", "command": "ls"})
    with reg.run_scope():
        assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"
        runner.free[GPU] = "9000"
        with reg.run_scope():  # an overlapping run joins the same box
            assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"
    with pytest.raises(RuntimeError), reg.run_scope():
        assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "gpu1"
        raise RuntimeError
    assert reg._active_runs == 0
    runner.free[GPU] = "900"
    with reg.run_scope():
        assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "spare"
    registry.remove("spare")
    assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "gpu1"


def test_repair_attempts_keep_the_box(registry, tmp_path, monkeypatch):
    from fabri.core import agent

    runner = ProbeRunner({GPU: "900", SPARE: "4000"})
    reg = _prefer(registry, tmp_path, runner)
    boxes = []

    def attempt(task, **kw):
        boxes.append(kw["tools"].invoke("box_run", {"command": "ls"})["result"]["box"])
        return {}

    def repair(task, result, cfg, kwargs):
        runner.free[GPU] = "9000"
        return attempt(task, **kwargs)

    monkeypatch.setattr(agent, "_run_single_attempt", attempt)
    monkeypatch.setattr(agent, "_run_with_repair", repair)
    agent.run_agent("t", None, reg, None, repair={"enabled": True})
    assert boxes == ["spare", "spare"]


def test_gates_compose_and_a_broken_gate_refuses(registry, tmp_path):
    reg = _prefer(registry, tmp_path, ProbeRunner({GPU: "900", SPARE: None}))
    reg.add_call_gate(lambda name: 1 / 0 if name == "read_file" else None)
    assert "ZeroDivisionError" in reg.invoke("read_file", {})["error"]
    assert "gpu1" in reg.invoke("bash", {})["error"]


def test_local_tools_run_when_the_box_tools_were_dropped(registry, tmp_path):
    reg = _prefer(registry, tmp_path, ProbeRunner({GPU: "900", SPARE: None}))
    for name in [n for n in reg.tools if n.startswith("box_")]:
        del reg.tools[name]
    assert reg.invoke("bash", {})["ok"] is True


def test_box_write_makes_the_folder_then_copies(registry, tmp_path):
    copied = []

    class Runner(FakeRunner):
        def __call__(self, argv, timeout_s):
            if argv[0] == "scp":
                copied.append(Path(argv[-2]).read_bytes())
            return super().__call__(argv, timeout_s)

    runner = Runner()
    tools = BoxTools(("gpu1",), tmp_path, registry=registry, runner=runner)
    args = {"box": "gpu1", "remote_path": "a b/x.txt", "content": "h\u00e9llo\r\n"}
    assert tools.write(args)["ok"] is True
    assert "mkdir -p -- ~/'work/a b'" in runner.calls[0][0][-1]
    assert runner.calls[1][0][-1] == "ubuntu@203.0.113.7:~/work/a b/x.txt"
    assert copied == ["h\u00e9llo\r\n".encode()]
    failed = BoxTools(("gpu1",), tmp_path, registry=registry, runner=FakeRunner([RunResult(1, "", "denied")]))
    assert failed.write(args)["ok"] is False and len(failed.runner.calls) == 1
    assert "not allowed" in tools.write({**args, "box": "spare"})["error"]
    assert tools.write({**args, "content": 1})["ok"] is False


def test_prefer_keeps_a_box_the_agent_named(registry, tmp_path):
    runner = ProbeRunner({GPU: "900", SPARE: "4000"})
    reg = _prefer(registry, tmp_path, runner)
    reg.invoke("box_run", {"box": "gpu1", "command": "ls"})
    assert reg.invoke("box_run", {"command": "ls"})["result"]["box"] == "gpu1"
    assert runner.probes == []


def test_without_prefer_nothing_is_gated_and_box_is_required(registry, tmp_path):
    reg = ToolRegistry([], sandbox_root=str(tmp_path))
    register_box_tools(reg, ["gpu1"], tmp_path, box_registry=registry, runner=FakeRunner())
    assert reg._call_gates == []
    assert "missing required" in reg.invoke("box_run", {"command": "ls"})["error"]
    with pytest.raises(ValueError):
        register_box_tools(reg, {"allow": ["gpu1"], "prefer": "yes"}, tmp_path, box_registry=registry)


def test_probe_never_raises(registry):
    for error in (subprocess.TimeoutExpired("ssh", 1), FileNotFoundError("ssh")):
        probe = boxmod.probe_box(registry.get("gpu1"), known_hosts=registry.known_hosts,
                                 runner=FakeRunner([error]))
        assert probe.ok is False and probe.error


# --- cli ---------------------------------------------------------------------


def _ns(**kw) -> argparse.Namespace:
    return argparse.Namespace(**kw)


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_cli_add_list_remove(tmp_path, capsys, monkeypatch):
    root = tmp_path / "home"
    key = tmp_path / "gpu.pem"
    key.write_text("k")
    key.chmod(0o644)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: Path("/home/me")))
    cli.cmd_box_add(_ns(name="gpu1", host="203.0.113.7", user="ec2-user", key=str(key), port=22,
                        workdir="/home/me/work", replace=False, box_root=str(root)))
    out = capsys.readouterr()
    assert "chmod 600" in out.err and "added box gpu1" in out.out
    box = BoxRegistry(root).get("gpu1")
    assert box.key == str(key.resolve()) and box.workdir == "~/work"
    cli.cmd_box_list(_ns(json=True, box_root=str(root)))
    assert json.loads(capsys.readouterr().out)[0]["name"] == "gpu1"
    cli.cmd_box_remove(_ns(name="gpu1", box_root=str(root)))
    assert BoxRegistry(root).list() == []
    with pytest.raises(SystemExit):
        cli.cmd_box_remove(_ns(name="gpu1", box_root=str(root)))


def test_cli_add_refuses_missing_key(tmp_path):
    with pytest.raises(SystemExit):
        cli.cmd_box_add(_ns(name="b", host="h", user=None, key=str(tmp_path / "nope.pem"), port=22,
                            workdir=None, replace=False, box_root=str(tmp_path)))


def test_cli_test_uses_check_box(tmp_path, capsys, monkeypatch):
    root = tmp_path / "home"
    BoxRegistry(root).add(Box(name="b", host="h"))
    monkeypatch.setattr(boxmod, "check_box", lambda box, **kw: {"ok": True, "latency_ms": 7, "uname": "Linux b"})
    cli.cmd_box_test(_ns(name="b", timeout_s=5.0, box_root=str(root)))
    assert "ok, 7 ms" in capsys.readouterr().out
