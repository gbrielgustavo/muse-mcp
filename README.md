# muse-mcp

A lightweight local `stdio` MCP server that lets **Antigravity**, **Claude Code**, and **Codex / ChatGPT** delegate tasks to Meta's Muse Code CLI (`muse exec`).

It registers a single tool, `run_muse_task`, keeping idle context overhead minimal while returning compact filtered results instead of raw JSONL logs.

---

## Why `muse-ember-1.1` (`max`) as an Executor?

The core idea behind `muse-mcp` is an **orchestrator + cheap executor** split: keep frontier models in **Antigravity**, **Claude Code**, or **Codex / ChatGPT** for architecture, planning, ambiguous debugging, and final review, and offload well-scoped execution, parallel read-only audits, and high-volume file work to Muse.

### Cost vs. Capability (Artificial Analysis Coding Agent Index)

Based on the [Artificial Analysis Coding Agents comparison](https://artificialanalysis.ai/agents/coding-agents?agents=perplexity-cli-gemini-4-carbon-high-claude-opus-5-5-critic-max%2Cgithub-copilot-copilot-fusion-max%2Cdevin-fusion-cli-claude-opus-5-5-max-gpt-6-luna-high%2Ccodex-gpt-6-2-sol-low%2Ccodex-gpt-6-2-sol-high%2Cmuse-code-muse-ember-1-1-max%2Ccodex-gpt-6-2-sol-xhigh%2Ccodex-gpt-6-2-sol-medium%2Cantigravity-cli-gemini-helium-high%2Cantigravity-cli-gemini-helium-xhigh) (December 2026 snapshot — live scores and costs may shift over time):

| Agent Configuration | Coding Agent Index | Est. Cost / Task | Cost vs. Ember 1.1 (`max`) |
| :--- | :---: | :---: | :---: |
| **Muse Code — Muse Ember 1.1 (`max`)** | **46** | **~$0.077** | **1× (baseline)** |
| Codex — GPT-6.2 Sol (`xhigh`) | ~49.8 | ~$0.90–$1.00 | ~12–13× (+~4 pts) |
| Antigravity CLI — Gemini Helium (`xhigh`) | ~50.1 | ~$1.72 | ~22× (+~4 pts) |
| Devin Fusion (`Opus 5.5 max` + `GPT-6 Luna high`) | 58 | $8.75 | ~114× (+12 pts) |
| GitHub Copilot Fusion (`max`) | 60 | $4.13 | ~54× (+14 pts) |
| Perplexity CLI (`Gemini 4 Carbon high` + `Opus 5.5 critic max`) | 60 | $10.92 | ~142× (+14 pts) |

At API list prices (**$0.07/M** input, **$0.002/M** cached input, **$0.35/M** output, flat **1M** context window), Muse Ember 1.1 delivers roughly **~80–90% of the score** of mid-to-upper coding agents at a tiny fraction of the cost per task.

### Why Both Settings Are Locked

- **Model locked to `muse-ember-1.1`**: Prevents an orchestrator from accidentally routing delegated tasks to a much costlier model and defeating the entire cost/quota advantage.
- **Reasoning effort locked to `max`**: Lower reasoning efforts produce significantly worse results on coding tasks. Even though `max` uses more reasoning tokens, it gives the best cost-to-benefit ratio — Ember 1.1 stays at **~$0.077/task *at `max`*** while avoiding weaker edits and costly retry loops on the orchestrator side (even edging out *Muse Wonder max* at 44 on the Coding Agent Index).

### Real-World Feedback

Beyond synthetic benchmarks, this workflow has been tested extensively on a relatively large repository with consistently strong results: delegated tasks stay tightly scoped to the requested files, mirror existing codebase conventions, and return concise summaries with clean, reviewable diffs — making the orchestrator + `muse-ember-1.1` (`max`) split practical for everyday multi-file development and audits.

---

## Requirements

- **Muse Code CLI (`muse`)** — Must be installed separately, authenticated/logged in, and available on `PATH`. Verify with:
  ```bash
  muse --version
  ```
  *(This repository only wraps the existing `muse exec` CLI; it does not install Muse Code or manage Meta credentials.)*
- **Python 3.11+** on `PATH`

## Project Layout

| File | Purpose |
| :--- | :--- |
| `server.py` | `stdio` MCP server (`mcp` 2.x `MCPServer`, `structured_output=False`) |
| `test_server.py` | Unit test suite using mocked subprocess calls |
| `toggle_auto_muse.py` | `on` / `off` / `status` switch for selective auto-delegation rules |
| `install.py` | Cross-platform installer & uninstaller (stdlib only) |
| `install.ps1` | Windows PowerShell wrapper for `install.py` |
| `install.sh` | Linux / macOS / Git Bash wrapper for `install.py` |
| `requirements.txt` | Python dependency (`mcp>=2.0`) |

---

## Installation

> **Before installing:** Make sure **Muse Code** is already installed, authenticated, and runnable from your terminal (`muse --version`). The installer will warn if `muse` is missing from `PATH`.

The installer copies the server files to `~/.mcp/muse-mcp`, creates an isolated `.venv`, installs `mcp`, backs up each client config with a timestamp, validates JSON/TOML before writing, runs `test_server.py`, and performs a live MCP `stdio` handshake check.

### Windows (PowerShell)

```powershell
.\install.ps1                                       # all 3 clients
.\install.ps1 -Targets antigravity,codex            # selected clients only
.\install.ps1 -Targets claude -AutoDelegate on      # register + enable rules
.\install.ps1 -DryRun                               # preview without changes
```

### Linux / macOS / Git Bash

```bash
chmod +x install.sh
./install.sh                                        # all 3 clients
./install.sh --targets claude --dry-run             # preview without changes
./install.sh --targets all --auto-delegate on       # register + enable rules
```

### Configured Client Files

| Client | Config Path | Configured Timeout |
| :--- | :--- | :--- |
| **Antigravity** | `~/.gemini/config/mcp_config.json` | `"timeoutSeconds": 1860` |
| **Claude Code** | `~/.claude.json` (`type: "stdio"`) | `"timeout": 1860000` (ms) |
| **Codex / ChatGPT** | `~/.codex/config.toml` | `startup_timeout_sec = 30`, `tool_timeout_sec = 1860` |

Restart or reload each client after installing so it picks up `muse-mcp`.

### Installer Options

All flags work identically in `install.py` and `install.sh`; PowerShell uses PascalCase (`-Targets`, `-InstallDir`, etc.).

| Flag (`install.py` / `.sh`) | Default | Description |
| :--- | :--- | :--- |
| `--targets` | `all` | Comma-separated list: `antigravity`, `claude`, `codex`, or `all` (`agy`, `claude-code`, `chatgpt` aliases accepted) |
| `--install-dir` | `~/.mcp/muse-mcp` | Persistent installation directory |
| `--timeout-seconds` | `1860` | Client-side MCP call timeout (minimum `60`; default gives a 60s buffer over `server.py`'s `1800s` max) |
| `--auto-delegate` | `keep` | `keep` (leave untouched), `on` (add selective rules), or `off` (remove rules) |
| `--skip-tests` | `false` | Skip running `test_server.py` and the `stdio` handshake check |
| `--dry-run` | `false` | Print planned actions without modifying any files |
| `--uninstall` | `false` | Remove `muse-mcp` from the selected client configs |
| `--remove-dir` | `false` | With `--uninstall`, also delete `--install-dir` |

---

## Tool Reference: `run_muse_task`

The orchestrator calls `run_muse_task` with the following parameters.

| Parameter | Type | Required | Default | Range / Behavior |
| :--- | :--- | :--- | :--- | :--- |
| `prompt` | `str` | Yes | — | Bounded task instructions, acceptance criteria, and allowed files/directories. A short scope reminder (stay inside `cwd`, no destructive Git commands) is appended automatically via a temp UTF-8 `--prompt-file`. |
| `cwd` | `str` | Yes | — | Absolute path to an existing directory. Git repos must be clean unless `allow_dirty=True`. Non-Git folders are allowed and return a warning. |
| `max_steps` | `int` | No | `30` | Model step ceiling, clamped server-side to **`30..100`**. Values below `30` are raised to `30` so tasks don't fail mid-run. |
| `timeout_seconds` | `int` | No | `600` | Hard wall-clock limit, clamped server-side to **`600..1800`**. Values below `600` are raised to `600`. On expiry, the entire process tree is killed (`taskkill /T /F /PID` on Windows). |
| `read_only` | `bool` | No | `False` | Passes `--disable-write` and bypasses the per-`cwd` write lock so multiple reviews or audits can run in parallel in the same folder. |
| `images` | `list[str] \| None` | No | `None` | Local image file paths validated for existence and attached via repeatable `--image <PATH>`. *(Other modalities like PDF, audio, or video have no CLI flag in `muse exec`; reference their file paths in `prompt` instead.)* |
| `allow_dirty` | `bool` | No | `False` | Bypasses the dirty Git working tree preflight check and adds a warning. Use only when intentionally running against uncommitted changes. |
| `allow_concurrent_writes` | `bool` | No | `False` | Bypasses only the per-`cwd` exclusive write lock and adds a warning. The global cap of 5 concurrent runs still applies. Use only when parallel tasks touch strictly disjoint files. |

### Return Payload

Returned as a single compact JSON string (no duplicate `structuredContent` wrapper). Intermediate tool outputs and reasoning traces are stripped.

| Field | Type | Description |
| :--- | :--- | :--- |
| `status` | `str` | `"ok"`, `"error"`, `"timeout"`, `"rate_limited"`, or `"blocked_preflight"` |
| `error_kind` | `str \| null` | `null`, `"blocked_preflight"`, `"rate_limit_429"`, `"timeout"`, `"nonzero_exit"`, or `"internal_error"` |
| `rate_limit_reset_at` | `str \| null` | ISO-8601 UTC reset timestamp parsed from a `429` error or active cooldown |
| `exit_code` | `int \| null` | Muse process exit code (`null` on timeout, rate-limit fast-fail, or preflight block) |
| `duration_seconds` | `float` | Wall-clock run duration in seconds |
| `final_message` | `str` | Muse's final response, capped at `12,000` characters with a truncation notice if exceeded |
| `parsed_summary` | `dict \| null` | Best-effort parsed trailing ```` ```json ```` block (`commands_run`, `edited_after_last_test`, `unverified`); `null` with a non-fatal warning if absent or malformed |
| `usage` | `dict \| null` | Compact token and allowance telemetry extracted from Muse's `run.usage` event (`input_tokens`, `cached_tokens`, `output_tokens`, `reasoning_tokens`, `calls`, `allowance.window_*`, `allowance.weekly_*`) |
| `git_status_short` | `str` | Post-run `git status --short` (empty for non-Git folders) |
| `git_diff_stat` | `str` | Post-run `git diff --stat` (empty for non-Git folders) |
| `changed_files` | `list[dict]` | Up to 50 `{path, change}` entries from `git status --porcelain` (empty for non-Git folders) |
| `git_diff_numstat` | `str` | Compact per-file `+/-` counts from `git diff --numstat` (up to 50 lines; empty for non-Git folders) |
| `warning` | `str` | Warnings joined by `\n` (non-Git folder, `allow_dirty=True`, `allow_concurrent_writes=True`, or missing/malformed `parsed_summary`) |
| `error_tail` | `str` | Populated on failure/timeout/preflight block/rate-limit; capped at the last `3,000` characters |

> **Verification rule:** `status: "ok"` only means Muse exited cleanly. Always review `git diff` (when in a Git repo) and run your project's tests or build.

### Usage Examples

Ask your orchestrator in plain English (or reference `run_muse_task` directly):

- **Bounded code edit (safe default, clean Git repo)**
  > "Use `run_muse_task` on `C:\repo` to add unit tests for `utils/dates.py`. Only edit `tests/`. Then review `git diff` and run pytest."
- **Parallel read-only audits on the same repo**
  > "Run 3 parallel `run_muse_task` calls with `read_only=true` on `C:\repo` to review auth, SQL queries, and error handling."
- **Quick run on a dirty repo (bypassing clean-tree guard)**
  > "Call `run_muse_task` on `C:\repo` with `allow_dirty=true` and `read_only=true` to summarize my current changes."
- **Image inspection**
  > "Use `run_muse_task` with `images: ["C:\\repo\\screenshot.png"]` and `read_only=true` to inspect the layout issues."

---

## Locked Settings & Safety Guards

To keep behavior predictable across orchestrators, these `muse exec` flags are fixed inside `server.py`:

- `--model muse-ember-1.1`
- `--reasoning-effort max`
- `--contributor-mode off`
- `--disable-sandbox`
- `--disable-approval`
- `--trust-workspace`
- `--no-session-log`
- `--json` (parsed against Muse Code's `run.terminal.*` / `run.output.delta` event schema)

Additional server-side protections:

- **Non-interactive stdin**: Runs with `stdin=subprocess.DEVNULL` so Muse can never hang waiting for input.
- **Windows shim handling**: Dispatches `muse.cmd` / `.bat` via `cmd.exe /d /s /c` with `subprocess.list2cmdline` quoting and no raw shell interpolation.
- **Cross-process concurrency limits**: OS-level lock files (`msvcrt.locking` on Windows) in `%TEMP%\muse-mcp-locks\` coordinate across Codex, Antigravity, and Claude Code — max **5** simultaneous runs globally and **1 writer per `cwd`** (unless `read_only=True` or `allow_concurrent_writes=True`). Locks release automatically if a process crashes.
- **Strict `stdio` framing**: `server.py` never prints logs or warnings to `stdout`.
- **Hard re-test & env safety rules**: Appended to every wrapper prompt — Muse must re-run affected tests/builds if it edits any file after its last test (or list skipped checks under `unverified`), never fall back to generic prod env vars (e.g., `DATABASE_URL`) when a test env var is absent, and end with a small JSON summary block.
- **Cached toolchain detection**: Injects a compact `Detected local toolchains` line (`go`, `gcc`/CGO, `flutter`, `dart`, `python`, `node`, cached 5 min) so Muse knows what is installed vs. missing before planning verification.
- **Cross-process `429` cooldown**: When Muse fails with HTTP `429` and a reset timestamp, `server.py` atomically writes `%TEMP%\muse-mcp-locks\rate_limit.json`. Subsequent calls from any client fail fast with `status: "rate_limited"` until reset time (and auto-clear once expired).

### Quota & Missing Toolchain Notes

- **Official Muse quota telemetry**: Muse Code CLI officially supports `muse usage --json` (no model turn), and `muse exec --json` emits a `run.usage` event on every run (surfaced under `usage`).
- **Manually clearing a `429` cooldown** (e.g., after upgrading a plan or an early reset):
  ```powershell
  Remove-Item "$env:TEMP\muse-mcp-locks\rate_limit.json" -ErrorAction SilentlyContinue
  ```
- **Handling missing local toolchains** (two safe options, without giving Muse unrestricted SSH):
  1. **Install locally on Windows**: e.g., install `flutter`/`dart` SDK, `gcc` (MinGW/MSYS2/WinLibs) for `go test -race` / CGO, and a disposable local `TEST_DATABASE_URL` (Docker/Postgres).
  2. **Allowlisted verification hook (optional)**: Run tests inside a disposable `/tmp` clone on WSL or a remote dev box via a fixed wrapper script triggered by the orchestrator — never exposing raw SSH credentials or production databases to Muse.

---

## Selective Auto-Delegation Toggle

By default, clients only call `run_muse_task` when you ask for it. `toggle_auto_muse.py` adds or removes a short, clearly delimited rule block (`<!-- MUSE_AUTO_DELEGATE_START -->` ... `<!-- MUSE_AUTO_DELEGATE_END -->`) telling orchestrators *when* delegating to Muse makes sense (cost/quota offloading on well-scoped work, parallel read-only audits, high-volume scans, structured extraction, simple image checks) and when to keep work local.

Managed instruction files:

- **Codex**: `~/.codex/AGENTS.md`
- **Antigravity**: `~/.gemini/GEMINI.md`
- **Claude Code**: `~/.claude/CLAUDE.md`

```powershell
python toggle_auto_muse.py on       # enable selective proactive delegation
python toggle_auto_muse.py off      # remove rule block (0 idle tokens)
python toggle_auto_muse.py status   # check current state per client
```

Restart or open a new session after toggling.

---

## Troubleshooting

- **`blocked_preflight` — dirty Git tree**: Commit, stash, use a clean Git worktree, or explicitly pass `allow_dirty=True`.
- **`blocked_preflight` — another write task running in `cwd`**: Wait for it to finish, pass `read_only=True` for audits, use separate Git worktrees, or pass `allow_concurrent_writes=True` for strictly disjoint files.
- **`blocked_preflight` — max 5 concurrent runs**: Wait for an active run to complete.
- **`error` — model did not reach a terminal state within N step(s)**: Increase `max_steps` (up to `100`).
- **Client times out at 180s / 300s**: Re-run the installer (or verify the timeout fields in the table under [Configured Client Files](#configured-client-files)) and restart the client.

### Manual Unit Tests

Run from the directory containing `server.py` and `test_server.py`:

```powershell
cd "$env:USERPROFILE\.mcp\muse-mcp"
& .\.venv\Scripts\python.exe -m unittest test_server -v
```

---

## Uninstall

```powershell
# PowerShell
.\install.ps1 -Uninstall -Targets all -AutoDelegate off -RemoveDir

# Bash
./install.sh --uninstall --targets all --auto-delegate off --remove-dir
```

Omit `-RemoveDir` / `--remove-dir` if you want to keep `~/.mcp/muse-mcp`.

---

## Development & Attribution

This project was created through collaborative human–AI engineering, combining human architectural direction, design decisions, and real-world evaluation with AI-assisted implementation, testing, and documentation:

- **Environment discovery & contract design**: Inspected the installed Muse Code CLI flags, Windows `.cmd` shim behavior, and real `muse exec --json` event schema before writing the server, locking the minimal single-tool interface (`run_muse_task`).
- **Implementation & verification**: Built the isolated `stdio` MCP server, mocked unit test suite, MCP handshake checks, and end-to-end validation runs against temporary repositories.
- **Iterative hardening from real usage**: Refined client timeouts, minimum step/timeout floors (`30` steps / `600s`), non-Git directory handling, cross-process concurrency locking (`max 5`, one writer per `cwd`), `read_only` and `--image` support, opt-in bypass flags (`allow_dirty`, `allow_concurrent_writes`), single-payload MCP responses (`structured_output=False`), selective auto-delegation rules, and cross-platform installers (`install.py`, `install.ps1`, `install.sh`).
- **Documentation & benchmarking**: Cross-referenced public Artificial Analysis and BenchLM benchmarks to calibrate both the model-locking rationale and the selective delegation guidelines.

## License

Licensed under the **GNU General Public License v3.0 or later (`GPL-3.0-or-later`)**.

You are free to use, study, modify, and redistribute this software under the terms of the GPLv3. Derivative works distributed to others must also be licensed under the GPLv3 with source code made available. See the full license text at [https://www.gnu.org/licenses/gpl-3.0.html](https://www.gnu.org/licenses/gpl-3.0.html).
