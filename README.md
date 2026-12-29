# remote-cli

Use `remote-cli` directly in your local terminal. The [remote-cli Skill](skills/remote-cli/SKILL.md) teaches an agent to use the same commands, stable host aliases and named sessions. The local daemon manages OpenSSH connections and PTY shells through a private Unix socket. No MCP registration, remote agent or exposed network port is needed.

## Install this development branch

Use Python 3.12+, a recent OpenSSH client (9+ for SFTP-based scp), and Linux or macOS. WSL with Linux Python and OpenSSH is an option. Native Windows lacks the required POSIX PTY interfaces. Managed shells need Bash on the destination. Isolated commands need only the destination's command shell.

```sh
git clone -b feature/persistent-ssh-workspaces https://github.com/8DE4732A/remote-cli
cd remote-cli
uv sync --locked
source .venv/bin/activate
remote-cli --help
```

Alternatively, unzip the corresponding GitHub Actions artifact and run `uv tool install ./remote_cli-*.whl` in a directory containing one wheel. Git tags determine package versions. These development builds cover the 0.2–0.4 feature plan without cutting a release.

Before upgrading, finish running work and stop the **old** daemon with the old executable. Review the owner and contents of ~/.remote-cli before running `chmod 700 ~/.remote-cli` if the old directory was public. Start the new daemon and register hosts. Old random IDs cannot be recovered after shutdown. Keep the previous wheel and a private backup of workspace.db taken while stopped if rollback matters. No SSH files are migrated or rewritten by the registry.

## Local CLI and Skill

From a checkout in WSL, use Linux Python, uv and OpenSSH in the same distribution as your agent. Run these commands from the repository root. You can skip virtual environment activation when using uv.

```sh
uv run remote-cli --help
uv run remote-cli host ls --json
uv run remote-cli session list --json
```

With the installed executable, use `remote-cli host ls --json`. Discovery starts the daemon on demand and can reconnect enabled hosts. To use the Skill, point your local agent at [skills/remote-cli/SKILL.md](skills/remote-cli/SKILL.md) and give it access to the same CLI, OS account and REMOTE_CLI_DIR. This carries owner authority. Only authorize the specific hosts and operations you intend. Leave host permissions unchanged for CLI use.

## First session

Use a dedicated trusted SSH configuration. An existing ~/.ssh/config entry might be

```sshconfig
Host my-vps
    HostName vps.example.org
    User operator
    ProxyJump gateway
```

Check the expected host fingerprint through a trusted channel. Confirm first use manually with OpenSSH, including jump hosts. Load keys into the SSH agent before daemon startup. The daemon inherits its SSH_AUTH_SOCK. Restart after changing agent sockets when it is safe to lose live shells.

```sh
remote-cli host add vps --ssh my-vps
remote-cli host ls --json
remote-cli host status vps
remote-cli ls --json
remote-cli snapshot vps
# Verify online, active, free and a clean idle shell before exec
remote-cli exec vps 'df -h' --label agent --json
remote-cli session new vps/logs
# Repeat the session and prompt checks for vps/logs
remote-cli ls --json
remote-cli snapshot vps/logs
remote-cli exec vps/logs 'pwd'
remote-cli snapshot vps/logs
remote-cli logs vps/logs --since 1700000000 --json
remote-cli
```

Bare invocation shows help outside an interactive terminal. Use `remote-cli tui` to launch explicitly. Configuring an enabled host initiates a real connection. For an offline check use `remote-cli host add pi --ssh lab-pi --no-enabled`. Names begin with an ASCII letter and contain up to 32 letters, digits, hyphens or underscores. The s_ prefix is reserved. Put ports, IPv6 addresses, key locations and jump rules in OpenSSH configuration. Never put secrets in aliases, commands, labels or SSH options.

### Lifecycle and authentication

