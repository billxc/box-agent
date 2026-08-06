"""BaseCLIProcess — shared subprocess-per-turn infrastructure."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
from pathlib import Path
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from boxagent.agent.callback import AgentCallback

if TYPE_CHECKING:
    from boxagent.agent_env import AgentEnv

logger = logging.getLogger(__name__)


@dataclass
class _QueuedTurn:
    message: str
    callback: AgentCallback
    model_override: str
    chat_id: str
    append_system_prompt: str
    env: AgentEnv | None
    completion: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False


@dataclass
class BaseCLIProcess:
    """Base class for CLI-based AI backends.

    Provides the serial message queue, state machine, cancel/reset/stop
    lifecycle, and subprocess management. Subclasses implement:

    - ``_build_args()`` — construct the CLI command for a turn
    - ``_parse_event()`` — interpret one parsed JSON event from stdout
    - ``_on_thread_id()`` — extract and store the session/thread id
    """

    workspace: str
    session_id: str | None = None
    model: str = ""
    agent: str = ""
    bot_name: str = ""
    yolo: bool = False
    state: Literal["idle", "busy", "dead"] = "idle"
    supports_session_persistence: bool = field(
        default=True, init=False, repr=False
    )
    supports_fork: bool = field(
        default=False, init=False, repr=False
    )
    _process: asyncio.subprocess.Process | None = field(
        default=None, repr=False
    )
    _cancelled: bool = field(default=False, repr=False)
    _idle_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    _queue: asyncio.Queue[_QueuedTurn] = field(default_factory=asyncio.Queue, repr=False)
    _queue_task: asyncio.Task | None = field(default=None, repr=False)
    _pending_turns: list[_QueuedTurn] = field(default_factory=list, repr=False)
    _active_turn: _QueuedTurn | None = field(default=None, repr=False)
    _stopping: bool = field(default=False, init=False, repr=False)
    last_turn_failed: bool = field(default=False, init=False, repr=False)
    last_turn_error: str = field(default="", init=False, repr=False)
    _turn_error_detail: str = field(default="", init=False, repr=False)

    def __post_init__(self):
        self._idle_event.set()

    def start(self):
        """Start the message processing loop."""
        self._queue_task = asyncio.create_task(self._process_queue())

    async def send(self, message: str, callback: AgentCallback, model: str = "", chat_id: str = "", append_system_prompt: str = "", env: AgentEnv | None = None):
        """Enqueue a message. Returns when the turn completes."""
        if self.state == "dead" or self._stopping:
            raise RuntimeError(f"{type(self).__name__} is dead")
        turn = _QueuedTurn(
            message=message,
            callback=callback,
            model_override=model,
            chat_id=chat_id,
            append_system_prompt=append_system_prompt,
            env=env,
        )
        self._pending_turns.append(turn)
        await self._queue.put(turn)
        await turn.completion.wait()

    async def wait_idle(self):
        """Wait until no turn is in progress."""
        await self._idle_event.wait()

    async def cancel(self):
        """Cancel the current turn and wait until it cannot spawn or emit."""
        turn = self._active_turn
        if turn is None and self._pending_turns:
            turn = self._pending_turns[0]
        if turn is not None:
            turn.cancelled = True
        self._cancelled = True
        await self._terminate_process()
        if (
            turn is not None
            and not turn.completion.is_set()
            and self._queue_task is not asyncio.current_task()
        ):
            await turn.completion.wait()
        self.state = "idle"
        self._idle_event.set()

    async def _terminate_process(self) -> None:
        process = self._process
        if process is None or process.returncode is not None:
            return
        process_id = process.pid
        if sys.platform == "win32":
            # Windows 普通 kill 留子进程，优先终止整棵进程树。
            try:
                taskkill_process = await asyncio.create_subprocess_exec(
                    "taskkill", "/PID", str(process_id), "/T", "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(taskkill_process.wait(), timeout=5.0)
            except Exception:
                process.kill()
        else:
            try:
                os.killpg(os.getpgid(process_id), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            if sys.platform == "win32":
                process.kill()
            else:
                try:
                    os.killpg(os.getpgid(process_id), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    process.kill()

    async def reset_session(self):
        """Cancel any active turn and drop session continuity."""
        await self.cancel()
        self.session_id = None

    async def fork_and_send(
        self, source_session_id, message, callback,
        *, model="", env=None,
    ) -> str:
        """Default: backends without fork raise. Override in subclass."""
        raise NotImplementedError(
            f"{type(self).__name__} does not support session fork "
            f"(supports_fork={self.supports_fork})"
        )

    async def stop(self):
        """Stop the worker and complete every enqueued caller."""
        if self.state == "dead":
            return
        self._stopping = True
        owned_turns = list(self._pending_turns)
        if self._active_turn is not None:
            owned_turns.append(self._active_turn)
        for turn in owned_turns:
            turn.cancelled = True
        self._cancelled = True

        await self._terminate_process()
        queue_task = self._queue_task
        if queue_task is not None and queue_task is not asyncio.current_task():
            queue_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await queue_task

        while True:
            try:
                queued_turn = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            queued_turn.cancelled = True
            owned_turns.append(queued_turn)

        for turn in owned_turns:
            if not turn.completion.is_set():
                turn.completion.set()
        self._pending_turns.clear()
        self._active_turn = None
        self._queue_task = None
        self.state = "dead"
        self._idle_event.set()

    async def _wait_process(self):
        if self._process:
            await self._process.wait()

    async def _process_queue(self):
        """Consume messages serially, spawning a process per turn."""
        while True:
            try:
                turn = await self._queue.get()
            except asyncio.CancelledError:
                return

            with contextlib.suppress(ValueError):
                self._pending_turns.remove(turn)
            self._active_turn = turn
            self._idle_event.clear()
            self.state = "busy"
            self._cancelled = turn.cancelled
            self.last_turn_failed = False
            self.last_turn_error = ""
            self._turn_error_detail = ""

            try:
                if not turn.cancelled:
                    await self._execute_turn(
                        turn.message,
                        turn.callback,
                        turn.model_override,
                        turn.chat_id,
                        turn.append_system_prompt,
                        env=turn.env,
                    )
            except Exception as error:
                if self.last_turn_failed:
                    logger.exception("Error callback delivery failed")
                else:
                    self.last_turn_failed = True
                    self.last_turn_error = f"Turn failed: {error}"
                    logger.exception("Error during turn execution")
                    if not turn.cancelled:
                        try:
                            await turn.callback.on_error(self.last_turn_error)
                        except Exception:
                            logger.exception("Error callback delivery failed")
            finally:
                self.state = "idle"
                self._process = None
                self._active_turn = None
                self._idle_event.set()
                turn.completion.set()

    # --- Subclass hooks ---

    def _build_args(self, message: str, model: str, chat_id: str, append_system_prompt: str = "", env: AgentEnv | None = None) -> list[str]:
        """Return the full argv list for this turn. Must be overridden."""
        raise NotImplementedError

    async def _parse_event(self, event: dict, callback: AgentCallback) -> None:
        """Handle one parsed JSON event from stdout. Must be overridden."""
        raise NotImplementedError

    @property
    def _backend_label(self) -> str:
        """Short name for log messages."""
        return "cli"

    def _stdin_input(self, message: str) -> str | None:
        """Return text to pipe into stdin, or None to use DEVNULL.

        Override in subclass when the CLI expects prompt via stdin
        (e.g. ``codex exec -``).
        """
        return None

    def _extra_env(self, chat_id: str) -> dict[str, str] | None:
        """Extra environment variables for the subprocess. Override in subclass."""
        return None

    def _record_turn_error_detail(self, detail: str) -> None:
        cleaned = detail.strip()
        if not cleaned:
            return
        if not self._turn_error_detail:
            self._turn_error_detail = cleaned
            return
        if cleaned not in self._turn_error_detail:
            self._turn_error_detail = f"{self._turn_error_detail}\n{cleaned}"

    @staticmethod
    def _resolve_windows_node_shim(resolved: str) -> list[str] | None:
        """Bypass npm .CMD shims for known Node CLIs on Windows.

        npm-generated batch shims forward args via ``%*``. Multi-line prompt
        arguments get truncated at the first newline, which breaks BoxAgent's
        injected context blocks. Resolve known shims to their underlying
        ``node <cli.js>`` entrypoint instead.
        """
        path = Path(resolved)
        name = path.name.lower()

        rel_cli_parts: tuple[str, ...] | None = None
        if name == "claude.cmd":
            rel_cli_parts = ("node_modules", "@anthropic-ai", "claude-code", "cli.js")
        elif name == "codex.cmd":
            rel_cli_parts = ("node_modules", "@openai", "codex", "bin", "codex.js")
        else:
            return None

        cli_js = path.parent.joinpath(*rel_cli_parts)
        if not cli_js.exists():
            return None

        node_exe = path.parent / "node.exe"
        if node_exe.exists():
            node = str(node_exe)
        else:
            node = shutil.which("node") or "node"

        return [node, str(cli_js)]

    @staticmethod
    def _resolve_args(args: list[str]) -> list[str]:
        """Resolve the command in args[0] to a full path on Windows.

        For npm Node CLIs, avoid ``.CMD`` shims and invoke ``node cli.js``
        directly so multi-line prompt arguments survive intact.
        """
        if sys.platform == "win32" and args:
            resolved = shutil.which(args[0])
            if resolved:
                shim_args = BaseCLIProcess._resolve_windows_node_shim(resolved)
                if shim_args:
                    return shim_args + args[1:]
                return [resolved] + args[1:]
        return args

    # --- Shared execution ---

    async def _execute_turn(self, message: str, callback: AgentCallback, model_override: str = "", chat_id: str = "", append_system_prompt: str = "", env: AgentEnv | None = None):
        """Spawn a CLI process for one turn, stream-parse JSONL/NDJSON output."""
        effective_model = model_override or self.model
        args = self._build_args(message, effective_model, chat_id, append_system_prompt=append_system_prompt, env=env)

        logger.debug("%s args: %s", self._backend_label, args)

        proc_env: dict[str, str] | None = None
        extra = self._extra_env(chat_id)
        if extra:
            import os
            proc_env = {**os.environ, **extra}

        stdin_text = self._stdin_input(message)
        stdin_mode = asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL

        self._process = await asyncio.create_subprocess_exec(
            *self._resolve_args(args),
            stdin=stdin_mode,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workspace,
            env=proc_env,
            limit=10 * 1024 * 1024,
            start_new_session=(sys.platform != "win32"),
        )

        if self._active_turn is not None and self._active_turn.cancelled:
            await self._terminate_process()
            return

        if stdin_text is not None and self._process.stdin:
            self._process.stdin.write(stdin_text.encode())
            self._process.stdin.close()

        assert self._process.stdout is not None  # PIPE ensured above
        async for line in self._process.stdout:
            if self._active_turn is not None and self._active_turn.cancelled:
                break
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            await self._parse_event(event, callback)

        await self._process.wait()

        if self._active_turn is not None and self._active_turn.cancelled:
            return

        stderr_out = b""
        try:
            if self._process.stderr is not None:
                stderr_out = await self._process.stderr.read()
        except Exception:
            pass

        stderr_text = stderr_out.decode(errors="replace").strip()
        detail_parts: list[str] = []
        if self._turn_error_detail:
            detail_parts.append(self._turn_error_detail.strip())
        if stderr_text:
            compact_stderr = stderr_text[:500]
            if not any(
                compact_stderr == part
                or compact_stderr in part
                or part in compact_stderr
                for part in detail_parts
            ):
                detail_parts.append(compact_stderr)

        error_message = ""
        if self._process.returncode and self._process.returncode != 0:
            error_message = f"{self._backend_label} exit code {self._process.returncode}"
            if detail_parts:
                error_message += f": {' | '.join(detail_parts)}"
        elif detail_parts:
            error_message = f"{self._backend_label} error: {' | '.join(detail_parts)}"

        if error_message:
            self.last_turn_failed = True
            self.last_turn_error = error_message
            await callback.on_error(error_message)
