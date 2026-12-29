import asyncio
import base64
import io
import json
import os
import subprocess
import tarfile

import pytest

from remote_cli.registry import alias, channel
from remote_cli.session import ExecWatcher, SessionManager
from remote_cli.transfer import extract_tar_gz_bytes
from remote_cli.tui import Dashboard
from remote_cli.workspace import Workspace, events


@pytest.mark.parametrize(
    "name", ["-oProxyCommand=bad", "../../bad", "vps/a", "s_reserved", "", "a b"]
)
def test_validation(name):
    with pytest.raises(ValueError):
        alias(name)


async def test_watcher():
    w = ExecWatcher("xyz", "test")
    w.feed(w.end_marker_prefix + "0__")
    assert not w.future.done()
    for part in (w.start_marker[:7], w.start_marker[7:], "x" * 200000, w.end_marker_prefix, "42__"):
        w.feed(part)
    result = await w.future
    assert result.truncated and result.exit_code == 42 and len(result.output) <= 131072


@pytest.fixture
async def local():
    w = Workspace(SessionManager(), ":memory:")
    s = w.manager.create_session(["/bin/sh"])
    try:
        yield w, s
    finally:
        s.close()


async def test_shared(local):
    w, s = local
    result = await w.execute(s, "export X=5; echo test # trailing", 2, "cli")
    assert result["output"] == "test"
    assert (await w.execute(s, 'echo "$X"', 2, "cli"))["output"] == "5"
    busy = asyncio.create_task(w.execute(s, "sleep 1", 0.1, "cli"))
    await asyncio.sleep(0.02)
    with pytest.raises(RuntimeError):
        await w.execute(s, "echo bad", 2, "cli")
    assert (await busy)["timed_out"]
    with pytest.raises(RuntimeError):
        await w.execute(s, "echo bad", 2, "cli")
    assert w.audit({"status": "timeout"})


async def test_control_and_events(local):
    w, s = local

    async def send(op, key="a", **kw):
        return await w.dispatch(dict(op=op, key=key * 32, target=s.session_id, **kw), "tui")

    await send("frame")
    assert (await send("frame", "b"))["info"]["attached_clients"] == 2
    await send("take")
    with pytest.raises(RuntimeError):
        await send("take", "b")
    with pytest.raises(RuntimeError):
        await send("input", "b", text="bad")
    await send("input", text="echo ok\n")
    await send("release", confirmed=True)
    await send("take", "b")
    await send("leave", "b")
    start = events(s, {})["cursor"]
    s._handle_output_data("π".encode())
    assert base64.b64decode(events(s, dict(cursor=start))["bytes"]) == "π".encode()
    for _ in range(515):
        s._handle_output_data(b"x")
    assert events(s, dict(cursor=start))["rotated"]
    assert events(s, dict(cursor="old:2"))["rotated"]


