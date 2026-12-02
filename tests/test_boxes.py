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
from fabri.tools.box_tools import BoxTools, parse_boxes_config, register_box_tools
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
    assert names == ["box_run", "box_put", "box_get"]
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


def test_enabled_list_does_not_drop_box_tools(tmp_path, monkeypatch):
    """A config with `enabled: [read_file]` and `boxes: [...]` still gets the box tools."""
    from fabri.config import DEFAULT_CONFIG
    from fabri.runtime import build_tools

    monkeypatch.setenv("FABRI_HOME", str(tmp_path / "home"))
    cfg = {**DEFAULT_CONFIG["tools"], "sandbox_root": str(tmp_path), "boxes": ["gpu1"],
           "enabled": ["read_file"]}
    names = set(build_tools(cfg).tools)
    assert {"box_run", "box_put", "box_get"} <= names
    assert "write_file" not in names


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
