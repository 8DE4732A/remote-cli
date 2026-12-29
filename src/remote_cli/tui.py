"""Textual client. The daemon owns the screen and sends revisioned replacements."""

import asyncio
import json
import re
import uuid
from datetime import datetime

from rich.style import Style
from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Footer, Header, Input, Static

from .client import Client


def color(value):
    if value == "default":
        return None
    if len(value) == 6 and all(c in "0123456789abcdef" for c in value):
        return "#" + value
    return value.replace("bright", "bright_").replace("brown", "yellow")


def paint(lines):
    text = Text(no_wrap=True)
    for row in lines:
        for data, (fg, bg, bold, reverse) in row:
            text.append(data, Style(color=color(fg), bgcolor=color(bg), bold=bold, reverse=reverse))
        text.append("\n")
    return text


def job_text(job):
    """Render untrusted streams literally. Never feed these bytes to a PTY."""
    title = Text(
        f"{job['host']}  •  {job['status']}  •  {job.get('actor', 'unknown')}\n", style="bold cyan"
    )
    title.append(
        f"{job['id']}   exit {job.get('exit_code') if job.get('exit_code') is not None else '—'}\n",
        "dim",
    )
    title.append(job.get("preview") or "[private]", "bold")
    if job.get("truncated") or job.get("tail_only"):
        title.append("\nShowing output tails only", "yellow")
    for stream, style in (("stdout", "bold green"), ("stderr", "bold yellow")):
        title.append(f"\n\n{stream.upper()}\n", style)
        value = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", job[stream].replace("\r", "\n"))
        title.append(value or "—", "white")
    return title