- Use `host edit vps --ssh other-alias`, `host enable vps`, `host disable vps`, `host connect vps`, `host disconnect vps` and `host remove vps`. Disconnect persists as disabled. Connect enables automatic reconnect. Removing a profile leaves prior audit records. Retargeting resets MCP access and session names. Transport, privacy, tmux and hook changes reopen connections and discard ordinary PTYs. Finish jobs first.
- Background masters use strict host-key checking, batch authentication, a 10-second connection timeout, keepalives every 15 seconds with three misses and retry delays from 1 to 60 seconds. States include connecting, online, offline, needs_auth and disabled. Authentication classification depends on OpenSSH diagnostics. The online state means the mux check passed. Shell startup is separate.
- For password, MFA or explicit host-key verification use `remote-cli host disconnect vps` followed by `remote-cli host login vps` at a human terminal. OpenSSH prompts there. A successful login starts a monitored master and enables the host. OpenSSH may update known_hosts on confirmation. After loss, background retries use batch mode. No credentials are stored by remote-cli. Never ask an agent to answer prompts.
- Each connection generation has a private control socket. Secondary channels use that socket with a failing proxy command and no user config. A vanished master cannot silently trigger another network connection. The master trusts your OpenSSH configuration, including any local helpers and jump hosts. Keep it private. Forwarded agents and configured port forwards are disabled for managed masters.
- `remote-cli service start|status|stop` and `remote-cli daemon start|status|stop` operate on the same daemon. Client operations start it on demand. A file lock arbitrates startup. The default directory is ~/.remote-cli, mode 0700, with a 0600 Unix socket and SQLite file. Use the same short, absolute, private REMOTE_CLI_DIR in all clients. There is no HTTP listener.
- Closing a dashboard, agent or client leaves sessions and jobs running. Daemon restart restores profiles, configured session names, settings and audit only. Ordinary shells, working directories, logs, job output and process handles are lost. No commands are replayed. A forced kill can leave an orphaned SSH process. Check the specific connection before cleanup.

### Terminal controls

| Keys | Action |
| --- | --- |
| ↑ / ↓ | Switch sessions while observing, browse details in Audit or Jobs |
| F2 | Take exclusive input or release it, leaving edited shell state unknown |
| Shift+F2 | As controller, confirm a visible idle shell prompt with an empty input line and release for shared exec |
| F3 / F4 | Enter host/name to create, or type the exact selected ID to close |
| F5 / F6 | Audit / Jobs. In Audit use / and enter a JSON filter |
| F7 / F8 | Recent history / live terminal |
| Page Up / Page Down | Scroll while observing |
| F10 | Detach |

Example audit filter `{"host":"vps","actor":"cli","status":"failed","since":1700000000}`. The dashboard polls every 200 ms and fetches a fresh colored screen only on revision changes. A generation, sequence and size identify each frame. Observers never queue unbounded frames. A stale observer expires after ten seconds on subsequent activity. Only the dashboard controller resizes its shell. Function keys may require Fn. pyte handles common ANSI, colors and UTF-8, with limits on advanced graphics, mouse support, complex graphemes and full-screen programs. Use `remote-cli attach vps/logs` for a raw stream. First input claims control, Ctrl+] detaches. An attach starts with a plain screen copy. Slow readers over 256 KiB may be disconnected. Terminal contents and escape sequences come from the remote system. Only attach to trusted terminals.

`logs --json` returns text, base64 bytes, cursor and rotated. Pass the exact cursor to `remote-cli logs vps/logs --cursor 'GENERATION:SEQUENCE' --json`. Preserve split UTF-8 using the bytes field. On rotation, fetch a new snapshot and continue from the returned cursor. The incremental window holds up to 512 chunks. Plain `logs -n 100` uses up to 5 MiB of memory per shell. All times in CLI filters are Unix seconds.

### Execution and jobs

**Use shared `exec` by default for ordinary authorized commands.** To watch an agent from WSL, open `uv run remote-cli` in one terminal, select vps/main and stay in observe mode. In the same WSL distribution and checkout, have the agent use the local CLI.

```sh
uv run remote-cli host status vps --json
uv run remote-cli session list --json
uv run remote-cli snapshot vps
# Only when online, active, free and visibly idle
uv run remote-cli exec vps 'df -h' --label agent --json
```

The command and output appear in vps/main. To watch vps/logs, select it and use that exact target for snapshot and exec. Stop on authentication, a busy or controlled shell, an unknown state or an unclear prompt. Never force input, silently switch to run or replay uncertain work.

Choose `run` explicitly for isolated, parallel or long background tasks. Even synchronous run uses an independent channel. If a command appears in F5 Audit but the terminal stays unchanged, check the event kind. For run, open F6 Jobs for stdout and stderr.

The terminal shows the latest shared exec preview and status. Each host in the sidebar shows running and retained job counts plus a preview of the newest running job or most recent result. Jobs never write into the terminal or change its owner. F6 opens the current host's running or latest job when available, including synchronous runs. Use ↑/↓ to select a job across hosts. The selection stays on that job as others arrive. F8 returns to the session in observe mode. As with Audit, opening Jobs releases input control.

