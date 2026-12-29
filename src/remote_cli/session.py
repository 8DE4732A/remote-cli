"""Session management, PTY allocation, and I/O multiplexing."""

import asyncio
import datetime
import fcntl
import os
import pty
import re
import struct
import termios
import uuid

from .protocol import ExecResult, SessionInfo
from .screen import RingBuffer, VirtualScreen
from .utils import generate_session_id, strip_ansi


class ExecWatcher:
    """Tracks command execution via unique sentinels in output stream."""

    def __init__(self, sentinel_id: str, raw_command: str):
        self.sentinel_id = sentinel_id
        self.raw_command = raw_command
        self.start_marker = f"__REMOTE_CLI_START_{sentinel_id}__"
        self.end_marker_prefix = f"__REMOTE_CLI_END_{sentinel_id}_"
        self.end_marker_regex = re.compile(rf"{re.escape(self.end_marker_prefix)}(\d{{1,3}})__")
        self.future: asyncio.Future[ExecResult] = asyncio.get_event_loop().create_future()
        self.buffer = ""
        self.truncated = False
        import codecs

        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.start_seen = False
        self.start_time = asyncio.get_event_loop().time()

    def feed(self, text: str) -> None:
        if self.future.done():
            return
        self.buffer += text

        if not self.start_seen:
            _, sep, tail = self.buffer.partition(self.start_marker)
            if not sep:
                self.buffer = self.buffer[-128:]
                return
            self.start_seen = True
            self.buffer = tail
        if len(self.buffer) > 131072:
            self.truncated = True
            self.buffer = self.buffer[-131072:]
        match = self.end_marker_regex.search(self.buffer)
        if match:
            exit_code = int(match.group(1))
            output = self.buffer[: match.start()]
            # Clean output: strip ANSI codes, normalize CRLF to LF, and strip leading/trailing newlines
            clean_output = strip_ansi(output).replace("\r\n", "\n").replace("\r", "\n").strip("\n")
            duration = asyncio.get_event_loop().time() - self.start_time
            result = ExecResult(
                session_id="",
                command=self.raw_command,
                exit_code=exit_code,
                output=clean_output,
                duration=round(duration, 3),
                truncated=self.truncated,
                timed_out=False,
            )
            self.future.set_result(result)


