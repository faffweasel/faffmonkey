# AGENTS.md: faffmonkey

## What this is

A minimal, self-hosted personal AI agent. Docker-required, stdlib-only Python core, seams pattern for extensibility. The living architecture doc is `docs/architecture.md`. Read it before writing code.

CLI command is `faff`. Project name is `faffmonkey`. Repo: `github.com/faffweasel/faffmonkey`.

## Stack

Python 3.14+, stdlib-only core, sqlite3, json, urllib.request, subprocess, zoneinfo.

pip dependencies allowed ONLY for seam implementations (python-telegram-bot, discord.py), declared in `requirements.extra.txt` (`docs/extensions.md`). Never for `src/faffmonkey/`.

Dev dependencies: pytest.

## Local Development Environment

Python venv at `.venv/`. All Python commands must use the venv:
- `.venv/bin/python` (not `python` or `python3`)
- `.venv/bin/pytest` (not `python -m pytest`)

Do not install packages globally. Do not run `pip install` outside the venv.

## Code Principles

- **stdlib or nothing.** Before importing any third-party package, check if stdlib can do it. urllib.request not requests. json not pydantic. sqlite3 not sqlalchemy. subprocess not sh.
- Prefer plain functions. A class earns its place only by owning mutable state with a lifecycle (`AgentLoop`, `SessionStore`, `ToolRegistry`, `Scheduler`), by being a `typing.Protocol` seam interface or its concrete implementation, by being a dataclass, by being an exception, or by subclassing a stdlib class made for it (`urllib.request` handlers, `http.client` connections).
- No `typing.Any`. Type hints on all public functions. Dataclasses for structured data, not dicts.
- One file per concern. Don't split prematurely, don't combine unrelated logic.
- No dead code, no commented-out blocks, no TODO comments that aren't tracked in an issue.
- Comments and docstrings describe the present: why the code is the way it
  is now. No history ("previously", "used to", "the old code did X"), no
  dates, no review or finding ids, no references to documents that are not
  in the repo. What changed and why belongs in the commit message. A
  comment that restates the code ("# validate input") is deleted.

## Architecture: Read Before Writing

Seams extend the runtime (channels, providers, search, voice); skills extend the agent. Read the "Seams and wiring" section of `docs/architecture.md` before touching any seam.

Key constraints:
- All seam interfaces are in `src/faffmonkey/seams/`. They are `typing.Protocol` classes.
- All config-driven seam wiring happens in `src/faffmonkey/wiring.py`. It is the only place a seam implementation is chosen from config; the CLI resolves channels through the same helpers. A loaded implementation is checked against its Protocol.
- Noop defaults exist for every optional seam. The agent runs with zero optional config.
- `workspace/` is the agent's world. `state/` is runtime config. file_read and file_write cannot reach `state/`; shell_exec and skill scripts can, so the container is the real boundary. Telegram, Discord and `faff chat` can request approval for `ask` tools. Cron agent jobs, the heartbeat and rollover cannot; there shell_exec runs only single commands matching `tools.shell_preapproved`, or, at `always`, any command the blocklist allows.

## File Structure

Top level: `bin/faff` (host-side CLI wrapper, used by the compose
quickstart), `src/`, `contrib/`, `templates/`, `tests/`, `docs/`,
`conftest.py`.

The trees below draw every file in `src/faffmonkey/` and `contrib/`
except package `__init__.py` files and what is in `contrib/skills/` and
`contrib/personas/`. Ask before adding a file they do not draw.

