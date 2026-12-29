"""Private host inventory, connection supervision and audit store."""

import asyncio
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path

from .session import Session
from .utils import get_cm_socket_path


def alias(name):
    if not re.fullmatch("[a-zA-Z][a-zA-Z0-9_-]{0,31}", name) or name.startswith("s_"):
        raise ValueError("Invalid alias (letters, digits, _ and -, reserved prefix s_)")
    return name


def channel(path):
    # Ignore client config on secondary channels. If mux disappears, fail locally.
    return [
        "-F",
        "/dev/null",
        "-o",
        f"ControlPath={path}",
        "-o",
        "ControlMaster=no",
        "-o",
        "ProxyCommand=/usr/bin/false",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
    ]


def master(h, target):
    return [
        "ssh",
        "-MN",
        "-S",
        str(get_cm_socket_path(h)),
        "-o",
        "ControlPersist=no",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ClearAllForwardings=yes",
        "-o",
        "PermitLocalCommand=no",
        "-o",
        "ForkAfterAuthentication=no",
        "-o",
        "RemoteCommand=none",
        target,
    ]


def redact(cmd):
    if re.search(
        r"(?i)token|pass(word|wd)?|secret|authorization|credential|key|://[^ ]+@|cookie|bearer|gh[pousr]_|github_pat_|sk-|--?p\b|--user(?:=|\s)|(?:^|\s)-u\s*\S+:\S+|(?:^|\s)-p\S+|^ ",
        cmd,
    ):
        return "[hidden]"
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", cmd[:1024])