class Session:
    """Represents a single interactive PTY session."""

    def __init__(
        self,
        session_id: str,
        name: str,
        command: list[str],
        rows: int = 24,
        cols: int = 80,
    ):
        self.session_id = session_id
        self.name = name or session_id
        self.command = command
        self.rows = rows
        self.cols = cols
        self.created_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self.status = "active"
        self.exit_code: int | None = None

        self.master_fd: int | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.screen = VirtualScreen(cols=cols, rows=rows)
        self.buffer = RingBuffer()
        from collections import deque

        self.events = deque(maxlen=512)
        self.seq = 0
        self.epoch = uuid.uuid4().hex[:12]
        self.owner = None
        self.resize_keys = {}
        # A shell running a script or -c command is not a verified interactive prompt.
        self.unknown = os.path.basename(command[0]) not in ("sh", "bash", "zsh", "dash") or any(
            arg not in ("-i", "--noprofile", "--norc") for arg in command[1:]
        )
        self.observers = {}
        self.hook = None
        self.private = False
        self.ready = None

        self.attached_writers: set[asyncio.StreamWriter] = set()
        self.active_watcher: ExecWatcher | None = None
        self.exec_lock = asyncio.Lock()
        self.loop = asyncio.get_event_loop()

    def start(self) -> None:
        """Allocates PTY and spawns subprocess."""
        master_fd, slave_fd = pty.openpty()
        self.master_fd = master_fd

        # Set window size on PTY
        self._set_pty_size(master_fd, self.rows, self.cols)

        # Set non-blocking master
        flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
        fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

        import subprocess

        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                start_new_session=True,
                close_fds=True,
            )
        except Exception:
            os.close(master_fd)
            self.master_fd = None
            raise
        finally:
            os.close(slave_fd)

        # Add reader to event loop
        self.loop.add_reader(self.master_fd, self._on_pty_readable)

    def _set_pty_size(self, fd: int, rows: int, cols: int) -> None:
        try:
            winsize = struct.pack("HHHH", rows, cols, 0, 0)
            fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
        except Exception:
            pass

    def resize(self, rows: int, cols: int) -> None:
        """Resizes the PTY and virtual screen."""
        self.rows = rows
        self.cols = cols
        self.screen.resize(rows, cols)
        if self.master_fd is not None:
            self._set_pty_size(self.master_fd, rows, cols)

    def _handle_output_data(self, data: bytes) -> None:
        """Processes output bytes received from PTY."""
        self.screen.feed(data)
        import time

        self.seq += 1
        if not self.private:
            self.events.append((self.seq, time.time(), data))
            self.buffer.append(data)
        if self.hook:
            self.hook(data)

        if self.active_watcher:
            text = self.active_watcher.decoder.decode(data)
            self.active_watcher.feed(text)

        dead_writers = set()
        for writer in self.attached_writers:
            try:
                if writer.transport.get_write_buffer_size() > 262144:
                    writer.transport.abort()
                    dead_writers.add(writer)
                else:
                    writer.write(data)
            except Exception:
                dead_writers.add(writer)

        for writer in dead_writers:
            self.attached_writers.discard(writer)

    def _on_pty_readable(self) -> None:
        """Callback invoked when PTY master has output to read."""
        if self.master_fd is None:
            return

        try:
            data = os.read(self.master_fd, 4096)
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            data = b""

        if not data:
            self._on_process_exit()
            return

        self._handle_output_data(data)

    def _on_process_exit(self) -> None:
        """Handles PTY close and subprocess termination."""
        if self.master_fd is not None:
            try:
                self.loop.remove_reader(self.master_fd)
                os.close(self.master_fd)
            except Exception:
                pass
            self.master_fd = None

        self.status = "exited"
        if hasattr(self, "_proc") and self._proc:
            try:
                self._proc.poll()
                self.exit_code = self._proc.returncode
            except Exception:
                pass

        # Notify attached writers
        for writer in list(self.attached_writers):
            try:
                writer.close()
            except Exception:
                pass
        self.attached_writers.clear()

        # Fail any waiting exec
        if self.active_watcher and not self.active_watcher.future.done():
            self.active_watcher.future.set_exception(
                RuntimeError(f"Session {self.session_id} exited with code {self.exit_code}")
            )

    def write_input(self, data: bytes) -> None:
        """Writes raw input bytes to the PTY with non-blocking flow control and echo draining."""
        if self.master_fd is None or self.status != "active":
            raise RuntimeError(f"Session {self.session_id} is not active")
        if os.write(self.master_fd, data) != len(data):
            self.unknown = True
            raise RuntimeError("Partial input, shell state unknown")

    def attach_client(self, writer: asyncio.StreamWriter) -> None:
        """Registers a client stream for live output broadcast."""
        if len(self.attached_writers) >= 32:
            raise RuntimeError("Too many attachments")
        self.attached_writers.add(writer)

    def detach_client(self, writer: asyncio.StreamWriter) -> None:
        """Unregisters a client stream."""
        self.attached_writers.discard(writer)

    async def execute_command(self, command: str, timeout: float = 30.0) -> ExecResult:
        """Executes a command and waits for completion sentinel."""
        if self.active_watcher:
            raise RuntimeError(
                f"{self.session_id} is busy. Wait for the current command and check its result."
            )
        if self.owner:
            raise RuntimeError(
                f"{self.session_id} is controlled. Ask the operator to release input when safe."
            )
        if self.unknown:
            raise RuntimeError(
                f"{self.session_id} control=unknown. Human recovery only: select this session in the TUI, "
                "press F2 to take control, verify an idle shell prompt with an empty input line, "
                "then press Shift+F2 to confirm and release. If unsure, leave it unknown. Do not replay uncertain commands."
            )
        async with self.exec_lock:
            if self.master_fd is None or self.status != "active":
                raise RuntimeError(f"Session {self.session_id} is not active")

            sentinel_id = uuid.uuid4().hex[:12]
            watcher = ExecWatcher(sentinel_id, command)
            self.active_watcher = watcher

            import shlex

            payload = (
                f" printf '\\n%s\\n' {watcher.start_marker[:10]}''{watcher.start_marker[10:]}; "
                f"eval {shlex.quote(command)}; printf '\\n%s%d__\\n' {watcher.end_marker_prefix} \"$?\"\n"
            ).encode()
            try:
                if len(payload) > 3500 or re.search(r"[\x00-\x1f\x7f]", command):
                    raise ValueError("Use run for long or multiline commands")
                self.unknown = True
                self.write_input(payload)
                result = await asyncio.wait_for(watcher.future, timeout=timeout)
                self.unknown = False
                result.session_id = self.session_id
                return result
            except TimeoutError:
                # Capture partial output
                partial_output = strip_ansi(watcher.buffer).strip("\r\n")
                duration = self.loop.time() - watcher.start_time
                return ExecResult(
                    session_id=self.session_id,
                    command=command,
                    exit_code=None,
                    output=partial_output,
                    duration=round(duration, 3),
                    timed_out=True,
                )
            finally:
                self.active_watcher = None

    def close(self) -> None:
        """Terminates the session and kills process."""
        if hasattr(self, "_proc") and self._proc:
            try:
                self._proc.terminate()
                if self._proc.poll() is None:
                    self._proc.kill()
            except Exception:
                pass
        self._on_process_exit()

    def get_info(self) -> SessionInfo:
        return SessionInfo(
            session_id=self.session_id,
            name=self.name,
            command=[
                v
                for v in self.command
                if v == "ssh" or v == "ControlMaster=auto" or v.startswith("ControlPath=")
            ]
            if self.command[0] == "ssh" and self.session_id.startswith("s_")
            else self.command[:1],
            created_at=self.created_at,
            status=self.status,
            exit_code=self.exit_code,
            control="busy"
            if self.active_watcher
            else "controlled"
            if self.owner
            else "unknown"
            if self.unknown
            else "free",
            attached_clients=len(self.attached_writers) + len(self.observers),
            rows=self.rows,
            cols=self.cols,
        )