```
src/faffmonkey/
├── __init__.py
├── types.py           ← InboundMessage, OutboundMessage, CompletionRequest/Response, ToolCall/Result
├── config.py          ← load config.json, model routing, resolve_model()
├── wiring.py          ← single point: reads config, exports live seam instances
├── runtime/
│   ├── loop.py        ← main agent loop, tool dispatch
│   ├── session.py     ← SQLite session store (WAL mode)
│   ├── bootstrap.py   ← system prompt assembly from workspace files
│   ├── tokens.py      ← token counting heuristic and budget checking
│   ├── tools.py       ← tool registry, permissions, approval flow
│   ├── skills.py      ← skill scanning, loading, invocation
│   ├── scheduler.py   ← in-process cron (TZ-aware)
│   ├── compaction.py  ← context summarisation pipeline
│   ├── rollover.py    ← nightly rollover: chunks, memory edits, retirement
│   ├── blocklist.py   ← hardline command blocklist
│   ├── redaction.py   ← outbound secret stripping
│   ├── ingest.py      ← nonce-wrapped untrusted content, injection scanning
│   ├── trust.py       ← workspace reads with identity symlink and exact-case checks
│   ├── lint.py        ← post-write lint (Python, JSON, TOML, YAML)
│   └── retry.py       ← retry with exponential backoff and fallback chain
├── seams/
│   ├── channel.py     ← Channel Protocol
│   ├── channel_cli.py
│   ├── channel_noop.py
│   ├── provider.py    ← Provider Protocol
│   ├── provider_openai_compat.py
│   ├── transcriber.py ← Transcriber Protocol + Noop
│   ├── synthesiser.py ← Synthesiser Protocol + Noop
│   └── search_provider.py ← SearchProvider Protocol + Noop
└── cli/
    ├── __main__.py    ← argparse entry point (faff init/chat/run/...)
    ├── init.py        ← project initialisation (directories, templates, config)
    ├── setup_provider.py ← interactive LLM provider setup
    ├── setup_search.py   ← interactive search provider setup
    ├── setup_telegram.py ← interactive Telegram channel setup
    ├── setup_discord.py  ← interactive Discord channel setup
    ├── setup_voice.py    ← interactive voice (STT/TTS) setup
    ├── setup_embeddings.py ← interactive memory embeddings setup
    ├── status.py      ← runtime status and recent activity
    ├── doctor.py      ← diagnose misconfigurations
    ├── cron.py        ← cron job listing, manual run, history
    ├── skill.py       ← contrib skill install/list with provenance
    ├── export.py      ← conversation history export (json/openai)
    ├── backup.py      ← safe SQLite backup + tar
    └── update.py      ← pre-upgrade migrations

contrib/
├── channel_telegram.py          ← Telegram channel implementation
├── channel_discord.py           ← Discord channel implementation
├── search_provider_brave.py     ← Brave search provider implementation
├── transcriber_openai.py        ← OpenAI-compatible STT (stdlib-only)
├── synthesiser_openai.py        ← OpenAI-compatible TTS (stdlib-only)
├── skills/                      ← optional skills, installed via faff skill install
├── personas/                    ← sample personas
└── providers/
    └── openai-compatible/
        ├── ollama-local.json
        ├── ollama-cloud.json
        ├── openrouter.json
        └── venice.json
```

Do not add subdirectories within `runtime/` or `seams/`.

## Python

- Python 3.14+ is required. Run the test suite on Python 3.14.
- `dataclasses` for all data types. No pydantic, no attrs.
- `typing.Protocol` for seam interfaces. Not `abc.ABC`.
- `sqlite3` with WAL mode for sessions and search indexes. Memory is Markdown; config and other state are JSON.
- `urllib.request` for HTTP. Not requests, not httpx, not aiohttp.
- `subprocess` for shell execution: `Popen` for a process-group kill or an output cap, `run()` otherwise. Not os.system, not sh.
- `zoneinfo.ZoneInfo` for timezone handling. Not pytz.
- `json` for config. Not YAML.
- `pathlib.Path` throughout. Not os.path.
- f-strings for formatting. Not .format(), not %.
- `logging` module, not print(), for anything the operator reads in a log. `faff run` log lines carry time, level and source; there is no JSON formatter and adding one is not planned.
- No async in `src/faffmonkey/`: asyncio doubles complexity for zero benefit in a single-user agent. A channel built on an async library runs its event loop on its own thread.

## Testing

- pytest only. No unittest.TestCase subclasses.
- Tests are flat `tests/test_<module>.py` files, plus `tests/e2e/`.
- `tests/` also holds the machinery the suite is built on, which pytest
  does not collect because it is not named `test_*`: `fakes.py` and
  `faux_provider.py` (the seam fakes), `e2e/scripted_provider.py`, and
  `mutations.py` (the mutation harness, run directly rather than under
  pytest). Test machinery belongs in `tests/`, not in a scratch directory.
- A test must derive from something other than the code it tests: a defect
  that actually happened, a Protocol or wire format, an invariant that
  survives a rewrite, or adversarial input. A test written by reading the
  implementation can only confirm it.
- Before adding a test, name the requirement, the production route that
  reaches it, the nearest existing test anywhere in `tests/`, and the
  defect the new case catches that the suite does not. Different names,
  fixtures or entry points are not different behaviour. Extend an
  existing test when that is simpler. An integration test earns its place
  beside a unit test only by checking wiring the unit test cannot.
