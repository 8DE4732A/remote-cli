"""Exercise OpenSSH with an isolated config, ephemeral keys and a loopback-only server."""

import getpass
import json
import os
import pty
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import pytest


@pytest.mark.skipif(os.getenv("RCLI_LOOPBACK") != "1", reason="explicit isolated Linux runner only")
def test_loopback():
    with tempfile.TemporaryDirectory(dir=Path.home()) as directory:
        root = Path(directory)

        def local(*cmd):
            return subprocess.run(
                cmd, text=True, check=True, capture_output=True, timeout=10
            ).stdout

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        for key in ("host", "client"):
            local("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", root / key)
        (root / "known").write_text(f"[127.0.0.1]:{port} " + (root / "host.pub").read_text())
        (root / "sshd_config").write_text(f"""ListenAddress 127.0.0.1
Port {port}
HostKey {root}/host
AuthorizedKeysFile {root}/client.pub
PidFile {root}/pid
PasswordAuthentication no
KbdInteractiveAuthentication no
AllowUsers {getpass.getuser()}
Subsystem sftp internal-sftp
LogLevel VERBOSE
""")
        (root / "config").write_text(f"""Host fixture
  HostName 127.0.0.1
  Port {port}
  IdentityFile {root}/client
  IdentitiesOnly yes
  UserKnownHostsFile {root}/known
""")
        (root / "ssh").write_text(
            f'#!/bin/sh\nif [ "$1" = "-MN" ] || [ "$1" = "-MNf" ]; then exec /usr/bin/ssh -F {root}/config "$@"; fi\nexec /usr/bin/ssh "$@"\n'
        )
        (root / "ssh").chmod(0o700)
        env = dict(
            os.environ,
            PATH=directory + ":" + os.environ["PATH"],
            REMOTE_CLI_DIR=str(root / "state"),
            TERM="xterm-256color",
        )

        def cli(*cmd):
            p = subprocess.run(
                ["remote-cli", *cmd], env=env, capture_output=True, text=True, timeout=20
            )
            assert not p.returncode, (p.stdout, p.stderr)
            return p.stdout

        def wait():
            for _ in range(20):
                if json.loads(cli("host", "status", "test", "--json"))["state"] == "online":
                    return
                time.sleep(0.2)
            raise AssertionError(cli("host", "ls"))

        log = root / "sshd.log"
        server = subprocess.Popen(["/usr/sbin/sshd", "-D", "-f", root / "sshd_config", "-E", log])
        try:
            time.sleep(0.25)
            assert server.poll() is None, log.read_text()
            cli("host", "add", "test", "--ssh", "fixture", "--access", "allow")
            wait()
            cli("session", "new", "test/logs")
            time.sleep(0.5)
            cli("exec", "test", "export Z=123")
            assert cli("exec", "test", "echo $Z").strip() == "123"
            assert cli("exec", "test/logs", "echo isolated").strip() == "isolated"
            cli("exec", "test/logs", "echo VISIBLE_CLI", "--label", "agent", "--json")
            assert "VISIBLE_CLI" in cli("snapshot", "test/logs")
            assert "VISIBLE_CLI" in json.loads(cli("logs", "test/logs", "--json"))["text"]
            assert "PRIVATE_CHANNEL" in cli(
                "run", "test", "echo PRIVATE_CHANNEL", "--label", "agent", "--json"
            )
            assert "PRIVATE_CHANNEL" not in cli("snapshot", "test")
            assert "PRIVATE_CHANNEL" not in cli("logs", "test", "--json")
            job = json.loads(
                cli("run", "test", "echo remote; echo warning >&2", "--json", "--background")
            )
            result = json.loads(cli("jobs", "wait", job["id"], "--json"))
            assert result["stdout"] == "remote\n" and result["stderr"] == "warning\n"
            messages = [
                {
                    "jsonrpc": "2.0",
                    "method": "initialize",
                    "id": 1,
                    "params": {"protocolVersion": "2025-06-18"},
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "id": 2,
                    "params": {
                        "name": "run",
                        "arguments": {"target": "test", "command": "echo from-mcp"},
                    },
                },
            ]
            mcp = subprocess.run(
                ["remote-cli", "mcp"],
                input="".join(json.dumps(m) + "\n" for m in messages),
                capture_output=True,
                text=True,
                check=True,
                env=env,
                timeout=15,
            )
            answer = json.loads(mcp.stdout.splitlines()[-1])["result"]
            assert json.loads(answer["content"][0]["text"])["stdout"] == "from-mcp\n"
            (root / "a").write_text("payload")
            cli("cp", str(root / "a"), f"test:{root}/b")
            cli("cp", f"test:{root}/b", str(root / "c"))
            assert (root / "c").read_text() == "payload"
            assert log.read_text().count("Accepted publickey") == 1
            cli("daemon", "stop")
            wait()
            assert "test/logs" in cli("ls", "--json")
            cli("host", "disconnect", "test")
            master, slave = pty.openpty()
            try:
                human = subprocess.run(
                    ["remote-cli", "host", "login", "test"],
                    env=env,
                    stdin=slave,
                    stderr=slave,
                    stdout=subprocess.PIPE,
                    timeout=10,
                )
                assert human.returncode == 0
            finally:
                os.close(master)
                os.close(slave)
            wait()
            assert cli("run", "test", "echo login").strip() == "login"
            if os.getenv("RCLI_TMUX") == "1":
                cli("host", "edit", "test", "--tmux")
                wait()
                time.sleep(0.6)
                assert "rcli_4_test_main" in cli("run", "test", "tmux ls")
                cli("host", "disconnect", "test")
                cli("host", "connect", "test")
                wait()
                assert "rcli_4_test_main" in cli("run", "test", "tmux ls")
                cli(
                    "run",
                    "test",
                    "tmux kill-session -t rcli_4_test_main; tmux kill-session -t rcli_4_test_logs",
                )
        except Exception:
            if log.exists():
                print(log.read_text()[-2400:])
            raise
        finally:
            server.terminate()
            server.wait(timeout=5)
            cli("daemon", "stop")