Jobs shows the last 4096 characters of each stream. Use `remote-cli jobs status JOB_ID --json` for the larger retained result. Previews apply audit redaction and disappear for private profiles. Actual terminal and job output can still contain sensitive text. Restart the daemon after upgrading when it is safe to lose ordinary sessions and job results.

```sh
remote-cli exec vps 'cd /tmp' --json
remote-cli exec vps 'pwd' --label operator --json
remote-cli run vps 'df -h' --timeout 45 --json
remote-cli run vps 'sleep 3; uname -a' --background --json
remote-cli jobs list --json
remote-cli jobs status JOB_ID --json
remote-cli jobs wait JOB_ID --json
remote-cli jobs cancel JOB_ID --json
```

Shared exec preserves shell state, mixes PTY stdout and stderr, requires an idle shell and uses per-command markers. Managed Bash starts without startup files and with HISTFILE=/dev/null. Use short one-line commands (wrapped payload ≤3500 bytes). Interactive programs, changed shell options or prompt hooks can prevent completion. Timeout exits 124 with unknown shell state. Inspect the session before confirming idle. Never retry a mutating command based only on a timeout or lost reply.

Run opens an independent SSH channel without a PTY or stdin. It captures stdout and stderr separately and works during interactive control. Each stream and shared capture keeps a tail of 131072 characters. Inspect truncated and status. Exit 255 may be a transport failure. Background job IDs belong to the daemon, which holds up to 64 jobs, evicting finished jobs first. Cancellation or timeout closes the local channel. Remote processes may continue. Check remote state before retrying. The server's MaxSessions may limit channels before the local caps of 64 hosts and 16 named sessions per host.

### Recover a session marked unknown

An interrupted or timed-out command may still be running. Even a late completion marker cannot confirm that the shell is ready for more input. You can recover the original session without another successful exec or a replacement shell.

1. In the TUI select the affected session, for example `macmini/main`.
2. Press **F2** to take control.
3. Verify a normal idle shell prompt with an empty input line. If a program, password prompt or unfinished command is visible, or you are unsure, leave it unknown.
4. Only after verifying idle, press **Shift+F2** to confirm and release. Plain F2 releases without confirmation.
5. Check `remote-cli session list --json` for `control=free` and inspect the earlier command's effects. Never automatically retry uncertain work.

This is a human decision. The CLI and MCP tools do not offer an idle override. A process with unrestricted access to the owner's local socket can impersonate a client, so these controls are for coordination within a trusted account.

### Remote persistence

Use `remote-cli host add gateway --ssh gateway --tmux` or `host edit gateway --tmux` only when tmux is installed on the destination. This runs tmux new-session -A with a deterministic name such as rcli_7_gateway_main. The tmux server can retain programs across network or daemon loss. Reattachment may resume an editor or prompt. Confirm an idle shell manually before shared exec. Closing a local session forgets its name and detaches the remote client. Recreate the same name to reconnect. Remote logout policies, reboot, tmux exit or server cleanup can destroy state. No software is installed remotely.

### Legacy commands and transfers

```sh
remote-cli ssh user@host
remote-cli session create -d -- /bin/sh
remote-cli session list
remote-cli ls
remote-cli attach s_12345678
remote-cli exec s_12345678 'pwd'
remote-cli send s_12345678 'echo hello'
remote-cli cp ./file vps:/tmp/file
remote-cli upload vps ./file /tmp/file
remote-cli download vps /tmp/file ./copy
remote-cli session close vps/logs
```

Ad hoc SSH starts under human control. After successful login use the dashboard to confirm the idle shell. Unverified SSH and arbitrary processes reject automated exec. Raw send leaves state unknown. File transfer uses scp over the existing master or direct local copying for recognized local shells. Use trusted remote directories, simple paths and explicit filenames. Local links, traversal and remote shell metacharacters are rejected. Downloads stage locally. Existing files can be overwritten. Remote symlink resolution follows the server's SFTP implementation. Archive extraction rejects links, special entries and path traversal.

## Audit and privacy

```sh
remote-cli audit list --host vps --actor cli --status failed --since 1700000000 --json
remote-cli audit list --search uname --json
remote-cli audit show 12 --json
remote-cli host edit vps --private
```