- Test reachable behaviour only. Trace it from a production entry point:
  persisted data, config, provider output, model-written tool arguments.
  Malformed external input, disk failures and interrupted work are
  reachable; a state that earlier validation blocks is not. Test a
  reusable function by its contract, not by one caller.
- Prove the assertion runs. An assertion in a callback that never fires,
  `all()` over an empty collection, or a loop with no iterations passes
  without checking anything. Assert first that the expected requests,
  messages or results exist; assert an expected empty outcome directly.
- Every assertion catches a plausible defect that a stronger assertion in
  the same test does not. A test that confirms its own mock's return
  value, stdlib behaviour or a copy of the implementation's calculation
  is deleted.
- Each parameter case covers a distinct contract, boundary or failure
  mode. Do not multiply a case by settings its path does not read. An
  override test uses input whose result differs from the default: a
  20-day-old file under a 7-day override, not a 40-day-old one that both
  remove.
- Check observable outcomes: saved files, messages, refusals, state.
  Check an interaction only when the interaction is the requirement. A
  harmless refactor must not break a test. No conditional setup or
  assertions, no fixture framework, no second implementation of the
  product inside a test.
- Coverage, test count and line count are not targets.
- A test docstring states the invariant, not the incident. "A timeout
  mid-batch still answers every remaining call", not "P4-M3: the remaining
  calls were left unanswered forever". The defect is the reason the test
  exists; the invariant is what it checks.
- A failing test is a question about which side is wrong. Do not edit
  whichever of the two is cheaper to change until that question is answered.
- Stand in for a seam with the fakes, not a mock. Patch other network calls with `unittest.mock.patch`.
- Filesystem tests use real files under tmp_path. Never write to real workspace/state.
- The root conftest.py puts src/ on sys.path. Do not add sys.path changes to test or source files, except a test importing a skill script, which adds that script's directory. `wiring.py` adds the data root for `extensions.`.

## Verification requirements

After any code change, run the test files the change can make fail. Find
them by grepping `tests/` for the modules, functions and files the change
touches. If the grep finds `tests/mutations.py`, run
`tests/test_mutations_anchored.py` too. A test that cannot fail from the
change proves nothing about it and is not run.
```bash
.venv/bin/pytest tests/test_<file>.py -v --tb=short
```

Do not report tests pass without showing the output.

## Security

- Secrets in `state/.env`, loaded as environment variables. Never in workspace, never in code.
- File tools restricted to workspace/ paths. A path is resolved and refused if it lands outside workspace/, `..` included.
- `runtime/blocklist.py` patterns checked BEFORE tool permission checking. No override.
- `runtime/redaction.py` strips API key patterns from the text of every outbound message; attached files are sent unchanged.
- The container is the trust boundary, not workspace path restrictions. Document this honestly.

## Git

- Tag releases: `v0.1.0`, `v0.1.1`.
- Semver, pre-1.0: minor when a released config key, command, file layout, Protocol or skill contract changes or the upgrade needs operator action; patch for everything else.
- Never commit `state/`, `backups/`, `workspace/` contents (except templates/).

## Docker

- Multi-stage Dockerfile. Builder installs deps, slim final stage.
- Base image pinned to digest.
- `tzdata` in final image.
- BuildKit required.
- Log driver: `json-file`, `max-size: 10m`, `max-file: 3`.
- Compose service name: `faffmonkey`.

## What Not To Do

- Don't add a web UI. CLI, Telegram, and Discord are the interfaces.
- Don't add vector embeddings to `src/faffmonkey/`; that's the memory-search skill.
- Don't add MCP. Skills call APIs directly.
- Don't add a plugin loader. Config names a seam implementation by module path, imported only from `extensions.`, `contrib.` or `faffmonkey.seams.`.
- Don't add any validation framework. Dataclasses + manual checks.
- Don't add click or typer. Use argparse.
- Don't add any dependency without confirming it's required and that stdlib can't do it.

## Testing Safety

Never point any faff command at the repo directory (`--path .`, `--base-dir .`, or `FAFF_HOME` set to the repo). Data defaults to `$FAFF_HOME` (`~/.faffmonkey`); for manual testing use a throwaway data root, e.g. `FAFF_HOME=/tmp/test-faff .venv/bin/python bin/faff init`.

## Context

docs/architecture.md is the source of truth for how the system works and must be updated in the same change as any behaviour it describes. This file is the source of truth for how to write the code. When in doubt, read the architecture doc and the code. When they disagree, the code is right and the doc gets fixed.