async def test_registry_policy(tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    w = Workspace(SessionManager(), db)
    await w.dispatch(dict(op="add", target="pi", enabled=False, ssh="home"))
    assert not await w.dispatch(dict(op="hosts"), "mcp")
    for op in ("exec", "run", "snapshot", "edit", "transfer", "login"):
        with pytest.raises(ValueError):
            await w.dispatch(dict(op=op, target="pi"), "mcp")
    await w.dispatch(dict(op="edit", target="pi", access="read"))
    assert (await w.dispatch(dict(op="status", target="pi"), "mcp"))["state"] == "disabled"
    with pytest.raises(ValueError):
        await w.dispatch(dict(op="run", target="pi"), "mcp")
    w.record("pi/main", "exec", "started", "cli", "TOKEN=secret", ref="interrupted")
    w.db.close()
    w = Workspace(SessionManager(), db)
    assert w.state["pi"] == "disabled"
    assert "secret" not in str(w.audit({}))
    assert w.audit(dict(status="unknown", host="pi", actor="cli"))
    assert db.stat().st_mode & 0o777 == 0o600
    await w.dispatch(dict(op="remove", target="pi"))


async def test_fake_jobs(tmp_path, monkeypatch):
    monkeypatch.setenv("REMOTE_CLI_DIR", str(tmp_path))
    binary = tmp_path / "ssh"
    binary.write_text('#!/bin/sh\nfor arg; do :; done\nexec /bin/sh -c "$arg"\n')
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    w = Workspace(SessionManager(), ":memory:")
    await w.dispatch(dict(op="add", target="pi", ssh="pi", enabled=False, access="allow"))
    w.state["pi"] = "online"

    async def run(cmd, **kw):
        return await w.dispatch(dict(op="run", target="pi", command=cmd, **kw), "mcp")

    job = await run("printf hi; printf err >&2; exit 5", background=True)
    r = await w.dispatch(dict(op="wait", id=job["id"]), "mcp")
    assert (r["stdout"], r["stderr"], r["exit_code"]) == ("hi", "err", 5)
    assert (await run("exec sleep 1", timeout=0.04))["status"] == "timeout"
    j = await run("exec sleep 2", background=True)
    await asyncio.sleep(0.05)
    assert (await w.dispatch(dict(op="cancel", id=j["id"])))["status"] == "cancelled"
    assert (await run("head -c 180000 /dev/zero"))["truncated"]
    assert "ProxyCommand=/usr/bin/false" in channel("/missing")


async def test_dashboard(local):
    w, s = local
    app = Dashboard()

    async def rpc(op, **kw):
        return await w.dispatch(dict(op=op, **kw), "tui")

    app.rpc = rpc
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.press("f2")
        assert app.mine
        await pilot.press("e", "c", "h", "o", "space", "9", "enter")
        await pilot.pause(0.25)
        assert "echo 9" in s.screen.snapshot()
        await pilot.press("f2", "f5")
        assert app.mode == "audit" and not s.owner
        await pilot.press("f6", "f8")
        assert app.mode == "terminal"
    assert s.status == "active"


@pytest.mark.parametrize(
    "name,kind",
    [
        ("../bad", tarfile.REGTYPE),
        ("/bad", tarfile.REGTYPE),
        ("link", tarfile.SYMTYPE),
        ("linked", tarfile.LNKTYPE),
    ],
)
def test_archive(tmp_path, name, kind):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        m = tarfile.TarInfo(name)
        m.type = kind
        m.linkname = "../../secret"
        tar.addfile(m)
    with pytest.raises(ValueError):
        extract_tar_gz_bytes(buf.getvalue(), tmp_path)


def test_stdio():
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        env = dict(os.environ, REMOTE_CLI_DIR=root)

        def cli(*args, **kw):
            return subprocess.run(
                ["remote-cli", *args],
                text=True,
                capture_output=True,
                check=True,
                env=env,
                timeout=15,
                **kw,
            )

        try:
            cli("host", "add", "pi", "--ssh", "test", "--no-enabled")
            req = [
                dict(id=1, method="initialize", params=dict(protocolVersion="2025-06-18")),
                dict(method="notifications/initialized"),
                dict(id=2, method="tools/list"),
                dict(id=3, method="tools/call", params=dict(name="hosts")),
                dict(
                    id=4,
                    method="tools/call",
                    params=dict(name="run", arguments=dict(target="pi", command="false")),
                ),
            ]
            responses = [
                json.loads(line)["result"]
                for line in cli(
                    "mcp", input="".join(json.dumps(dict(jsonrpc="2.0", **r)) + "\n" for r in req)
                ).stdout.splitlines()
            ]
            assert responses[0]["protocolVersion"] == "2025-06-18"
            assert (
                responses[1]["tools"]
                and responses[2]["content"][0]["text"] == "[]"
                and responses[3]["isError"]
            )
        finally:
            cli("daemon", "stop")


async def test_ssh_profile_hooks_and_privacy(monkeypatch, tmp_path):
    from remote_cli.session import Session

    monkeypatch.setenv("REMOTE_CLI_DIR", str(tmp_path))
    monkeypatch.setattr(Session, "start", lambda self: None)
    w = Workspace(SessionManager(), ":memory:")
    await w.dispatch(dict(op="add", target="pi", ssh="pi", enabled=False, hooks=True))
    w.state["pi"] = "online"
    w.spawn("pi", "main")
    s = w.manager.get_session("pi/main")
    assert s.unknown
    with pytest.raises(RuntimeError, match="startup"):
        w.claim(s, "early", "tui")
    data = b"\033]777;rcli;4;" + base64.b64encode(b"echo hello") + b"\007"
    s._handle_output_data(data[:7])
    s._handle_output_data(data[7:])
    assert w.audit(dict(actor="shell", search="hello"))[0]["exit_code"] == 4
    w.hosts["pi"].update(private=True, tmux=True)
    w.spawn("pi", "logs")
    s = w.manager.get_session("pi/logs")
    assert s.unknown and s.command[-1].startswith("exec tmux new-session -A")
    s._handle_output_data(b"private")
    assert not s.events and not s.buffer.get_lines()
    with pytest.raises(ValueError):
        await w.dispatch(dict(op="logs", target="pi/logs"))


def test_transfer_mux_only(tmp_path, monkeypatch):
    from remote_cli.transfer import TransferManager

    monkeypatch.setenv("REMOTE_CLI_DIR", str(tmp_path))

    class Client:
        def work(self, *args, **kw):
            return dict(key="cm_123", target="fixture")

    cmds = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: cmds.append(cmd))
    local = tmp_path / "file"
    local.write_text("payload")
    m = TransferManager(Client())
    m.upload("test", local, "/remote/file with space")
    assert cmds[0][0] == "scp" and "ProxyCommand=/usr/bin/false" in cmds[0]
    assert (
        "StrictHostKeyChecking=yes" in cmds[0] and cmds[0][-1] == "fixture:/remote/file with space"
    )
    with pytest.raises(ValueError):
        m.upload("test", local, "/remote/$(command)")
    link = tmp_path / "symlink"
    link.symlink_to(local)
    with pytest.raises(ValueError):
        m.upload("test", link, "/remote/file")