class Dashboard(App):
    AUTO_FOCUS = None
    TITLE = "remote-cli  •  Workspaces"
    CSS = """
    #rail {width: 30; background: $panel; padding: 1;}
    #pane {border: round $accent; padding: 0 1;}
    #activity {height: auto; max-height: 2; padding: 0 1; color: $accent;}
    #line {height: 1; background: $primary; padding: 0 1;}
    Input {display: none;}
    """
    BINDINGS = [
        ("f2", "control", "Control / release"),
        ("f3", "new", "New"),
        ("f4", "close", "Close"),
        ("f5", "audit", "Audit"),
        ("f6", "jobs", "Jobs"),
        ("f7", "history", "History"),
        ("f8", "terminal", "Terminal"),
        ("f10", "quit", "Detach"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal():
            with VerticalScroll(id="rail"):
                yield Static(id="list", markup=False)
            with VerticalScroll(id="pane"):
                yield Static(id="display", markup=False)
        yield Static(id="activity", markup=False)
        yield Static(id="line", markup=False)
        yield Input()
        yield Footer()

    async def on_mount(self):
        self.client = Client()
        self.token = uuid.uuid4().hex
        self.target = ""
        self.mode = "terminal"
        self.mine = False
        self.rev = None
        self.filters = {}
        self.targets = []
        self.job_ids = []
        self.job_id = None
        self.last_job_view = None
        self.detail = None
        await self.poll()
        self.set_interval(0.2, self.poll)

    async def rpc(self, op, **kw):
        return await asyncio.to_thread(self.client.work, op, source="tui", **kw)

    async def control(self, op, **kw):
        return await self.rpc(
            op,
            target=self.target,
            key=self.token,
            **({"epoch": self.rev[0]} if self.rev else {}),
            **kw,
        )

    async def leave(self):
        if self.target:
            try:
                await self.control("leave")
            except (RuntimeError, OSError):
                pass
        self.mine = False
        self.rev = None

    async def on_unmount(self):
        if hasattr(self, "target"):
            await self.leave()

    async def poll(self):
        try:
            await self.draw_workspace()
        except (RuntimeError, OSError, ValueError) as exc:
            self.mine = False
            self.query_one("#line", Static).update(str(exc))

    async def draw_workspace(self):
        hosts = await self.rpc("hosts")
        sessions = await self.rpc("sessions")
        jobs = list(reversed(await self.rpc("jobs")))
        if not self.query("#list"):
            return
        self.job_ids = [j["id"] for j in jobs]
        self.targets = [s["session_id"] for s in sessions] + [
            h["host"]
            for h in hosts
            if h["host"] + "/main" not in [s["session_id"] for s in sessions]
        ]
        if self.target not in self.targets:
            await self.leave()
            self.target = next(iter(self.targets), "")
        rail = Text("MACHINES\n", style="bold cyan")
        rows = {}
        current_host = self.target.partition("/")[0]
        for h in hosts:
            rows[h["host"]] = rail.plain.count("\n")
            rail.append(
                f"{'›' if h['host'] == current_host else ' '} {h['host']}  {h['state']}\n",
                "green" if h["state"] == "online" else "yellow",
            )
            recent = [j for j in jobs if j["host"] == h["host"]]
            if recent:
                running = [j for j in recent if j["status"] == "running"]
                focus = (running or recent)[0]
                summary = f" F6 {len(running)}/{len(recent)} running"
                if not running:
                    summary += f" • {focus['status']}"
                rail.append(
                    summary + "\n",
                    "yellow" if running else "dim",
                )
                preview = Text(
                    f" {focus.get('actor', 'cli')} $ {focus.get('preview') or '[private]'}"
                )
                preview.truncate(26, overflow="ellipsis")
                rail.append_text(preview)
                rail.append("\n")
        rail.append("\nSESSIONS\n", "bold cyan")
        for s in sessions:
            sid = s["session_id"]
            rows[sid] = rail.plain.count("\n")
            rail.append(
                f"{'›' if sid == self.target else ' '} {sid} {s['control'] if s['status'] == 'active' else 'exited'}\n",
                "bold reverse" if sid == self.target else "white",
            )
        rail.append("\nF5  Audit\nF6  Jobs\n↑↓  Switch\nPgUp/Dn  Scroll", "dim")
        self.query_one("#list", Static).update(rail)
        if self.target in self.targets:
            row = rows[self.target]
            sidebar = self.query_one("#rail")
            if row < sidebar.scroll_y or row >= sidebar.scroll_y + sidebar.content_size.height:
                sidebar.scroll_to(y=max(0, row - 3), animate=False)
        pane = self.query_one("#pane")
        line = self.query_one("#line", Static)
        display = self.query_one("#display", Static)
        activity = self.query_one("#activity", Static)
        if self.mode != "terminal":
            activity.update("")
            if self.mode == "jobs":
                line.update("F6 Jobs   ↑↓ select   PgUp/Dn scroll   F8 terminal")
                if not jobs:
                    self.job_id = None
                    self.last_job_view = None
                    display.update(
                        "No isolated jobs yet. Shared exec appears in the terminal and F5 Audit."
                    )
                    return
                if self.job_id is None:
                    local = [j for j in jobs if j["host"] == current_host] or jobs
                    self.job_id = next(
                        (j["id"] for j in local if j["status"] == "running"), local[0]["id"]
                    )
                if self.job_id not in self.job_ids:
                    display.update("Job expired. Press ↑ or ↓ to choose a retained job.")
                    self.last_job_view = None
                    return
                index = self.job_ids.index(self.job_id)
                job = await self.rpc("job", id=self.job_id)
                if (index, len(jobs), job) != self.last_job_view:
                    content = Text(f"ISOLATED JOB   {index + 1}/{len(jobs)}   ", "bold")
                    if "started_at" in job:
                        content.append(
                            datetime.fromtimestamp(job["started_at"]).strftime("%H:%M:%S"), "dim"
                        )
                    content.append("\n")
                    content.append_text(job_text(job))
                    display.update(content)
                    self.last_job_view = (index, len(jobs), dict(job))
                return
            if self.mode == "history":
                display.update((await self.rpc("logs", target=self.target))["text"])
            else:
                data = await self.rpc(self.mode, **self.filters)
                if self.detail is not None and data:
                    item = data[self.detail % len(data)]
                    display.update(json.dumps(item, indent=2, ensure_ascii=False))
                else:
                    display.update(
                        "\n".join(
                            "  ".join(
                                str(r.get(k, ""))
                                for k in ("id", "host", "actor", "kind", "status", "command")
                            )
                            for r in data
                        )
                        or "No events"
                    )
            line.update(self.mode + "  ↑↓ detail   / filter   F8 return")
            return
        if self.target not in [s["session_id"] for s in sessions]:
            display.update(
                "Select a session or use F3 to create one.\n\nremote-cli host add vps --ssh my-vps"
            )
            activity.update("")
            line.update("Observe  •  ↑↓ switch")
            return
        frame = await self.control(
            "frame",
            revision=self.rev,
            size=[max(1, pane.content_size.height - 1), max(1, pane.content_size.width - 1)],
        )
        shared = frame.get("activity")
        activity.update(
            f"exec • {shared['actor']} • {shared['status']}  $ {shared['preview'] or '[private]'}"
            if shared
            else ""
        )
        self.rev = frame["revision"]
        self.mine = frame["mine"]
        info = frame["info"]
        line.update(
            f"{self.target}  {'INPUT' if self.mine else 'OBSERVE'}  {info['control']}  •  {info['attached_clients']} attached  •  F2 control   Shift+F2 confirm idle & release"
        )
        if frame["screen"] is not None:
            display.update(paint(frame["screen"]))

    async def action_control(self):
        if self.mode != "terminal" or not self.rev:
            return
        try:
            await self.control("release" if self.mine else "take")
        except RuntimeError as e:
            self.notify(str(e))
        await self.poll()

    def prompt_for(self, kind, hint):
        box = self.query_one(Input)
        self.prompt_kind = kind
        box.placeholder = hint
        box.value = ""
        box.display = True
        box.focus()

    def action_new(self):
        self.prompt_for("new", "host/session")

    def action_close(self):
        self.prompt_for("close", f"Type {self.target} to close")

    async def on_input_submitted(self, event):
        value = event.value
        event.input.display = False
        self.set_focus(None)
        try:
            if self.prompt_kind == "filter":
                self.filters = json.loads(value or "{}")
                if not isinstance(self.filters, dict) or self.filters.keys() - {
                    "host",
                    "status",
                    "actor",
                    "since",
                    "until",
                    "search",
                }:
                    self.filters = {}
                    raise ValueError("Invalid filter")
            elif self.prompt_kind == "new":
                await self.rpc("new", target=value)
                await self.leave()
                self.target = value
                self.mode = "terminal"
            elif value == self.target and value:
                if self.mine:
                    raise ValueError("Release control first")
                if not await asyncio.to_thread(self.client.close_session, value):
                    raise ValueError("Busy or unavailable")
            await self.poll()
        except (RuntimeError, ValueError) as e:
            self.notify(str(e))

    async def switch(self, mode):
        await self.leave()
        self.mode = mode
        self.job_id = None
        self.last_job_view = None
        self.query_one("#pane").scroll_home(animate=False)
        self.detail = None
        self.filters = {}
        await self.poll()

    async def action_terminal(self):
        await self.switch("terminal")

    async def action_audit(self):
        await self.switch("audit")

    async def action_jobs(self):
        await self.switch("jobs")

    async def action_history(self):
        await self.switch("history")

    async def on_paste(self, event):
        if self.mine and not self.query_one(Input).display:
            if len(event.text.encode()) > 2048 or any(c in event.text for c in "\r\n\033"):
                self.notify("Only single-line pastes up to 2048 bytes are supported")
                return
            try:
                await self.control("input", text=event.text)
            except RuntimeError as e:
                self.notify(str(e))

    async def on_key(self, event):
        key = event.key
        if self.query_one(Input).display:
            if key == "escape":
                self.query_one(Input).display = False
                self.set_focus(None)
            return
        if self.mine:
            if key == "shift+f2":
                try:
                    await self.control("release", confirmed=True)
                except RuntimeError as e:
                    self.notify(str(e))
                await self.poll()
                return
            seq = {
                "enter": "\r",
                "tab": "\t",
                "escape": "\x1b",
                "backspace": "\x7f",
                "up": "\x1b[A",
                "down": "\x1b[B",
                "left": "\x1b[D",
                "right": "\x1b[C",
                "delete": "\x1b[3~",
                "home": "\x1b[H",
                "end": "\x1b[F",
            }.get(key, event.character)
            if key.startswith("ctrl+") and len(key) == 6:
                seq = chr(ord(key[-1]) & 31)
            if seq:
                try:
                    await self.control("input", text=seq)
                except RuntimeError as e:
                    self.notify(str(e))
        elif key in ("up", "down"):
            step = 1 if key == "down" else -1
            if self.mode == "jobs" and self.job_ids:
                i = self.job_ids.index(self.job_id) + step if self.job_id in self.job_ids else 0
                self.job_id = self.job_ids[i % len(self.job_ids)]
                self.query_one("#pane").scroll_home(animate=False)
            elif self.mode == "terminal" and self.target in self.targets:
                await self.leave()
                self.target = self.targets[
                    (self.targets.index(self.target) + step) % len(self.targets)
                ]
            else:
                self.detail = 0 if self.detail is None else self.detail + step
            await self.poll()
        elif key == "slash" and self.mode == "audit":
            self.prompt_for("filter", '{"host":"vps","actor":"cli","status":"failed","since":0}')
        elif key in ("pageup", "pagedown"):
            pane = self.query_one("#pane")
            (pane.scroll_page_up if key == "pageup" else pane.scroll_page_down)()