SQLite tracks event time, source, host, session, command or job reference, redacted command, status, exit code and duration when available. The latest 200 matching rows are shown. Cleanup runs every 100 events for an approximate 30-day / 10000-record window. Interrupted starts are marked unknown on restart. Output and raw keys are excluded from SQLite. Command redaction is heuristic. A leading space suppresses command text. Private mode suppresses stored command text and terminal logs. Live screens, active job results and client responses can still expose secrets. Old logs, local shell history and remote shell policy are separate. Local users with identical OS credentials can alter records or impersonate a client. Labels are self-reported.

Human input normally produces only control metadata. For optional shell reporting enable `host edit vps --hooks`, then manually source the reviewed integrations/bash.sh or integrations/zsh.sh from a location you control inside the destination shell. No script is installed automatically. Bash requires interactive command history. Zsh uses preexec/precmd. The hooks send submitted commands and exit codes in base64 OSC records, which can be visible to observers. They can miss suppressed history, interrupted shells and commands without a following prompt. Shell records are untrusted and can be spoofed. Disable with --no-hooks. Never source during authentication.

## Optional compatibility with stdio MCP

Skip this section for direct CLI and Skill use. This adapter is available for clients that specifically require MCP. It runs locally over stdio.

Install the wheel as above. Use the absolute result of `command -v remote-cli` in your client's stdio configuration. Keep the same OS account and environment as the owner daemon. With a compatible Codex or Claude Code CLI use one of

```sh
codex mcp add remote-cli -- "$(command -v remote-cli)" mcp
claude mcp add --transport stdio remote-cli -- "$(command -v remote-cli)" mcp
```

Generic configuration

```json
{"mcpServers":{"remote-cli":{"command":"/absolute/path/to/remote-cli","args":["mcp"]}}}
```

The daemon defaults MCP to deny. Grant discovery, snapshots, logs and job reads with `remote-cli host edit vps --access read`. Grant arbitrary remote commands and job cancellation only on trusted hosts with `--access allow`. Revoke with `--access deny`. Revocation does not undo already submitted commands. MCP has no host-edit, raw send, audit or local-shell tools. Direct CLI and socket access are owner-level. An agent with unrestricted local shell access can bypass MCP restrictions. Use OS isolation and expose only stdio for untrusted agents. Treat output as untrusted data.

Send these lines to `remote-cli mcp` for a protocol smoke test. In an interactive client wait for initialize before sending initialized. The final example requires an authorized online host and executes a real command.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"hosts","arguments":{}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"run","arguments":{"target":"vps","command":"df -h"}}}
```

## Optional login service

Choose one supervisor, stop the manually started daemon first and substitute absolute paths. Review enabled hosts before starting. Supervisor restarts also restart connections. Stop through the supervisor when using KeepAlive.

Linux user unit at ~/.config/systemd/user/remote-cli.service

```ini
[Unit]
Description=remote-cli SSH workspaces
[Service]
ExecStart=/absolute/path/to/venv/bin/python -m remote_cli.daemon
Restart=on-failure
UMask=0077
[Install]
WantedBy=default.target
```

Run `systemctl --user daemon-reload` and `systemctl --user enable --now remote-cli.service`. Remove with `systemctl --user disable --now remote-cli.service` and delete the unit. Configure SSH_AUTH_SOCK in the user manager if needed.

macOS LaunchAgent at ~/Library/LaunchAgents/local.remote-cli.plist

```xml
<plist version="1.0"><dict>
<key>Label</key><string>local.remote-cli</string>
<key>ProgramArguments</key><array><string>/absolute/path/to/venv/bin/python</string><string>-m</string><string>remote_cli.daemon</string></array>
<key>RunAtLoad</key><true/>
<key>KeepAlive</key><true/>
<key>ThrottleInterval</key><integer>15</integer>
</dict></plist>
```

Use `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.remote-cli.plist`. To unload, use `launchctl bootout gui/$(id -u)/local.remote-cli` and remove the plist.

## Development

Run `uv run ruff check src tests`, `uv run pytest -q` and `uv build`. CI also exercises isolated loopback OpenSSH and tmux on Linux. Run `RCLI_LOOPBACK=1 RCLI_TMUX=1 uv run pytest tests/test_loopback.py` only on a disposable Linux runner with sshd, tmux and loopback sockets available. The non-publishing workflow builds wheel and sdist artifacts on Linux and macOS. Release tags remain separate.

Design references from Herdr cover [concepts](https://herdr.dev/tui/docs/concepts/), [machine connections](https://herdr.dev/tui/docs/connecting-machines/) and [persistence](https://herdr.dev/tui/docs/persistence-remote/). This implementation uses its own Python daemon, OpenSSH, pyte and Textual. See [LICENSE](LICENSE).