class Registry:
    def __init__(self, manager, db):
        self.manager = manager
        self.db = sqlite3.connect(db, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
    CREATE TABLE IF NOT EXISTS profiles(host PRIMARY KEY, settings);
    CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL,actor TEXT,host TEXT,session TEXT,kind TEXT,status TEXT,command TEXT,ref TEXT,exit_code INTEGER,duration REAL);
    """)
        if isinstance(db, Path):
            db.chmod(0o600)
        self.hosts = {r[0]: json.loads(r[1]) for r in self.db.execute("select * from profiles")}
        self.state = {}
        self.tasks = {}
        self.interactive = {}
        self.endpoints = {}
        self.pending = {}
        self.jobs = {}
        for h in self.hosts:
            self.schedule(h)
        for row in self.db.execute(
            "select * from audit where status='started' and ref not in (select ref from audit where status!='started' and ref is not null)"
        ).fetchall():
            self.record(row["session"], row["kind"], "unknown", row["actor"], ref=row["ref"])

    def record(self, sid, kind, status, actor="daemon", cmd="", ref=None, code=None, duration=None):
        h = sid.split("/")[0]
        text = "" if self.hosts.get(h, {}).get("private") else redact(cmd)
        row = self.db.execute(
            "insert into audit values(NULL,?,?,?,?,?,?,?,?,?,?)",
            (time.time(), actor, h, sid, kind, status, text, ref, code, duration),
        )
        if row.lastrowid % 100 == 1:
            self.db.execute(
                "delete from audit where id<=? or ts<?",
                (row.lastrowid - 10000, time.time() - 30 * 86400),
            )

    def audit(self, d):
        sql = "select * from audit where 1"
        args = []
        for k, op in dict(
            id="=", host="=", status="=", actor="=", since=">=", until="<=", search=" like "
        ).items():
            if d.get(k) is not None:
                sql += " and " + dict(since="ts", until="ts", search="command").get(k, k) + op + "?"
                args.append("%" + d[k] + "%" if k == "search" else d[k])
        return [dict(r) for r in self.db.execute(sql + " order by id desc limit 200", args)]

    def describe(self, h):
        if h not in self.hosts:
            raise ValueError("Unknown host")
        return dict(host=h, state=self.state[h], **self.hosts[h])

    def schedule(self, h):
        if self.hosts[h]["enabled"]:
            self.state[h] = "connecting"
            self.tasks[h] = asyncio.create_task(self.supervise(h))
        else:
            self.state[h] = "disabled"

    async def change(self, op, h, d):
        alias(h)
        if op == "add" and len(self.hosts) >= 64:
            raise ValueError("Host limit reached")
        if (op == "add") == (h in self.hosts):
            raise ValueError("Host already exists" if op == "add" else "Unknown host")
        old = self.hosts.get(
            h,
            dict(
                enabled=True, access="deny", private=False, tmux=False, hooks=False, names=["main"]
            ),
        )
        profile = {
            **old,
            **{
                k: d[k]
                for k in ("ssh", "access", "enabled", "private", "tmux", "hooks")
                if d.get(k) is not None
            },
        }
        if not re.fullmatch(
            r"(?:[a-zA-Z0-9_][\w.-]*@)?[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,200}", profile.get("ssh", "")
        ) or profile["access"] not in ("deny", "read", "allow"):
            raise ValueError("Expected SSH config name or user@host and access deny/read/allow")
        if op in ("connect", "enable") and self.state.get(h) in ("online", "connecting"):
            return self.describe(h)
        if op in ("disable", "disconnect", "enable", "connect"):
            profile["enabled"] = op in ("enable", "connect")
        if old.get("ssh") != profile["ssh"] and op == "edit":
            profile["access"] = "deny"
            profile["names"] = ["main"]
        restart = op != "edit" or any(
            old.get(k) != profile[k] for k in ("ssh", "private", "enabled", "hooks", "tmux")
        )
        if restart and any(j["host"] == h and not t.done() for j, t in self.jobs.values()):
            raise RuntimeError("Job active. Wait or cancel it explicitly first")
        if restart:
            self.pending.pop(h, None)
            self.state[h] = "offline"
        if restart and h in self.tasks:
            task = self.tasks.pop(h)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if op == "remove" or profile["ssh"] != old.get("ssh"):
            for ref, (j, _t) in list(self.jobs.items()):
                if j["host"] == h:
                    del self.jobs[ref]
        if op == "remove":
            self.db.execute("delete from profiles where host=?", (h,))
            self.hosts.pop(h)
            self.state.pop(h, None)
            return dict(removed=h)
        self.hosts[h] = profile
        self.save(h)
        if restart:
            self.schedule(h)
        return self.describe(h)

    def save(self, h):
        self.db.execute(
            "insert or replace into profiles values(?,?)", (h, json.dumps(self.hosts[h]))
        )

    def transition(self, h, state):
        self.state[h] = state
        self.record(h, "connection", state)

    def socket_key(self, h):
        return self.interactive.get(h, self.endpoints.get(h, h))

    async def login(self, h, key=None):
        if h not in self.hosts or self.hosts[h]["enabled"]:
            raise ValueError("Disconnect the configured host before interactive login")
        if not key:
            key = "login_" + uuid.uuid4().hex[:16]
            self.pending[h] = key
            self.record(h, "auth", "started", "human", ref=key)
            return {"key": key, "ssh": self.hosts[h]["ssh"]}
        if self.pending.get(h) != key:
            raise ValueError("Stale interactive login")
        self.pending.pop(h)
        if not await self.check(h, key):
            self.record(h, "auth", "failed", "human", ref=key)
            raise ValueError("Could not verify interactive SSH connection")
        self.record(h, "auth", "completed", "human", ref=key)
        self.hosts[h]["enabled"] = True
        self.save(h)
        self.interactive[h] = key
        self.tasks[h] = asyncio.create_task(self.monitor(h, key))
        self.transition(h, "online")
        await asyncio.sleep(0)
        return self.describe(h)

    async def monitor(self, h, key):
        try:
            for name in self.hosts[h]["names"]:
                self.spawn(h, name)
            while await self.check(h, key):
                await asyncio.sleep(3)
        except OSError:
            # Lost mux or local transport failure. Resume supervised batch retries.
            pass
        finally:
            self.interactive.pop(h, None)
            self.transition(h, "offline")
            for sid in list(self.manager.sessions):
                if sid.startswith(h + "/"):
                    self.manager.close_session(sid)
            try:
                p = await asyncio.create_subprocess_exec(
                    "ssh",
                    *channel(get_cm_socket_path(key)),
                    "-O",
                    "exit",
                    self.hosts[h]["ssh"],
                    stdin=-3,
                    stdout=-3,
                    stderr=-3,
                )
                await asyncio.wait_for(p.wait(), 3)
            except (OSError, TimeoutError):
                pass
        await self.supervise(h)

    async def supervise(self, h):
        delay = 1
        while True:
            key = "cm_" + uuid.uuid4().hex[:16]
            self.endpoints[h] = key
            path = get_cm_socket_path(key)
            proc = None
            try:
                self.transition(h, "connecting")
                # A previous orphan may still own this endpoint. Never unlink a live master.
                if path.exists():
                    if await self.check(h):
                        raise RuntimeError("existing master")
                    path.unlink(missing_ok=True)
                proc = await asyncio.create_subprocess_exec(
                    *master(key, self.hosts[h]["ssh"]),
                    stdin=-3,
                    stdout=-3,
                    stderr=-1,
                    env={**os.environ, "SSH_ASKPASS_REQUIRE": "never"},
                )
                for _ in range(300):
                    if proc.returncode is not None:
                        break
                    if path.exists() and await self.check(h):
                        self.transition(h, "online")
                        delay = 1
                        for name in self.hosts[h]["names"]:
                            self.spawn(h, name)
                        break
                    await asyncio.sleep(0.1)
                if self.state[h] != "online" and proc.returncode is None:
                    proc.terminate()
                reason = b""
                while chunk := await proc.stderr.read(4096):
                    reason = (reason + chunk)[-8192:]
                await proc.wait()
                self.transition(
                    h,
                    "needs_auth"
                    if re.search(
                        b"denied|host key|identification has changed|authentication", reason, re.I
                    )
                    else "offline",
                )
            except (RuntimeError, OSError):
                self.transition(h, "offline")
            finally:
                for sid in list(self.manager.sessions):
                    if sid.startswith(h + "/"):
                        self.manager.close_session(sid)
                if proc and proc.returncode is None:
                    try:
                        proc.terminate()
                        await asyncio.wait_for(proc.wait(), 2)
                    except TimeoutError:
                        proc.kill()
                        await proc.wait()
                    except ProcessLookupError:
                        pass
            await asyncio.sleep(delay)
            delay = min(60, delay * 2)

    async def check(self, h, key=None):
        p = await asyncio.create_subprocess_exec(
            "ssh",
            *channel(get_cm_socket_path(key or self.socket_key(h))),
            "-O",
            "check",
            self.hosts[h]["ssh"],
            stdin=-3,
            stdout=-3,
            stderr=-3,
        )
        try:
            return await asyncio.wait_for(p.wait(), 2) == 0
        except TimeoutError:
            return False
        finally:
            if p.returncode is None:
                try:
                    p.kill()
                except ProcessLookupError:
                    pass
                await p.wait()

    def spawn(self, h, name):
        alias(name)
        p = self.hosts[h]
        if len(p["names"]) >= 16 and name not in p["names"]:
            raise ValueError("Session limit reached")
        sid = h + "/" + name
        if self.state[h] != "online":
            raise RuntimeError("Host is not online")
        previous = self.manager.get_session(sid)
        if previous and previous.status == "active":
            raise ValueError("Session already active")
        token = uuid.uuid4().hex
        remote = (
            f"exec env HISTFILE=/dev/null PROMPT_COMMAND='unset PROMPT_COMMAND; echo RCLI_{token}' "
            "bash --noprofile --norc -i"
        )
        if p["tmux"]:
            remote = f"exec tmux new-session -A -s rcli_{len(h)}_{h}_{name}"
        s = Session(
            sid,
            sid,
            ["ssh", *channel(get_cm_socket_path(self.socket_key(h))), "-tt", p["ssh"], remote],
        )
        s.private = p["private"]
        pending = b""

        def parse(data):
            nonlocal pending
            pending = (pending + data)[-16384:]
            if s.ready is None and not p["tmux"] and b"RCLI_" + token.encode() in pending:
                s.ready = True
                s.unknown = False
            while m := re.search(
                rb"\033]777;rcli;([0-9]{1,3});([A-Za-z0-9+/=]{0,8192})\007", pending
            ):
                pending = pending[m.end() :]
                if p["hooks"] and not s.active_watcher:
                    import base64

                    try:
                        cmd = base64.b64decode(m[2], validate=True).decode()
                    except ValueError:
                        continue
                    if "__REMOTE_CLI_" not in cmd:
                        self.record(
                            sid,
                            "hook",
                            "failed" if int(m[1]) else "completed",
                            "shell",
                            cmd,
                            ref=uuid.uuid4().hex,
                            code=int(m[1]),
                        )

        s.hook = parse
        s.start()
        self.manager.sessions[sid] = s
        if name not in p["names"]:
            p["names"].append(name)
            self.save(h)
        return s.get_info().model_dump()
