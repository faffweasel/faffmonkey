import argparse
import fcntl
import json
import logging
import signal
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING
from uuid import uuid4

# input() only offers line editing (backspace, arrows, history) once the
# readline module has been imported.
try:
    import readline  # noqa: F401
except ImportError:
    pass

from faffmonkey.cli.init import run_init
from faffmonkey.cli.status import ChannelState
from faffmonkey.config import ConfigError, data_root
from faffmonkey.types import InboundMessage, OutboundMessage
from faffmonkey.wiring import WiringError

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from faffmonkey.runtime.loop import AgentLoop
    from faffmonkey.runtime.scheduler import Scheduler
    from faffmonkey.seams.channel import Channel
    from faffmonkey.wiring import Runtime


def _state_dir_arg(value: str | None) -> Path:
    return Path(value).resolve() if value else data_root() / "state"


def _workspace_dir_arg(value: str | None) -> Path:
    return Path(value).resolve() if value else data_root() / "workspace"


def _base_dir_arg(value: str | None) -> Path:
    return Path(value).resolve() if value else data_root()


def _check_config_exists(state_dir: Path) -> bool:
    config_path = state_dir / "config.json"
    if not config_path.exists():
        print('No config found. Run "faff init" to get started.')
        return False
    return True


def _check_provider_configured(state_dir: Path) -> bool:
    config_path = state_dir / "config.json"
    try:
        with open(config_path) as f:
            config = json.load(f)
    except (json.JSONDecodeError, OSError):
        print('Invalid config. Run "faff init" to recreate.')
        return False

    models = config.get("models", {})
    if not models or "main" not in models:
        print('No LLM provider configured. Run "faff setup provider".')
        return False

    main = models["main"]
    if not main.get("provider") or not main.get("model"):
        print('No LLM provider configured. Run "faff setup provider".')
        return False
    return True


def _require_config(state_dir: Path) -> bool:
    if not _check_config_exists(state_dir):
        return False
    if not _check_provider_configured(state_dir):
        return False
    return True


def cmd_init(args: argparse.Namespace) -> None:
    base_path = _base_dir_arg(args.path)
    run_init(base_path)


def cmd_setup(args: argparse.Namespace) -> None:
    state_dir = _state_dir_arg(args.state_dir)
    if not (state_dir / "config.json").exists():
        print('No config found. Run "faff init" first.')
        sys.exit(1)

    if args.setup_command == "provider":
        from faffmonkey.cli.setup_provider import run_setup_provider
        run_setup_provider(state_dir)
    elif args.setup_command == "search":
        from faffmonkey.cli.setup_search import run_setup_search
        run_setup_search(state_dir)
    elif args.setup_command == "telegram":
        from faffmonkey.cli.setup_telegram import run_setup_telegram
        run_setup_telegram(state_dir)
    elif args.setup_command == "discord":
        from faffmonkey.cli.setup_discord import run_setup_discord
        run_setup_discord(state_dir)
    elif args.setup_command == "voice":
        from faffmonkey.cli.setup_voice import run_setup_voice
        run_setup_voice(state_dir)
    elif args.setup_command == "embeddings":
        from faffmonkey.cli.setup_embeddings import run_setup_embeddings
        run_setup_embeddings(state_dir)
    else:
        print(f'Setup command "{args.setup_command}" is not yet implemented.')
        sys.exit(1)


