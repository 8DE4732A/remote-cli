"""Textual client. The daemon owns the screen and sends revisioned replacements."""

import asyncio
import json
import uuid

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


class Dashboard(App):
    AUTO_FOCUS = None
    TITLE = "remote-cli  •  Workspaces"
    CSS = """
    #rail {width: 30; background: $panel; padding: 1;}
    #pane {border: round $accent; padding: 0 1;}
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
        self.targets = [s["session_id"] for s in sessions] + [
            h["host"]
            for h in hosts
            if h["host"] + "/main" not in [s["session_id"] for s in sessions]
        ]
        if self.target not in self.targets:
            await self.leave()
            self.target = next(iter(self.targets), "")
        rail = Text("MACHINES\n", style="bold cyan")
        for h in hosts:
            rail.append(
                f"{'›' if h['host'] == self.target else ' '} {h['host']}  {h['state']}\n",
                "green" if h["state"] == "online" else "yellow",
            )
        rail.append("\nSESSIONS\n", "bold cyan")
        for s in sessions:
            sid = s["session_id"]
            rail.append(
                f"{'›' if sid == self.target else ' '} {sid} {s['control'] if s['status'] == 'active' else 'exited'}\n",
                "bold reverse" if sid == self.target else "white",
            )
        rail.append("\nF5  Audit\nF6  Jobs\n↑↓  Switch\nPgUp/Dn  Scroll", "dim")
        self.query_one("#list", Static).update(rail)
        if self.target in self.targets:
            index = self.targets.index(self.target)
            row = (
                len(hosts) + 3 + index
                if index < len(sessions)
                else 1 + next((i for i, h in enumerate(hosts) if h["host"] == self.target), 0)
            )
            sidebar = self.query_one("#rail")
            if row < sidebar.scroll_y or row >= sidebar.scroll_y + sidebar.content_size.height:
                sidebar.scroll_to(y=max(0, row - 3), animate=False)
        pane = self.query_one("#pane")
        line = self.query_one("#line", Static)
        display = self.query_one("#display", Static)
        if self.mode != "terminal":
            if self.mode == "history":
                display.update((await self.rpc("logs", target=self.target))["text"])
            else:
                data = await self.rpc(self.mode, **self.filters)
                if self.detail is not None and data:
                    item = data[self.detail % len(data)]
                    if self.mode == "jobs":
                        item = await self.rpc("job", id=item["id"])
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
            line.update("Observe  •  ↑↓ switch")
            return
        frame = await self.control(
            "frame",
            revision=self.rev,
            size=[max(1, pane.content_size.height - 1), max(1, pane.content_size.width - 1)],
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
            if self.mode == "terminal" and self.target in self.targets:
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