class SessionManager:
    """Manages all active sessions."""

    def __init__(self):
        self.sessions: dict[str, Session] = {}

    def create_session(
        self,
        command: list[str],
        name: str | None = None,
        rows: int = 24,
        cols: int = 80,
    ) -> Session:
        session_id = generate_session_id()
        session_name = name or f"session-{session_id}"

        # If command starts with ssh, automatically configure ControlMaster
        final_command = list(command)
        if final_command and final_command[0] == "ssh":
            from .utils import get_cm_socket_path

            cm_sock = get_cm_socket_path(session_id)
            has_cm = any("ControlPath" in str(arg) for arg in final_command)
            if not has_cm:
                cm_options = [
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    f"ControlPath={cm_sock}",
                    "-o",
                    "ControlPersist=no",
                ]
                final_command = [final_command[0]] + cm_options + final_command[1:]

        session = Session(
            session_id=session_id,
            name=session_name,
            command=final_command,
            rows=rows,
            cols=cols,
        )
        session.start()
        self.sessions[session_id] = session
        return session

    def get_session(self, session_id: str) -> Session | None:
        return self.sessions.get(session_id)

    def list_sessions(self) -> list[SessionInfo]:
        # Cleanup exited sessions older than threshold if needed or return all
        return [session.get_info() for session in self.sessions.values()]

    def close_session(self, session_id: str) -> bool:
        session = self.sessions.get(session_id)
        if session:
            session.close()
            del self.sessions[session_id]
            return True
        return False
