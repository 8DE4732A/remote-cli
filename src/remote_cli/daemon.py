"""Background daemon server for remote-cli."""

import asyncio
import json
import logging
import os
import signal
import sys
import time
import uuid
from pathlib import Path

from .protocol import ActionType, Request, Response
from .session import SessionManager
from .utils import get_log_path, get_pid_path, get_socket_path
from .workspace import Workspace

logger = logging.getLogger("remote_cli.daemon")


class DaemonServer:
    """Unix Domain Socket server managing sessions."""

    def __init__(self, socket_path: Path | None = None):
        self.production = socket_path is None
        self.socket_path = socket_path or get_socket_path()
        self.session_manager = SessionManager()
        self.server: asyncio.Server | None = None
        self.running = False
        self.clients = 0

    async def handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            self.clients += 1
            if self.clients > 128:
                return
            line = await asyncio.wait_for(reader.readline(), 10)
            if not line:
                return

            req_data = json.loads(line.decode("utf-8"))
            req = Request.model_validate(req_data)

            self.work.expire()
            req.session_id = self.work.resolve(req.session_id or "")
            if req.action == ActionType.ATTACH:
                await self._handle_attach(req, reader, writer)
                return

            response = await self._dispatch_request(req)
            resp_bytes = (response.model_dump_json() + "\n").encode("utf-8")
            writer.write(resp_bytes)
            await asyncio.wait_for(writer.drain(), 5)
        except Exception as e:
            logger.debug("Rejected request: %s", type(e).__name__)
            err_resp = Response(
                success=False,
                error=str(e)
                if type(e) in (ValueError, RuntimeError)
                else "Invalid request or unavailable resource",
            )
            try:
                writer.write((err_resp.model_dump_json() + "\n").encode("utf-8"))
                await asyncio.wait_for(writer.drain(), 5)
            except Exception:
                pass
        finally:
            self.clients -= 1
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 3)
            except Exception:
                writer.transport.abort()

    async def _handle_attach(
        self, req: Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        session = self.session_manager.get_session(req.session_id or "")
        if not session or session.status != "active":
            resp = Response(
                success=False,
                error=f"Session {req.session_id} not found or not active",
            )
            writer.write((resp.model_dump_json() + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), 5)
            return

        # Send OK acknowledgment
        resize_key = uuid.uuid4().hex
        resp = Response(
            success=True, message="ATTACH_STREAM_START", data={"resize_key": resize_key}
        )
        writer.write((resp.model_dump_json() + "\n").encode("utf-8"))
        await writer.drain()

        # If client passed initial window size, apply it
        if not session.owner and not session.active_watcher and req.rows and req.cols:
            session.resize(req.rows, req.cols)

        # Attach writer to session
        writer.write(session.screen.snapshot().replace("\n", "\r\n").encode())
        session.attach_client(writer)
        session.resize_keys[writer] = resize_key
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                try:
                    self.work.claim(session, writer, "attach")
                except RuntimeError:
                    writer.write(b"\r\n[busy: input rejected]\r\n")
                    continue
                session.unknown = True
                session.write_input(data)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            pass
        except Exception as e:
            logger.debug(f"Attach stream read exception: {e}")
        finally:
            session.resize_keys.pop(writer, None)
            session.detach_client(writer)
            if session.owner == writer:
                self.work.release(session, "attach")

    async def _dispatch_request(self, req: Request) -> Response:
        if req.action == ActionType.WORK:
            if req.name not in ("cli", "tui", "mcp"):
                raise ValueError("Invalid source")
            if req.extra["op"] == "stop" and req.name == "cli" and self.production:
                asyncio.get_running_loop().call_later(0.05, os.kill, os.getpid(), signal.SIGTERM)
                return Response(success=True)
            return Response(success=True, data=await self.work.dispatch(req.extra, req.name))
        if req.action == ActionType.PING:
            return Response(success=True, message="pong")

        elif req.action == ActionType.CREATE_SESSION:
            if len(self.session_manager.sessions) >= 128:
                raise RuntimeError("Session limit reached")
            command = req.command or ["/bin/bash"]
            rows = req.rows or 24
            cols = req.cols or 80
            session = self.session_manager.create_session(
                command=command,
                name=req.name,
                rows=rows,
                cols=cols,
            )
            return Response(
                success=True,
                message=f"Session {session.session_id} created",
                data=session.get_info().model_dump(),
            )

        elif req.action == ActionType.LIST_SESSIONS:
            sessions = [s.model_dump() for s in self.session_manager.list_sessions()]
            return Response(success=True, data=sessions)

        elif req.action == ActionType.GET_SESSION:
            session = self.session_manager.get_session(req.session_id or "")
            if not session:
                return Response(success=False, error="Session not found")
            return Response(success=True, data=session.get_info().model_dump())

        elif req.action == ActionType.CLOSE_SESSION:
            s = self.session_manager.get_session(req.session_id)
            if not s:
                return Response(success=False, error="Session not found")
            if s.owner or s.active_watcher:
                raise RuntimeError("Busy or controlled")
            h, _, name = req.session_id.partition("/")
            if h in self.work.hosts and name in self.work.hosts[h]["names"]:
                self.work.hosts[h]["names"].remove(name)
                self.work.save(h)
            closed = self.session_manager.close_session(req.session_id or "")
            if not closed:
                return Response(success=False, error="Session not found")
            return Response(success=True, message=f"Session {req.session_id} closed")

        elif req.action == ActionType.EXEC_COMMAND:
            session = self.session_manager.get_session(req.session_id or "")
            if not session:
                return Response(success=False, error="Session not found")
            if not req.command_str:
                return Response(success=False, error="No command provided to exec")
            result = await self.work.execute(session, req.command_str, req.timeout, "cli")
            return Response(success=True, data=result)

        elif req.action == ActionType.SEND_INPUT:
            session = self.session_manager.get_session(req.session_id or "")
            if not session:
                return Response(success=False, error="Session not found")

            payload = b""
            if req.ctrl_c:
                payload = b"\x03"
            elif req.ctrl_d:
                payload = b"\x04"
            elif req.text is not None:
                text = req.text
                if not req.no_newline:
                    text += "\n"
                payload = text.encode("utf-8")

            if session.owner or session.active_watcher or session.unknown:
                raise RuntimeError("Busy or unknown")
            session.unknown = True
            self.work.record(session.session_id, "input", "raw", "cli")
            session.write_input(payload)
            return Response(success=True, message="Input sent")

        elif req.action == ActionType.SNAPSHOT:
            session = self.session_manager.get_session(req.session_id or "")
            if not session:
                return Response(success=False, error="Session not found")
            text = session.screen.snapshot(clean=req.clean)
            return Response(success=True, data={"snapshot": text})

        elif req.action == ActionType.LOGS:
            session = self.session_manager.get_session(req.session_id or "")
            if not session:
                return Response(success=False, error="Session not found")
            if session.private:
                raise RuntimeError("History disabled")
            lines = session.buffer.get_lines(req.lines or 100)
            return Response(success=True, data={"lines": lines})

        elif req.action == ActionType.RESIZE:
            session = self.session_manager.get_session(req.session_id or "")
            if not session:
                return Response(success=False, error="Session not found")
            key = req.extra.get("resize_key")
            mine = key and key == session.resize_keys.get(session.owner)
            if (
                session.active_watcher
                or (session.owner and not mine)
                or (key and key not in session.resize_keys.values())
            ):
                return Response(
                    success=False, error="Resize refused for busy or controlled session"
                )
            if req.rows and req.cols:
                session.resize(req.rows, req.cols)
            return Response(success=True, message="Resized")

        return Response(success=False, error=f"Unknown action: {req.action}")

    async def start(self) -> None:
        """Starts the Unix Domain Socket server."""
        self.work = Workspace(
            self.session_manager,
            self.socket_path.parent / "workspace.db" if self.production else ":memory:",
        )
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except Exception:
                pass

        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.server = await asyncio.start_unix_server(
            self.handle_client, path=str(self.socket_path)
        )
        self.socket_path.chmod(0o600)
        self.running = True

        # Write PID file
        pid_path = get_pid_path()
        if self.production:
            pid_path.write_text(str(os.getpid()))

        logger.info(f"remote-cli daemon started at {self.socket_path} (pid: {os.getpid()})")
        async with self.server:
            await self.server.serve_forever()


def run_daemon() -> None:
    """Entry point for daemon process."""
    import fcntl

    os.umask(0o077)
    lock = get_pid_path().with_suffix(".lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    log_file = get_log_path()
    logging.basicConfig(
        filename=str(log_file),
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    server = DaemonServer()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def handle_signal():
        for task in asyncio.all_tasks(loop):
            task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, handle_signal)

    try:
        loop.run_until_complete(server.start())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        for session in list(server.session_manager.sessions.values()):
            session.close()
        loop.run_until_complete(asyncio.gather(*asyncio.all_tasks(loop), return_exceptions=True))
        loop.close()
        pid_path = get_pid_path()
        if pid_path.exists():
            pid_path.unlink()
        sock_path = get_socket_path()
        if sock_path.exists():
            sock_path.unlink()


def ensure_daemon_running() -> None:
    """Checks if daemon is running; if not, spawns it in the background."""
    from .client import Client

    client = Client()
    if client.ping():
        return

    import subprocess

    cmd = [sys.executable, "-m", "remote_cli.daemon"]
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )

    # Wait for daemon to become ready
    for _ in range(30):
        time.sleep(0.1)
        if client.ping():
            return

    raise RuntimeError("Failed to start background remote-cli daemon")


def stop_daemon() -> bool:
    """Stops the running daemon process."""
    from .client import Client

    c = Client()
    if not c.ping():
        return False
    c.work("stop")
    for _ in range(50):
        time.sleep(0.1)
        if not get_socket_path().exists():
            return True
    return False


if __name__ == "__main__":
    run_daemon()