@pytest.mark.parametrize("shell", ["bash", "zsh"])
async def test_hook_scripts(shell):
    import re
    import shutil

    if not shutil.which(shell):
        pytest.skip(shell)
    command = [shell, "-f", "-i"] if shell == "zsh" else [shell, "--noprofile", "--norc", "-i"]
    s = SessionManager().create_session(command)
    try:
        for line in [f"source integrations/{shell}.sh", "echo hello", "false", "echo done"]:
            await asyncio.sleep(0.12)
            s.write_input((line + "\n").encode())
        await asyncio.sleep(0.25)
        matches = re.findall(rb"777;rcli;(\d+);([a-zA-Z0-9+/=]+)\007", s.buffer.get_raw_bytes())
        assert (b"1", b"false") in [(k, base64.b64decode(v)) for k, v in matches], (
            s.buffer.get_raw_bytes()[-900:]
        )
    finally:
        s.close()


def test_singleton_and_bare_tty():
    import fcntl
    import pty
    import select
    import struct
    import tempfile
    import termios
    import time

    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        env = dict(os.environ, REMOTE_CLI_DIR=root, TERM="xterm-256color")

        def cli(*args):
            return subprocess.run(
                ["remote-cli", *args],
                capture_output=True,
                text=True,
                env=env,
                check=True,
                timeout=10,
            ).stdout

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 32, 120, 0, 0))
        try:
            procs = [subprocess.Popen(["remote-cli", "daemon", "start"], env=env) for _ in range(4)]
            assert all(p.wait(timeout=10) == 0 for p in procs)
            assert os.stat(root + "/remote-cli.sock").st_mode & 0o777 == 0o600
            cli("session", "create", "-d", "--", "/bin/sh")
            sid = json.loads(cli("ls", "--json"))[0]["session_id"]
            with subprocess.Popen(
                ["remote-cli"], env=env, stdin=slave, stdout=slave, stderr=slave
            ) as app:
                try:
                    output = b""
                    deadline = time.monotonic() + 7
                    while time.monotonic() < deadline and sid.encode() not in output:
                        if select.select([master], [], [], 0.1)[0]:
                            output += os.read(master, 8192)
                    assert sid.encode() in output
                    os.write(master, b"\033[21~")
                    while app.poll() is None and time.monotonic() < deadline:
                        if select.select([master], [], [], 0.1)[0]:
                            os.read(master, 8192)
                    assert app.poll() == 0
                finally:
                    if app.poll() is None:
                        app.kill()
            assert cli("exec", sid, "echo live").strip() == "live"
        finally:
            os.close(master)
            os.close(slave)
            cli("daemon", "stop")


async def test_copilot_activity(local, tmp_path, monkeypatch):
    """Exercise the same dispatch as exec/run while watching through Textual."""
    w, s = local
    monkeypatch.setenv("REMOTE_CLI_DIR", str(tmp_path))
    ssh = tmp_path / "ssh"
    ssh.write_text('#!/bin/sh\nfor arg; do :; done\nexec /bin/sh -c "$arg"\n')
    ssh.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":" + os.environ["PATH"])
    await w.dispatch(dict(op="add", target="vps", enabled=False, ssh="fixture"))
    w.state["vps"] = "online"
    del w.manager.sessions[s.session_id]
    s.session_id = "vps/main"
    s.ready = True
    w.manager.sessions[s.session_id] = s
    app = Dashboard()

    async def rpc(op, **kw):
        return await w.dispatch(dict(op=op, **kw), "tui")

    app.rpc = rpc

    def read(selector):
        return str(app.query_one(selector).content)

    async with app.run_test(size=(114, 34)) as pilot:
        await w.dispatch(dict(op="exec", target="vps", command="echo SHARED", label="agent"))
        await pilot.pause(0.3)
        assert "cli:agent" in read("#activity") and "echo SHARED" in read("#activity")
        assert "SHARED" in read("#display")
        assert "SHARED" in events(s, {})["text"]
        await pilot.press("f2")
        assert s.owner == app.token
        gate = tmp_path / "done"
        job = asyncio.create_task(
            w.dispatch(
                dict(
                    op="run",
                    target="vps",
                    label="agent",
                    command=f"echo ISOLATED; echo warning >&2; while [ ! -e {gate} ]; do sleep .05; done",
                    timeout=6,
                )
            )
        )
        try:
            await pilot.pause(0.4)
            assert app.mode == "terminal" and s.owner == app.token
            assert "1/1 running" in read("#list") and "cli:agent" in read("#list")
            assert "ISOLATED" not in read("#display") and "ISOLATED" not in events(s, {})["text"]
            await pilot.press("f6")
            selected = app.job_id
            assert selected and not job.done()
            assert "STDOUT\nISOLATED" in read("#display") and "STDERR\nwarning" in read("#display")
            newer = await w.dispatch(
                dict(op="run", target="vps", command="TOKEN=never_show echo ok", background=True)
            )
            await pilot.pause(0.3)
            assert app.job_id == selected and "never_show" not in read("#list")
            await pilot.press("down")
            assert app.job_id == newer["id"] and "[hidden]" in read("#display")
            await pilot.press("f8")
            assert app.target == "vps/main" and "SHARED" in read("#display")
        finally:
            gate.touch()
            await job
        w.hosts["vps"]["private"] = True
        assert all("preview" not in j for j in await rpc("jobs"))
        assert "preview" not in await rpc("job", id=selected)


