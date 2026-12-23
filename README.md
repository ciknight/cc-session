<div align="center">

# Claude Sessions

**Mission control for your Claude Code sessions.**

Monitor every project, understand what Claude is doing, respond to approvals, and keep conversations moving—from one real-time web dashboard.

[Documentation](https://ciknight.github.io/cc-session/) · [English](README.md) · [简体中文](README.zh-CN.md)

[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Managed with uv](https://img.shields.io/badge/managed%20with-uv-6C4CF1)](https://docs.astral.sh/uv/)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![PRs welcome](https://img.shields.io/badge/PRs-welcome-brightgreen)](#contributing)

</div>

## Why Claude Sessions?

Claude Code is great at running tasks. Once several sessions are active, keeping track of them becomes the hard part: Which one is still working? Which one needs approval? What did that agent finish? Where did that long conversation go?

**Claude Sessions puts those answers in one place.** It watches your existing Claude Code transcripts, turns them into a live multi-project dashboard, and lets you continue or host conversations directly from your browser.

- **See everything at a glance** — sessions grouped by project, with working, idle, and stale states.
- **Know what is happening** — inspect messages, tool calls, diffs, tasks, subagents, models, Git branches, and token usage.
- **Keep work moving** — send follow-ups, queue messages while Claude is busy, interrupt a turn, or start a new session.
- **Reuse prompts** — save prompt templates on the server and insert them into the composer from any device.
- **Stay in control** — handle permission requests and `AskUserQuestion` prompts in the browser.
- **Use it anywhere on your trusted network** — a responsive interface works on desktop and mobile, with live updates over SSE.
- **Build on top of it** — consume the JSON API, SSE event stream, or optional webhooks in your own tools.

## Highlights

| Capability | What you get |
| --- | --- |
| **Live session dashboard** | Automatic discovery, incremental updates, project grouping, starred projects on top, search, filters, unread replies, session pinning, aliases, and archiving. |
| **Rich conversation view** | Markdown responses, user messages, images, tool results, diffs, task lists, and subagent activity in a readable chat interface. |
| **Persistent hosted sessions** | A long-running `stream-json` Claude process with streaming text, image attachments, queued follow-ups, model selection, effort controls, and interruption. |
| **Flexible approvals** | Choose browser-based approval, Claude CLI permission handling, or automatic approval per hosted session. |
| **Fast on large histories** | Incremental JSONL parsing, persistent scan caching, multi-process backfill on cold start, lazy subagent loading, and paginated message windows. |
| **Self-contained frontend** | Local frontend assets with no external CDN required; the backend uses Python, Jinja2, and psutil. |
| **Alerts and chime** | Alerts for new replies, pending approvals, and failures: in-page toasts while the tab is visible, browser notifications while it is hidden (with short-turn filtering), plus a chime; the tab title shows unread and pending-approval counts. |
| **System panel** | Host CPU and memory, optional sleep/timed sleep/restart, keep-awake while sessions work (Windows), and orphaned-process cleanup. |
| **cc-switch integration** | Built-in cc-switch profiles and credentials management (init, sync, edit/remove, global/local switch) with env-style per-project and per-session profile/model selection; also a `cc-switch` command mode (`init/sync/list/status/use/local/env/add/edit/remove`, including `--apply-template`), no external CLI required. |

## Quick start

### Prerequisites

- Python **3.9+**
- [uv](https://docs.astral.sh/uv/)
- [Claude Code](https://code.claude.com/) installed and configured if you want to send messages or host sessions

Monitoring existing transcripts does not start Claude or consume model tokens. Remote messaging and hosted sessions use your normal Claude Code configuration.

### Run it

```bash
git clone https://github.com/ciknight/cc-session.git
cd cc-session

# Recommended for local-only use
uv run monitor.py --host 127.0.0.1
```

Open **http://127.0.0.1:8765**. Existing Claude Code sessions are discovered automatically.

To make the dashboard available on a trusted private network, use the default host or set one explicitly:

```bash
uv run monitor.py --host 0.0.0.0 --port 8765
```

> [!WARNING]
> The server has **no authentication**. It can send messages to Claude, change settings, approve tool calls, and perform host power actions. Never expose it to the public internet or an untrusted network. See [Security](#security).

## Choose your workflow

| Mode | Best for | How it works |
| --- | --- | --- |
| **Monitor** | Watching sessions already running in terminals | Incrementally reads Claude Code transcript files without changing them. |
| **One-shot messaging** | Occasional browser follow-ups | Runs one `claude -p --resume` turn per message, with per-session queuing. |
| **Hosted session** | Long-running, interactive work | Keeps a persistent Claude process alive for streaming (including the live tail of a running command's output), queued messages, approvals, and live control; follow-ups sent while busy go straight to the CLI and are absorbed between tool rounds. |

When hosting an existing session, exit its terminal process first so two processes do not write to the same conversation.
Mid-turn absorption of follow-ups relies on a recent Claude Code CLI; older versions fall back to the CLI's own queue and still work.

Hosted sessions default to the **`full`** approval mode, which automatically approves permission requests. Switch to **`ask`** in the session view when you want to review each request, **`auto`** to use Claude Code's own permission mode, **`plan`** for read-only planning (the plan arrives as an approval card), or **`acceptEdits`** to let file edits through automatically. `ask` only shows requests that Claude Code itself would ask for: allow rules or a `bypassPermissions` default in your Claude Code settings mean nothing reaches the approval card.

If the service stops while a hosted turn is still running, the session is marked **interrupted** after the restart and its session view offers **Resume** (re-host the session and send a continue prompt) or **Dismiss**. Nothing is resumed automatically.

## Configuration

Common examples:

```bash
# Use another port and mark sessions stale after 10 minutes
uv run monitor.py --port 9000 --stale 600

# Forward session events to another local service
uv run monitor.py --webhook http://localhost:3000/hook

# Pass arguments to Claude child processes
uv run monitor.py --claude-args "--model sonnet"
```

| Option | Default | Description |
| --- | --- | --- |
| `--host` | `0.0.0.0` | HTTP listen address. Use `127.0.0.1` for local-only access. |
| `--port` | `8765` | HTTP listen port. |
| `--interval` | `1.0` | Transcript polling interval in seconds. |
| `--refresh` | `3.0` | Dashboard fallback refresh interval in seconds. |
| `--stale` | `300` | Seconds without content events before a session is shown as stale. |
| `--webhook` | none | POST each emitted event to this URL. |
| `--claude-bin` | `claude` | Path to the Claude Code CLI. |
| `--claude-args` | empty | Extra arguments passed to Claude child processes. |
| `--msg-timeout` | `600` | Maximum execution time for a one-shot message, in seconds. |
| `--permission-timeout` | `1800` | Seconds to wait for hosted approval before denying; `0` waits indefinitely. |
| `--scan-subagents` | off | Scan all subagent transcripts at startup instead of loading them on demand. |

To monitor a different Claude configuration directory:

```bash
CLAUDE_CONFIG_DIR=/path/to/.claude uv run monitor.py --host 127.0.0.1
```

## cc-switch configuration switching

The full functionality of the original [cc-switch](https://github.com/ciknight/cc-switch) (archived upstream, local checkout removed) is built in, using the same `~/.cc-switch/` data directory. Manage credentials, profiles, base templates, and global/local settings from the **Profiles** page in the dashboard, or from a terminal with the `cc-switch` command:

```bash
uv run cc-switch list
uv run cc-switch status
uv run cc-switch use <profile>           # write global ~/.claude/settings.json
uv run cc-switch local <profile>         # write project .claude/settings.local.json
uv run cc-switch env --print <profile>   # redacted preview only
uv run cc-switch env <profile> [args...] # launch Claude in the terminal with temporary settings
uv run cc-switch init | sync | add <name> | edit [profile|--base|--private] | remove <profile>
```

`use`/`local` accept `--apply-template` to also merge the remaining settings from `base.json` such as permissions and hooks. Successful switches notify a running dashboard so affected hosted processes are marked for re-host. Run `uv tool install -e .` in the repository for a global command (or `uv tool install .` for a fixed install), or use `uv run monitor.py cc-switch ...`. Compatibility boundaries, legacy design notes, and known differences from the old Node implementation are documented in [`docs/cc-switch/`](docs/cc-switch/).

## JSON API, SSE, and webhooks

The dashboard is only one client of the service. You can use the same live data in scripts, notification tools, or another UI.

| Endpoint | Purpose |
| --- | --- |
| `GET /sessions` | List session summaries; use `?full=1` for details or `?include_subagents=1` to load subagents. |
| `GET /sessions/<id>` | Get one session, including tasks, subagents, interactions, hosted state, and the live output of running commands (`live_outputs`). |
| `GET /sessions/<id>/messages` | Read paginated conversation messages (`limit`, `before`, `from`). |
| `GET /events` | Subscribe to the SSE stream; `?session=<id>` filters to one session. |
| `GET /interactions` | List pending permission and question interactions. |
| `POST /sessions/<id>/message` | Queue or send a message with `{"text":"..."}` and optional `images`. |
| `POST /new` | Start a new one-shot session in a project directory. |
| `POST /hosted` | Start or resume a persistent hosted session. Concurrent starts for the same session return 409. |
| `GET /hosted/list` | List hosted processes as JSON, including recent exits. `GET /hosted` serves HTML. |
| `GET /usage/stats` | Daily, model, and project totals. `warning` indicates unavailable history or legacy totals that cannot be reconciled exactly. |
| `GET /file?path=…&download=1` | Download original bytes without the text preview limit. |
| `GET /sessions/<id>/jobs` | Inspect running, queued, and recently completed jobs. |
| `POST /sessions/<id>/interrupt` | Interrupt the active hosted turn and clear its queued messages. |
| `POST /sessions/<id>/approval` | Set `ask`, `auto`, `full`, `plan`, or `acceptEdits` approval mode. |
| `POST /sessions/<id>/resume` | Re-host a session whose hosted turn did not finish and send a continue prompt (at most 3 times per session in 5 minutes). |
| `POST /sessions/<id>/dismiss-interrupted` | Dismiss the "interrupted turn" marker of a session. |
| `POST /sessions/<id>/effort` | Set hosted effort to `low`, `medium`, `high`, `xhigh`, `max`, or `default`. |
| `GET /jobs/<id>` | Query a messaging job. |
| `GET /healthz` | Scanner thread health and last successful scan time. |
| `GET /projects/starred` | Read starred projects (with `revision`); `POST` with `{"cwd":"...","starred":true}` to toggle. |
| `GET /system` | Host CPU, memory, sleep-timer, keep-awake, and orphaned-process status. |

Use `expected_hosted_id` on `/message` to require a particular process, or `null` to require one-shot execution. A mismatch returns 409. Omit the field for automatic routing. If the approval preferences are unreadable, repair the file and restart before re-hosting. Resume and dismiss accept `started_at` to match a specific interrupted turn; resume is unavailable during backfill.

Reload recent messages when `generation` changes. The optional `reconcile` query takes up to 100 comma-separated tool IDs and returns matching parts in `updates`, even if the message count has not changed.

The composer accepts pasted or selected PNG, JPEG, GIF, and WebP images; new, one-shot, and hosted messages can be image-only.
The API accepts `images: [{"media_type":"image/png","data":"<raw base64>"}]`, up to 8 images,
3.75 MiB of raw data per image, and 20 MiB in total.

For example:

```bash
curl http://127.0.0.1:8765/sessions
curl -N http://127.0.0.1:8765/events
```

## How it works

```text
~/.claude/projects/*/*.jsonl
              │
              ▼
   incremental polling + scan cache
              │
              ▼
         monitor.py ───────────► JSON API / SSE / webhooks
              │
              ▼
     responsive web dashboard
              │
              ├──► claude -p --resume       (one-shot)
              └──► persistent stream-json  (hosted)
```

Claude Sessions reads the transcript files Claude Code already writes. It maintains per-file offsets, handles partial lines, caches validated scan state across restarts, and parses conversation messages only when requested. Subagent transcripts are lazy-loaded by default.

The monitoring path does not rewrite your transcripts. Session organization and web preferences are stored separately under `<claude_dir>/claude-sessions/`.

## Development

Install dependencies and run the service:

```bash
uv sync
uv run monitor.py --host 127.0.0.1
```

Run the test suites:

```bash
# Python
PYTHONPATH=. uv run python -m unittest discover -s tests -p 'test_*.py' -v

# Frontend controls
node --test tests/test_frontend_controls.js
```

On Windows PowerShell, set `PYTHONPATH` for the Python test command:

```powershell
$env:PYTHONPATH = '.'
uv run python -m unittest discover -s tests -p 'test_*.py' -v
```

The project intentionally stays lightweight: a Python standard-library HTTP server, Jinja2 templates, psutil system sampling, and a self-contained JavaScript frontend.

The backend is organized as the `claude_sessions` package: `core` (scanning, jobs, events), `hosted` (persistent Claude processes), `session` and `transcript` (session state and message parsing), `http_api` (REST/SSE), plus `interactions`, `system`, `orphans`, `commands`, `util`, `config`, `hook`, and `app`. The root `monitor.py` remains the entry point and a compatibility facade that re-exports the public symbols.

The bilingual documentation website lives in [`docs/`](docs/). It is deployed to [GitHub Pages](https://ciknight.github.io/cc-session/) by [`.github/workflows/pages.yml`](.github/workflows/pages.yml) on pushes to `main` that change the site. To preview it locally, open `docs/index.html` or serve that directory with any static HTTP server.

## Contributing

Issues, bug reports, documentation improvements, and pull requests are welcome.

1. Open an issue first for substantial changes so the approach can be discussed.
2. Keep changes focused and preserve the lightweight, local-first design.
3. Run the relevant Python and frontend tests.
4. Update both the English and Chinese README when user-facing behavior changes.

## License

Claude Sessions is released under the [MIT License](LICENSE). You are free to use, modify, and distribute it, subject to the license terms.

## Security

- There is **no authentication or multi-user isolation**. Run it only on a trusted machine or private network.
- Prefer `--host 127.0.0.1`; the default `0.0.0.0` listens on all interfaces.
- Remote messaging can execute Claude with your local permissions and environment.
- Hosted **`full`** approval automatically allows permission requests. Use **`ask`** when human review is required.
- The system panel can sleep or restart the host. Browser confirmation is not a security boundary.
- Do not place the service behind a public reverse proxy unless you add appropriate authentication, authorization, transport security, and request protections yourself.

---

Claude Sessions is an independent community project and is not affiliated with or endorsed by Anthropic.

If it makes your Claude Code workflow easier, consider starring the repository and sharing it with others.
