import asyncio
import base64
import re
import time
import uuid

from .registry import Registry, channel, redact
from .utils import get_cm_socket_path


class Workspace(Registry):
    def __init__(self, *args):
        super().__init__(*args)
        self.lock = asyncio.Lock()

    def resolve(self, sid):
        return sid + "/main" if sid in self.hosts else sid

    def permit(self, h, write=False):
        access = self.hosts.get(h, {}).get("access", "deny")
        if access == "deny" or (write and access != "allow"):
            raise ValueError("Host access denied")

    def release(self, s, actor, confirmed=False):
        s.owner = None
        if confirmed and (
            s.ready
            or (
                s.session_id.startswith("s_")
                and s.command[0] == "ssh"
                and get_cm_socket_path(s.session_id).is_socket()
            )
            or s.command[0] != "ssh"
            or self.hosts.get(s.session_id.partition("/")[0], {}).get("tmux")
        ):
            s.unknown = False
        self.record(s.session_id, "control", "released", actor)

    def claim(self, s, key, actor):
        host, sep, _ = s.session_id.partition("/")
        if sep and not s.ready and not self.hosts.get(host, {}).get("tmux"):
            raise RuntimeError("Waiting for verified shell startup")
        if s.active_watcher or (s.owner and s.owner != key):
            raise RuntimeError("Session busy or controlled")
        if not s.owner:
            self.record(s.session_id, "control", "acquired", actor)
        s.owner = key

    def expire(self):
        for s in self.manager.sessions.values():
            for k, t in list(s.observers.items()):
                if time.monotonic() - t > 10:
                    del s.observers[k]
                    if s.owner == k:
                        self.release(s, "expired")

    def job_summary(self, j, source):
        result = {k: v for k, v in j.items() if k not in ("stdout", "stderr", "preview")}
        if source == "tui" and not self.hosts.get(j["host"], {}).get("private", True):
            result["preview"] = j.get("preview", "")
        return result

    async def execute(self, s, cmd, timeout, actor):
        ref = uuid.uuid4().hex
        start = time.monotonic()
        self.record(s.session_id, "exec", "started", actor, cmd, ref)
        status = "unknown"
        code = None
        activity = dict(
            actor=actor, status="running", preview="" if s.private else redact(cmd)[:256]
        )
        if s.get_info().control == "free" and s.status == "active":
            s.last_exec = activity
        try:
            result = await s.execute_command(cmd, timeout)
            code = result.exit_code
            status = "timeout" if result.timed_out else "failed" if code else "completed"
            return result.model_dump()
        except (RuntimeError, ValueError):
            status = "rejected" if s.status == "active" else "disconnected"
            raise
        finally:
            activity["status"] = status
            self.record(
                s.session_id, "exec", status, actor, cmd, ref, code, time.monotonic() - start
            )

    async def run_job(self, j, cmd, timeout, actor, endpoint, target):
        h = j["host"]
        proc = None
        start = time.monotonic()

        async def drain(stream, key):
            import codecs

            decoder = codecs.getincrementaldecoder("utf8")("replace")
            while True:
                data = await stream.read(8192)
                buf = j[key] + decoder.decode(data, final=not data)
                if len(buf) > 131072:
                    j["truncated"] = True
                j[key] = buf[-131072:]
                if not data:
                    return

        try:
            async with asyncio.timeout(timeout):
                proc = await asyncio.create_subprocess_exec(
                    "ssh",
                    *channel(get_cm_socket_path(endpoint)),
                    "-T",
                    target,
                    cmd,
                    stdin=-3,
                    stdout=-1,
                    stderr=-1,
                )
                await asyncio.gather(
                    drain(proc.stdout, "stdout"), drain(proc.stderr, "stderr"), proc.wait()
                )
                code = proc.returncode
                j.update(
                    exit_code=code,
                    status="unknown"
                    if code == 255 or code < 0
                    else "failed"
                    if code
                    else "completed",
                )
        except TimeoutError:
            j.update(status="timeout")
        except asyncio.CancelledError:
            j.update(status="cancelled")
        except Exception:
            j.update(status="failed")
        finally:
            j["duration"] = time.monotonic() - start
            self.record(h, "run", j["status"], actor, cmd, j["id"], j["exit_code"], j["duration"])
            if proc and proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.communicate()

    async def dispatch(self, d, source="cli"):
        op = d["op"]
        agent = source == "mcp"
        actor = source
        if label := d.get("label"):
            if not re.fullmatch(r"[\w.-]{1,32}", label):
                raise ValueError("Invalid actor label")
            actor += ":" + label
        sid = self.resolve(d.get("target", ""))
        h, _, name = sid.partition("/")
        if agent and op not in (
            "hosts",
            "sessions",
            "status",
            "exec",
            "run",
            "jobs",
            "job",
            "wait",
            "cancel",
            "logs",
            "snapshot",
        ):
            raise ValueError("Unsupported MCP operation")
        if op in ("hosts", "sessions", "jobs"):
            visible = {k for k, v in self.hosts.items() if not agent or v["access"] != "deny"}
            if op == "hosts":
                return [self.describe(k) for k in sorted(visible)]
            if op == "sessions":
                return [
                    s.model_dump(exclude={"command"})
                    for s in self.manager.list_sessions()
                    if not agent or s.session_id.partition("/")[0] in visible
                ]
            return [
                self.job_summary(j, source)
                for j, _ in self.jobs.values()
                if not agent or j["host"] in visible
            ]
        if op in ("job", "wait", "cancel"):
            j, t = self.jobs[d["id"]]
            if agent:
                self.permit(j["host"], op == "cancel")
            if op == "cancel" and not t.done() and not t.cancelling():
                self.record(j["host"], "cancel", "requested", actor, ref=j["id"])
                t.cancel()
            if op != "job":
                await asyncio.shield(t)
            if agent:
                if j["id"] not in self.jobs:
                    raise ValueError("Expired job")
                self.permit(j["host"])
            if source == "tui" and op == "job":
                # Bound each repaint independently of the CLI result retention limit.
                tails = {k: j[k][-4096:] for k in ("stdout", "stderr")}
                return dict(
                    **self.job_summary(j, source),
                    **tails,
                    tail_only=any(len(j[k]) > 4096 for k in tails),
                )
            return {k: v for k, v in j.items() if k != "preview"}
        if agent:
            self.permit(h, op in ("run", "exec"))
        if op == "login":
            async with self.lock:
                return await self.login(h, d.get("key"))
        if op == "status":
            return self.describe(h)
        if op == "audit":
            return self.audit(d)
        if op in ("add", "edit", "enable", "disable", "connect", "disconnect", "remove"):
            async with self.lock:
                policy_only = op == "edit" and all(
                    d.get(k) is None for k in ("ssh", "private", "hooks", "tmux", "enabled")
                )
                if (
                    not policy_only
                    and op != "add"
                    and any(
                        k.startswith(h + "/") and (s.owner or s.active_watcher)
                        for k, s in self.manager.sessions.items()
                    )
                ):
                    raise RuntimeError("Active controller or exec, release first")
                result = await self.change(op, d["target"], d)
                self.record(h, "host", op, actor)
                return result
        if op == "new":
            return self.spawn(h, name)
        if op in ("run", "exec"):
            if (
                not isinstance(d.get("command"), str)
                or not d["command"].strip()
                or "\x00" in d["command"]
                or not 0 < d.get("timeout", 30) <= 86400
            ):
                raise ValueError("Supply a command and timeout up to 86400 seconds")
        if op == "run":
            if name and name != "main":
                raise ValueError("Use a host alias for run")
            if self.state.get(h) != "online":
                self.record(h, "run", "rejected", actor, d["command"], uuid.uuid4().hex)
                raise RuntimeError("Host offline")
            if len(self.jobs) >= 64:
                finished = next((k for k, (_, t) in self.jobs.items() if t.done()), None)
                if not finished:
                    raise RuntimeError("Job limit reached")
                del self.jobs[finished]
            ref = uuid.uuid4().hex
            cmd = d["command"]
            self.record(h, "run", "started", actor, cmd, ref)
            j = dict(
                id=ref,
                host=h,
                actor=actor,
                started_at=time.time(),
                status="running",
                stdout="",
                stderr="",
                exit_code=None,
                truncated=False,
            )
            if not self.hosts[h]["private"]:
                j["preview"] = redact(cmd)[:160]
            task = asyncio.create_task(
                self.run_job(
                    j, cmd, d.get("timeout", 30), actor, self.socket_key(h), self.hosts[h]["ssh"]
                )
            )
            self.jobs[ref] = (j, task)
            await asyncio.sleep(0)
            if not d.get("background"):
                await asyncio.shield(task)
            if agent:
                if ref not in self.jobs:
                    raise ValueError("Expired job")
                self.permit(h)
            return {k: v for k, v in j.items() if k != "preview"}
        s = self.manager.get_session(sid)
        if not s:
            if op == "exec":
                self.record(sid, "exec", "rejected", actor, d["command"], uuid.uuid4().hex)
            raise ValueError("Session unavailable")
        if op == "exec":
            result = await self.execute(s, d["command"], d.get("timeout", 30), actor)
            if agent:
                self.permit(h)
            return result
        if op == "snapshot":
            return dict(snapshot=s.screen.snapshot())
        if op == "logs":
            if s.private:
                raise ValueError("History disabled")
            return events(s, d)
        if op == "transfer":
            if s.status != "active":
                raise ValueError("Session inactive")
            self.record(sid, "transfer", "requested", actor)
            if s.command[0] == "ssh":
                key = self.socket_key(h) if "/" in sid else sid
                if not get_cm_socket_path(key).is_socket():
                    raise RuntimeError("No SSH master")
                return dict(
                    key=key, target=self.hosts[h]["ssh"] if h in self.hosts else "localhost"
                )
            if s.command[0] in ("/bin/sh", "/bin/bash", "/bin/zsh"):
                return dict(local=True)
            raise ValueError("Unsupported transport")
        if source != "tui":
            raise ValueError("Interactive control requires the human TUI")
        key = d["key"]
        if not re.fullmatch("[a-f0-9]{32}", key):
            raise ValueError("Invalid observer")
        if d.get("epoch", s.epoch) != s.epoch and op != "frame":
            raise RuntimeError("Session replaced")
        if op == "leave":
            s.observers.pop(key, None)
            if s.owner == key:
                self.release(s, actor)
            return True
        if len(s.observers) >= 64 and key not in s.observers:
            raise RuntimeError("Observer limit")
        s.observers[key] = time.monotonic()
        if op == "take" and s.status != "active":
            raise ValueError("Session inactive")
        if op == "take":
            self.claim(s, key, actor)
        if op == "release" and s.owner == key:
            self.release(s, actor, d.get("confirmed") is True)
        if op == "input":
            if key != s.owner:
                raise RuntimeError("Take control first")
            s.unknown = True
            s.write_input(d["text"].encode())
        if op == "frame":
            if key == s.owner and d.get("size"):
                rows, cols = d["size"]
                if 1 <= rows <= 300 and 1 <= cols <= 600 and (rows, cols) != (s.rows, s.cols):
                    s.resize(rows, cols)
            info = s.get_info().model_dump()
            revision = [s.epoch, s.seq, s.rows, s.cols]
            return dict(
                info=info,
                activity=getattr(s, "last_exec", None),
                mine=s.owner == key,
                revision=revision,
                screen=render(s.screen.screen) if d.get("revision") != revision else None,
            )
        return True


def events(s, d):
    cursor = d.get("cursor")
    first = s.events[0][0] if s.events else 1
    epoch, _, num = (cursor or f"{s.epoch}:0").partition(":")
    pos = int(num)
    rotated = epoch != s.epoch or pos < first - 1 or pos > s.seq
    data = b"".join(
        b for i, t, b in s.events if (rotated or i > pos) and t >= (d.get("since") or 0)
    )
    return dict(
        cursor=f"{s.epoch}:{s.seq}",
        rotated=rotated,
        bytes=base64.b64encode(data).decode(),
        text=data.decode(errors="replace"),
    )


def render(screen):
    lines = []
    for y in range(screen.lines):
        row = []
        for x in range(screen.columns):
            c = screen.buffer[y][x]
            style = (
                c.fg,
                c.bg,
                c.bold,
                c.reverse
                ^ (not screen.cursor.hidden and screen.cursor.x == x and screen.cursor.y == y),
            )
            if row and row[-1][1] == style:
                row[-1][0] += c.data
            else:
                row.append([c.data, style])
        lines.append(row)
    return lines