async def test_timeout_requires_human_confirmed_release(local):
    w, s = local
    result = await w.execute(s, "sleep 0.2; echo LATE", 0.05, "cli:agent")
    assert result["timed_out"]
    await asyncio.sleep(0.4)
    assert s.get_info().control == "unknown"
    with pytest.raises(RuntimeError, match="Shift\\+F2"):
        await w.execute(s, "echo BLOCKED", 1, "cli:agent")
    assert "BLOCKED" not in events(s, {})["text"]
    app = Dashboard()

    async def rpc(op, **kw):
        return await w.dispatch(dict(op=op, **kw), "tui")

    app.rpc = rpc
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.press("f2")
        assert s.owner == app.token
        for source in ("cli", "mcp"):
            with pytest.raises(ValueError):
                await w.dispatch(
                    dict(op="release", target=s.session_id, key=app.token, confirmed=True), source
                )
        assert s.owner == app.token and s.unknown
        await pilot.press("f2")
        assert s.get_info().control == "unknown"
        await pilot.press("f2", "shift+f2")
        assert s.get_info().control == "free"
        assert (await w.execute(s, "echo RECOVERED", 2, "cli:agent"))["output"] == "RECOVERED"


async def test_offline_close_and_stale_login(tmp_path, monkeypatch):
    from remote_cli.daemon import DaemonServer
    from remote_cli.protocol import ActionType, Request

    monkeypatch.setenv("REMOTE_CLI_DIR", str(tmp_path))
    server = DaemonServer(tmp_path / "test.sock")
    w = server.work = Workspace(server.session_manager, ":memory:")
    await w.dispatch(dict(op="add", target="pi", ssh="fixture", enabled=False))
    reply = await server._dispatch_request(
        Request(action=ActionType.CLOSE_SESSION, session_id="pi/main")
    )
    assert not reply.success and w.hosts["pi"]["names"] == ["main"]
    first = await w.login("pi")
    current = await w.login("pi")
    with pytest.raises(ValueError, match="Stale"):
        await w.login("pi", first["key"])
    assert w.pending["pi"] == current["key"]

    class Probe:
        returncode = None

        def kill(self):
            self.returncode = -9

        async def wait(self):
            if self.returncode is None:
                raise TimeoutError
            return self.returncode

    probe = Probe()

    async def spawn(*args, **kw):
        return probe

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(ValueError, match="verify"):
        await w.login("pi", current["key"])
    assert probe.returncode == -9 and w.state["pi"] == "disabled"


def test_reject_untrusted_directories(tmp_path, monkeypatch):
    from remote_cli.transfer import TransferManager, create_tar_gz_bytes
    from remote_cli.utils import get_cm_dir

    monkeypatch.setenv("REMOTE_CLI_DIR", str(tmp_path))
    src = tmp_path / "files"
    src.mkdir()
    (tmp_path / "cm").symlink_to(src, target_is_directory=True)
    with pytest.raises(PermissionError):
        get_cm_dir()

    class Local:
        def work(self, *args, **kw):
            return dict(local=True)

    with pytest.raises(ValueError, match="inside source"):
        TransferManager(Local()).upload("s_test", src, str(src / "sub"))
    (src / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="Symlinks"):
        create_tar_gz_bytes(src)


async def test_shell_script_is_not_idle_and_audit_hides_credentials():
    from remote_cli.registry import redact
    from remote_cli.session import Session

    assert Session("s_test", "script", ["/bin/sh", "-c", "sleep 2"]).unknown
    assert not Session("s_test", "interactive", ["/bin/sh", "-i"]).unknown
    for text in [
        "curl -u demo:example https://example.invalid",
        "curl --user=demo:example",
        "mysql -pexample",
        "echo github_pat_example",
    ]:
        assert redact(text) == "[hidden]"