def _build_agent_loop(
    runtime: "Runtime", state_dir: Path, workspace_dir: Path, channel: "Channel",
    *, allow_overflow: bool, debug: bool = False, channel_id: str = "cli",
    on_activity: Callable[[str], None] | None = None,
) -> "AgentLoop":
    from faffmonkey.runtime.bootstrap import BootstrapResult, load_bootstrap
    from faffmonkey.runtime.loop import AgentLoop
    from faffmonkey.runtime.scheduler import main_session_lock
    from faffmonkey.runtime.session import MAIN_SESSION_KEY
    from faffmonkey.runtime.tools import ToolRegistry

    tool_registry = ToolRegistry(
        workspace=workspace_dir,
        permissions=runtime.config.tool_permissions,
        shell_preapproved=runtime.config.shell_preapproved,
        can_request_approval=True,
        tz=str(runtime.config.timezone),
        search_provider=runtime.search_provider,
        state_dir=state_dir,
        memory_limits=runtime.config.memory.limits,
        resolve_provider=runtime.resolve_provider,
        config=runtime.config,
    )

    # Rebuilt per turn so the clock, daily logs and
    # MEMORY.md keep advancing in a long-running process.
    def bootstrap_for_turn() -> BootstrapResult:
        return load_bootstrap(
            workspace_dir, runtime.config, mode="full",
            tools=tool_registry.offered(),
        )

    bootstrap = bootstrap_for_turn()
    return AgentLoop(
        resolve_provider=runtime.resolve_provider,
        config=runtime.config,
        channel=channel,
        system_prompt=bootstrap.text,
        reminder=bootstrap.reminder,
        context_window=runtime.config.resolve_model("conversation").context_window,
        system_prompt_fn=bootstrap_for_turn,
        db_path=state_dir / "sessions.db",
        state_dir=state_dir,
        channel_id=channel_id,
        # Every interactive channel joins the same conversation under its lock.
        session_key=MAIN_SESSION_KEY,
        session_lock=main_session_lock(state_dir),
        tool_registry=tool_registry,
        workspace=workspace_dir,
        debug=debug,
        allow_overflow=allow_overflow,
        bootstrap_file_tokens=bootstrap.file_tokens,
        on_activity=on_activity,
        transcriber=runtime.transcriber,
        synthesiser=runtime.synthesiser,
    )


def cmd_chat(args: argparse.Namespace) -> None:
    state_dir = _state_dir_arg(args.state_dir)
    workspace_dir = _workspace_dir_arg(args.workspace_dir)
    if not _require_config(state_dir):
        sys.exit(1)

    from faffmonkey.seams.channel_cli import CLIChannel
    from faffmonkey.wiring import wire

    # wiring's workspace is the directory containing extensions/, i.e. the
    # project base, not the agent workspace
    runtime = wire(state_dir, workspace=state_dir.parent)
    loop = _build_agent_loop(
        runtime, state_dir, workspace_dir, CLIChannel(),
        debug=args.debug, allow_overflow=args.allow_overflow,
    )

    from faffmonkey import __version__
    print(f"faffmonkey v{__version__} — {runtime.config.models['main'].model}")
    print("Type /help for commands. Ctrl+C to exit.\n")
    try:
        loop.run()
    except KeyboardInterrupt:
        pass
    print("\nBye.")


