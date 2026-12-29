import json
import sys

import typer

from .client import Client
from .daemon import ensure_daemon_running

machine = typer.Typer(help="Configure persistent OpenSSH hosts.")
audit = typer.Typer(help="Search the local audit database.")
jobs = typer.Typer(help="Inspect daemon-owned SSH jobs.")
flag = typer.Option(False, "--json")


def call(op, as_json, **kwargs):
    ensure_daemon_running()
    try:
        result = Client().work(op, **kwargs)
    except RuntimeError as e:
        print(
            json.dumps(dict(error=str(e))) if as_json else str(e),
            file=sys.stdout if as_json else sys.stderr,
        )
        raise typer.Exit(1) from None
    if as_json:
        print(json.dumps(result))
    elif op in ("run", "wait", "job") and result["status"] != "running":
        print(result["stdout"], end="")
        print(result["stderr"], end="", file=sys.stderr)
        print(f"[{result['id']} {result['status']}]", file=sys.stderr)
    else:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    if op in ("run", "wait") and result["status"] not in ("running", "completed"):
        raise typer.Exit(124 if result["status"] == "timeout" else result["exit_code"] or 1)


@machine.command("add")
def add(
    host: str,
    ssh: str = typer.Option(...),
    access: str = "deny",
    enabled: bool = True,
    tmux: bool = False,
    private: bool = False,
    hooks: bool = False,
    json_output: bool = flag,
):
    call(
        "add",
        json_output,
        target=host,
        ssh=ssh,
        access=access,
        enabled=enabled,
        tmux=tmux,
        private=private,
        hooks=hooks,
    )


@machine.command("edit")
def edit(
    host: str,
    ssh: str | None = None,
    access: str | None = None,
    tmux: bool | None = None,
    private: bool | None = None,
    hooks: bool | None = None,
    json_output: bool = flag,
):
    call(
        "edit",
        json_output,
        target=host,
        ssh=ssh,
        access=access,
        tmux=tmux,
        private=private,
        hooks=hooks,
    )


@machine.command("ls")
@machine.command("list")
def hosts(json_output: bool = flag):
    call("hosts", json_output)


def host_command(op):
    @machine.command(op)
    def change(host: str, json_output: bool = flag):
        call(op, json_output, target=host)


for verb in ("remove", "enable", "disable", "connect", "disconnect", "status"):
    host_command(verb)


@jobs.command("list")
@jobs.command("ls")
def listing(json_output: bool = flag):
    call("jobs", json_output)


def job_command(op):
    @jobs.command(op)
    def action(job_id: str, json_output: bool = flag):
        call("job" if op == "status" else op, json_output, id=job_id)


for verb in ("status", "wait", "cancel"):
    job_command(verb)


@audit.command("list")
def history(
    host: str | None = None,
    actor: str | None = None,
    status: str | None = None,
    since: float | None = None,
    until: float | None = None,
    search: str | None = None,
    json_output: bool = flag,
):
    call(
        "audit",
        json_output,
        host=host,
        actor=actor,
        status=status,
        since=since,
        until=until,
        search=search,
    )


@audit.command("show")
def show(event_id: int, json_output: bool = flag):
    call("audit", json_output, id=event_id)


def register(app, session, daemon):
    app.add_typer(machine, name="host")
    app.add_typer(jobs, name="jobs")
    app.add_typer(audit, name="audit")
    app.add_typer(daemon, name="service")

    @app.callback()
    def entry(ctx: typer.Context):
        if ctx.invoked_subcommand is None:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                print(ctx.get_help())
            else:
                tui()

    @app.command()
    def tui():
        from .tui import Dashboard

        ensure_daemon_running()
        Dashboard().run()

    @session.command("new")
    def new(target: str, json_output: bool = flag):
        call("new", json_output, target=target)

    @app.command("run")
    def run(
        host: str,
        command: str,
        background: bool = False,
        timeout: float = typer.Option(30, min=0.01),
        label: str | None = None,
        json_output: bool = flag,
    ):
        call(
            "run",
            json_output,
            target=host,
            command=command,
            background=background,
            timeout=timeout,
            label=label,
        )

    @app.command("mcp")
    def mcp():
        from .mcp import serve

        ensure_daemon_running()
        serve()


@machine.command("login")
def login(host: str):
    """Authenticate in the foreground using OpenSSH, on a disconnected host."""
    import subprocess

    from .registry import channel, master
    from .utils import get_cm_socket_path

    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise typer.BadParameter("A human terminal is required")
    ensure_daemon_running()
    client = Client()
    try:
        info = client.work("login", target=host)
        key = info["key"]
        args = master(key, info["ssh"])
        args[1] = "-MNf"
        args[args.index("ForkAfterAuthentication=no")] = "ForkAfterAuthentication=yes"
        args[args.index("BatchMode=yes")] = "BatchMode=no"
        args[args.index("StrictHostKeyChecking=yes")] = "StrictHostKeyChecking=ask"
        if subprocess.run(args).returncode:
            client.work("login", target=host, key=key)
            raise typer.Exit(1)
        try:
            print(json.dumps(client.work("login", target=host, key=key)))
        except RuntimeError:
            subprocess.run(["ssh", *channel(get_cm_socket_path(key)), "-O", "exit", info["ssh"]])
            raise
    except RuntimeError as e:
        raise typer.BadParameter(str(e)) from None