@dataclass
class _RunChannel:
    name: str
    channel: "Channel"
    runtime: "Runtime"
    state_dir: Path
    workspace_dir: Path
    scheduler: "Scheduler"
    allow_overflow: bool
    stopping: Event
    report: Callable[[str, ChannelState], None]
    ready: bool = False
    up_at: float | None = None
    up_for: float = 0
    retrying: bool = False
    down_since: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)

    def start(self) -> None:
        from faffmonkey.runtime.scheduler import utc_now_iso

        self.channel.start()
        if self.channel.is_closed() or self.stopping.is_set():
            return
        with self.lock:
            self.up_at = time.monotonic()
            self.ready = True
        self.down_since = ""
        self.report(self.name, ChannelState("up", utc_now_iso()))
        if self.retrying:
            logger.info("channel %r is up", self.name)

    def stop(self) -> None:
        with self.lock:
            if self.up_at is not None:
                self.up_for = time.monotonic() - self.up_at
                self.up_at = None
            self.ready = False
        self.channel.stop()

    def receive(self) -> InboundMessage | None:
        return self.channel.receive()

    def is_allowed(self, sender_id: str) -> bool:
        return self.channel.is_allowed(sender_id)

    def is_closed(self) -> bool:
        return self.stopping.is_set() or self.channel.is_closed()

    def send(self, message: OutboundMessage) -> None:
        # A loaded target stays present while down, so the scheduler retains
        # its delivery instead of treating it as a permanent config failure.
        with self.lock:
            if not self.ready or self.channel.is_closed():
                raise RuntimeError(f"channel {self.name!r} is down")
            channel = self.channel
        channel.send(message)

    def run(self, loop: "AgentLoop") -> None:
        from faffmonkey.runtime.scheduler import utc_now_iso
        from faffmonkey.wiring import _build_channel

        delay = 10
        while not self.stopping.is_set():
            error = ""
            try:
                if self.retrying:
                    self.channel = _build_channel(
                        self.runtime.config, self.name, self.workspace_dir, self.state_dir.parent,
                    )
                    loop = _build_agent_loop(
                        self.runtime, self.state_dir, self.workspace_dir, self,
                        channel_id=self.name, allow_overflow=self.allow_overflow,
                        on_activity=self.scheduler.note_activity,
                    )
                loop.run()
            except Exception as exc:
                error = str(exc)
            with self.lock:
                self.ready = False
            if self.stopping.is_set():
                return
            if self.up_for >= 300:
                delay = 10
            self.up_for = 0
            if not self.down_since:
                self.down_since = utc_now_iso()
            self.report(self.name, ChannelState("down", self.down_since, error))
            detail = f" ({error})" if error else ""
            logger.warning("channel %r is down%s, retrying in %ds", self.name, detail, delay)
            self.retrying = True
            if self.stopping.wait(delay):
                return
            delay = min(delay * 2, 300)


def cmd_run(args: argparse.Namespace) -> None:
    state_dir = _state_dir_arg(args.state_dir)
    workspace_dir = _workspace_dir_arg(args.workspace_dir)
    if not (state_dir / "config.json").exists():
        print(
            "No config found. Run: "
            "docker compose run --rm faffmonkey faff init"
        )
        sys.exit(1)
    if not _check_provider_configured(state_dir):
        sys.exit(1)

    from faffmonkey.wiring import _build_channels, wire

    base_dir = state_dir.parent
    runtime = wire(state_dir, workspace=base_dir)
    logging.basicConfig(
        level=runtime.config.log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    # Polling requests otherwise produce an INFO line every few seconds.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    from faffmonkey.runtime.scheduler import Scheduler, load_jobs

    with (state_dir / "run.lock").open("a+") as run_lock:
        try:
            fcntl.flock(run_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise WiringError("faff run is already running against this data root") from None
        run_id = uuid4().hex
        run_lock.seek(0)
        run_lock.truncate()
        run_lock.write(run_id)
        run_lock.flush()
        states = {
            name: ChannelState("starting")
            for name, channel in runtime.config.channels.items() if channel.enabled
        }
        state_path = state_dir / "run-channels.json"
        state_path.write_text(json.dumps({
            "run_id": run_id,
            "channels": {name: asdict(state) for name, state in states.items()},
        }) + "\n")
        state_lock = threading.Lock()

        def report(name: str, state: ChannelState) -> None:
            with state_lock:
                states[name] = state
                temporary = state_path.with_suffix(".tmp")
                temporary.write_text(json.dumps({
                    "run_id": run_id,
                    "channels": {key: asdict(value) for key, value in states.items()},
                }) + "\n")
                temporary.replace(state_path)

        channels = _build_channels(
            runtime.config, workspace_dir, base_dir,
            on_failure=lambda name, error: report(name, ChannelState("not loaded", error=error)),
        )
        if not channels:
            logger.info("No channel loaded.")
        stopping = Event()
        scheduler = Scheduler(
            config=runtime.config, workspace=workspace_dir, state_dir=state_dir,
            resolve_provider=runtime.resolve_provider, channels={},
            search_provider=runtime.search_provider,
        )
        runners = [
            _RunChannel(name, channel, runtime, state_dir, workspace_dir, scheduler,
                        args.allow_overflow, stopping, report)
            for name, channel in channels
        ]
        scheduler.channels.update({runner.name: runner for runner in runners})
        jobs = load_jobs(workspace_dir)
        if jobs:
            logger.info("Cron scheduler: %d active job(s)", sum(j.enabled for j in jobs))
        scheduler.prepare()
        cron_thread = threading.Thread(target=scheduler.start, daemon=True)
        channel_threads: list[threading.Thread] = []

        def request_shutdown(signum: int, frame: object) -> None:
            stopping.set()

        previous = {
            sig: signal.signal(sig, request_shutdown) for sig in (signal.SIGTERM, signal.SIGINT)
        }
        try:
            cron_thread.start()
            for runner in runners:
                logger.info("Starting channel: %s", runner.name)
                loop = _build_agent_loop(
                    runtime, state_dir, workspace_dir, runner, channel_id=runner.name,
                    allow_overflow=args.allow_overflow, on_activity=scheduler.note_activity,
                )
                thread = threading.Thread(
                    target=runner.run, args=(loop,), daemon=True, name=f"channel-{runner.name}",
                )
                thread.start()
                channel_threads.append(thread)
            stopping.wait()
        finally:
            stopping.set()
            scheduler.stop_and_wait(timeout=15)
            cron_thread.join(timeout=5)
            for runner in runners:
                try:
                    runner.stop()
                except Exception:
                    logger.exception("failed to stop channel %r", runner.name)
            for thread in channel_threads:
                thread.join(timeout=5)
            for sig, handler in previous.items():
                signal.signal(sig, handler)


def cmd_status(args: argparse.Namespace) -> None:
    state_dir = _state_dir_arg(args.state_dir)
    workspace_dir = _workspace_dir_arg(args.workspace_dir)
    # A fresh init writes a config with an empty models block, so check
    # the provider too, not only that the file exists.
    if not _require_config(state_dir):
        sys.exit(1)
    from faffmonkey.cli.status import run_status
    run_status(state_dir, workspace_dir)


def cmd_doctor(args: argparse.Namespace) -> None:
    base = _base_dir_arg(args.base_dir)
    from faffmonkey.cli.doctor import run_doctor
    sys.exit(run_doctor(base))


def cmd_cron(args: argparse.Namespace) -> None:
    state_dir = _state_dir_arg(args.state_dir)
    workspace_dir = _workspace_dir_arg(args.workspace_dir)

    if not _require_config(state_dir):
        sys.exit(1)

    if args.cron_command == "list":
        from faffmonkey.cli.cron import run_cron_list
        run_cron_list(state_dir, workspace_dir)

    elif args.cron_command == "run":
        from faffmonkey.cli.cron import run_cron_run
        sys.exit(run_cron_run(state_dir, workspace_dir, args.job_id))

    elif args.cron_command == "history":
        from faffmonkey.config import load_config
        from faffmonkey.cli.cron import run_cron_history
        run_cron_history(
            state_dir, args.job_id,
            tz=load_config(state_dir / "config.json").timezone,
        )

    else:
        print("Usage: faff cron [list|run <jobId>|history <jobId>]")
        sys.exit(1)


def cmd_export(args: argparse.Namespace) -> None:
    state_dir = _state_dir_arg(args.state_dir)
    if args.list:
        from faffmonkey.cli.export import run_export_list
        from faffmonkey.config import load_config
        config = load_config(state_dir / "config.json")
        sys.exit(run_export_list(state_dir, config.timezone, config.memory.retain_days))

    from faffmonkey.cli.export import run_export
    sys.exit(run_export(state_dir, args.session, args.format, args.output))


def cmd_skill(args: argparse.Namespace) -> None:
    workspace_dir = _workspace_dir_arg(args.workspace_dir)

    if args.skill_command == "install":
        from faffmonkey.cli.skill import run_skill_install
        sys.exit(run_skill_install(workspace_dir, args.name, force=args.force))
    elif args.skill_command == "list":
        from faffmonkey.cli.skill import run_skill_list
        sys.exit(run_skill_list(workspace_dir))
    else:
        print("Usage: faff skill [install <name> [--force] | list]")
        sys.exit(1)


def cmd_backup(args: argparse.Namespace) -> None:
    base = _base_dir_arg(args.base_dir)
    from faffmonkey.cli.backup import run_backup
    sys.exit(run_backup(base))


def cmd_restore(args: argparse.Namespace) -> None:
    base = _base_dir_arg(args.base_dir)
    from faffmonkey.cli.backup import run_restore
    sys.exit(run_restore(base, args.snapshot, force=args.force))


def cmd_update(args: argparse.Namespace) -> None:
    base = _base_dir_arg(args.base_dir)
    from faffmonkey.cli.update import run_update
    sys.exit(run_update(base))


def cmd_update_extension(args: argparse.Namespace) -> None:
    base = _base_dir_arg(args.base_dir)
    from faffmonkey.cli.update import run_update_extension
    sys.exit(run_update_extension(base, args.name))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="faff",
        description="faffmonkey: a minimal, self-hosted personal AI agent",
    )
    parser.add_argument(
        "--debug", action="store_true", default=False,
        help="show tracebacks instead of a one-line error",
    )
    sub = parser.add_subparsers(dest="command")

    init_parser = sub.add_parser("init", help="initialise project structure")
    init_parser.add_argument(
        "--path", default=None, help="data root (default: $FAFF_HOME, i.e. ~/.faffmonkey)"
    )

    setup_parser = sub.add_parser("setup", help="configure components")
    setup_parser.add_argument(
        "setup_command",
        help="component to set up (provider, search, telegram, discord, voice, embeddings)",
    )
    setup_parser.add_argument(
        "--state-dir", default=None, help="state directory (default: $FAFF_HOME/state)"
    )

    chat_parser = sub.add_parser("chat", help="interactive chat session")
    chat_parser.add_argument(
        "--state-dir", default=None, help="state directory (default: $FAFF_HOME/state)"
    )
    chat_parser.add_argument(
        "--workspace-dir", default=None,
        help="workspace directory (default: $FAFF_HOME/workspace)",
    )
    chat_parser.add_argument(
        "--debug", action="store_true", default=argparse.SUPPRESS,
        help="log LLM request/response shape to stderr",
    )
    chat_parser.add_argument(
        "--allow-overflow", action="store_true", default=False,
        help="skip bootstrap context budget check",
    )

    run_parser = sub.add_parser("run", help="start all channels, cron, and heartbeat")
    run_parser.add_argument(
        "--state-dir", default=None, help="state directory (default: $FAFF_HOME/state)"
    )
    run_parser.add_argument(
        "--workspace-dir", default=None,
        help="workspace directory (default: $FAFF_HOME/workspace)",
    )
    run_parser.add_argument(
        "--allow-overflow", action="store_true", default=False,
        help="skip bootstrap context budget check",
    )

    status_parser = sub.add_parser("status", help="runtime status and recent activity")
    status_parser.add_argument(
        "--state-dir", default=None, help="state directory (default: $FAFF_HOME/state)"
    )
    status_parser.add_argument(
        "--workspace-dir", default=None,
        help="workspace directory (default: $FAFF_HOME/workspace)",
    )

    doctor_parser = sub.add_parser("doctor", help="diagnose misconfigurations")
    doctor_parser.add_argument(
        "--base-dir", default=None, help="data root (default: $FAFF_HOME, i.e. ~/.faffmonkey)"
    )

    cron_parser = sub.add_parser("cron", help="cron job management")
    cron_parser.add_argument(
        "--state-dir", default=None, help="state directory (default: $FAFF_HOME/state)"
    )
    cron_parser.add_argument(
        "--workspace-dir", default=None,
        help="workspace directory (default: $FAFF_HOME/workspace)",
    )
    cron_sub = cron_parser.add_subparsers(dest="cron_command")
    cron_sub.add_parser("list", help="list all cron jobs")
    run_cron = cron_sub.add_parser("run", help="manually trigger a cron job")
    run_cron.add_argument("job_id", help="job ID to run")
    history = cron_sub.add_parser("history", help="show run history for a job")
    history.add_argument("job_id", help="job ID to show history for")

    export_parser = sub.add_parser("export", help="export conversation history")
    export_selection = export_parser.add_mutually_exclusive_group()
    export_selection.add_argument("--list", action="store_true", help="list every session")
    export_selection.add_argument(
        "--session", default=None, help="session ID to export (default: active main session)"
    )
    export_parser.add_argument(
        "--format", choices=["json", "openai"], default="openai",
        help="output format (default: openai)",
    )
    export_parser.add_argument(
        "--output", default=None, help="output file path (default: stdout)"
    )
    export_parser.add_argument(
        "--state-dir", default=None, help="state directory (default: $FAFF_HOME/state)"
    )

    skill_parser = sub.add_parser("skill", help="install and list contrib skills")
    skill_parser.add_argument(
        "--workspace-dir", default=None,
        help="workspace directory (default: $FAFF_HOME/workspace)",
    )
    skill_sub = skill_parser.add_subparsers(dest="skill_command")
    skill_install = skill_sub.add_parser("install", help="install a contrib skill")
    skill_install.add_argument("name", help="skill name from contrib/skills/")
    skill_install.add_argument(
        "--force", action="store_true", default=False,
        help="overwrite a locally modified install",
    )
    skill_sub.add_parser("list", help="list installed and available skills")

    backup_parser = sub.add_parser("backup", help="backup state to tarball")
    backup_parser.add_argument(
        "--base-dir", default=None, help="data root (default: $FAFF_HOME, i.e. ~/.faffmonkey)"
    )

    restore_parser = sub.add_parser("restore", help="restore state from a backup tarball")
    restore_parser.add_argument(
        "snapshot", help="snapshot filename in backups/ under the data root, or an absolute path"
    )
    restore_parser.add_argument(
        "--base-dir", default=None, help="data root (default: $FAFF_HOME, i.e. ~/.faffmonkey)"
    )
    restore_parser.add_argument(
        "--force", action="store_true",
        help="skip snapshotting the current state before overwriting it",
    )

    update_parser = sub.add_parser("update", help="run pre-upgrade migrations")
    update_parser.add_argument(
        "--base-dir", default=None, help="data root (default: $FAFF_HOME, i.e. ~/.faffmonkey)"
    )

    update_ext_parser = sub.add_parser(
        "update-extension", help="update a contrib extension"
    )
    update_ext_parser.add_argument("name", help="extension name to update")
    update_ext_parser.add_argument(
        "--base-dir", default=None, help="data root (default: $FAFF_HOME, i.e. ~/.faffmonkey)"
    )

    return parser


COMMANDS = {
    "init": cmd_init,
    "setup": cmd_setup,
    "chat": cmd_chat,
    "run": cmd_run,
    "status": cmd_status,
    "doctor": cmd_doctor,
    "cron": cmd_cron,
    "export": cmd_export,
    "skill": cmd_skill,
    "backup": cmd_backup,
    "restore": cmd_restore,
    "update": cmd_update,
    "update-extension": cmd_update_extension,
}


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        sys.exit(1)

    try:
        COMMANDS[args.command](args)
    except (WiringError, ConfigError) as e:
        # A misconfiguration is an operator problem, not a crash. The
        # traceback is available under --debug for anyone who wants it.
        if getattr(args, "debug", False):
            raise
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
