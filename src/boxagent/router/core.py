"""Router — auth, command parsing, dispatch to agent."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass, field

from pathlib import Path
from typing import TYPE_CHECKING, Awaitable, Callable

from boxagent.transports.base import Channel, IncomingMessage
from boxagent.agent.protocol import AgentBackend
from boxagent.router.callback import ChannelCallback, log_turn
from boxagent.router.commands.registry import COMMAND_REGISTRY

if TYPE_CHECKING:
    from boxagent.agent.callback import AgentCallback
    from boxagent.agent_env import AgentEnv
    from boxagent.config import CopilotContextTier
    from boxagent.sessions import BaseSessionPool, Storage

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _BackendCommandOutcome:
    stop_requested: bool
    turn_failed: bool
    turn_error: str


@dataclass
class _ExclusiveCommandBarrier:
    message: IncomingMessage
    predecessor_task: asyncio.Task | None = None
    predecessor_barrier: "_ExclusiveCommandBarrier | None" = None
    queued_messages: list[IncomingMessage] = field(default_factory=list)
    completion: asyncio.Event = field(default_factory=asyncio.Event)
    recovery_started: bool = False


@dataclass
class Router:
    backend: AgentBackend
    channel: Channel | None
    allowed_users: list[int]
    storage: "Storage | None" = None
    pool: "BaseSessionPool | None" = None  # if set, used for per-chat dispatch
    bot_name: str = ""
    display_name: str = ""
    config_dir: str = ""
    node_id: str = ""
    local_dir: Path | None = None
    start_time: float = field(default_factory=time.time)
    workspace: str = ""
    extra_skill_dirs: list[str] = field(default_factory=list)
    ai_backend: str = "claude-cli"
    copilot_context_tier: "CopilotContextTier" = "long_context"
    on_backend_switched: Callable[[str, AgentBackend, str], Awaitable[None]] | None = None
    on_activity_change: Callable[[str, dict[str, object]], None] | None = None
    telegram_token: str = ""      # from BotConfig at startup
    passthrough: bool = False     # raw bot: skip context + MCP injection
    _compact_summaries: dict[str, str] = field(default_factory=dict, repr=False)
    _resume_contexts: dict[str, str] = field(default_factory=dict, repr=False)
    _channels: dict[str, Channel] = field(default_factory=dict, repr=False)
    _pending_messages: dict[str, list[IncomingMessage]] = field(default_factory=dict, repr=False)
    _running_chats: set[str] = field(default_factory=set, repr=False)
    _stopped_chats: set[str] = field(default_factory=set, repr=False)
    _dispatch_tasks: dict[str, asyncio.Task] = field(default_factory=dict, repr=False)
    _exclusive_barriers: dict[str, list[_ExclusiveCommandBarrier]] = field(
        default_factory=dict, repr=False,
    )
    _barrier_recovery_tasks: set[asyncio.Task] = field(
        default_factory=set, repr=False,
    )

    def activity_snapshot(self, chat_id: str) -> dict[str, object]:
        """Return Router-authoritative runtime state for one chat."""
        barriers = self._exclusive_barriers.get(chat_id, [])
        if chat_id in self._stopped_chats:
            state = "stopped"
        elif chat_id in self._running_chats or barriers:
            state = "pending"
        else:
            state = "idle"
        queued_messages = list(self._pending_messages.get(chat_id, []))
        for barrier in barriers:
            queued_messages.extend(barrier.queued_messages)
        return {
            "state": state,
            "queued_messages": [message.text for message in queued_messages],
        }

    def _notify_activity(self, chat_id: str) -> None:
        callback = self.on_activity_change
        if callback is None:
            return
        try:
            callback(chat_id, self.activity_snapshot(chat_id))
        except Exception:
            logger.exception("Session activity callback failed for chat_id=%s", chat_id)

    async def cancel_chat(self, chat_id: str) -> bool:
        """Stop only the current turn while preserving queued messages."""
        dispatch_task = self._dispatch_tasks.get(chat_id)
        if dispatch_task is None:
            if self.pool is None:
                # 保留无 pool Router 的旧 /cancel 行为；生产 bot 都有 pool。
                await self.backend.cancel()
                return True
            return False

        self._stopped_chats.add(chat_id)
        self._notify_activity(chat_id)

        active_backend = self.pool.get_active(chat_id) if self.pool else self.backend
        if active_backend is not None:
            await active_backend.cancel()
        elif not dispatch_task.done():
            # 还在等 pool；此时没有 backend 可中断，只取消本轮 Router task。
            dispatch_task.cancel()
        return True

    def _resolve_channel(self, msg: IncomingMessage) -> Channel:
        """Return the channel that should handle this message's replies.

        Raises ``RuntimeError`` if neither the per-msg channel nor the
        default Router channel is configured — a real construction bug
        rather than a runtime fluke (raw bot's web_channel is always
        registered before it sees its first message).
        """
        channel = self._channels.get(msg.channel, self.channel)
        if channel is None:
            raise RuntimeError(
                f"Router '{self.bot_name}' has no channel for {msg.channel!r}"
            )
        return channel

    @contextlib.asynccontextmanager
    async def _acquire_proc(self, chat_id: str):
        """Borrow a backend process for one turn.

        With a pool: acquire(chat_id) → yield → release(chat_id, backend).
        Without one: yield self.backend; no release. Either way callers
        get the same context-managed shape so the dispatch sites don't
        re-implement try/finally.
        """
        pool = self.pool
        if pool is None:
            yield self.backend
            return
        backend = await pool.acquire(chat_id)
        try:
            yield backend
        finally:
            pool.release(chat_id, backend)

    async def handle_message(self, msg: IncomingMessage) -> None:
        try:
            uid = int(msg.user_id)
        except (ValueError, TypeError):
            uid = -1

        logger.debug(
            "Message from user_id=%s (parsed uid=%d), allowed=%s",
            msg.user_id, uid, self.allowed_users,
        )

        channel = self._resolve_channel(msg)

        if not msg.trusted and uid not in self.allowed_users:
            await channel.send_text(
                msg.chat_id,
                "Unauthorized: you are not allowed to use this bot.",
            )
            return

        text = msg.text.strip()
        if not text and not msg.attachments:
            return  # ignore empty messages
        if text.startswith("/"):
            command = text.split()[0].lower()
            spec = COMMAND_REGISTRY.get(command)
            if spec is not None:
                if spec.session_exclusive:
                    await self._run_reserved_exclusive_command(
                        msg, lambda: spec.handler(self, msg, channel),
                    )
                else:
                    await spec.handler(self, msg, channel)
                return

        barriers = self._exclusive_barriers.get(msg.chat_id)
        if barriers:
            barriers[-1].queued_messages.append(msg)
            logger.debug(
                "Buffered message behind command barrier for chat_id=%s",
                msg.chat_id,
            )
            self._notify_activity(msg.chat_id)
            return

        # Router 标记覆盖 queued turn 之间的 pool 释放与重借窗口。
        if msg.chat_id in self._running_chats:
            self._pending_messages.setdefault(msg.chat_id, []).append(msg)
            logger.debug(
                "Buffered message for busy chat_id=%s (%d pending)",
                msg.chat_id, len(self._pending_messages[msg.chat_id]),
            )
            self._notify_activity(msg.chat_id)
            return

        await self._run_chat_activity(msg, lambda: self._dispatch(msg))

    async def _run_reserved_exclusive_command(
        self,
        message: IncomingMessage,
        operation: Callable[[], Awaitable[object]],
    ) -> None:
        """Reserve FIFO position, then run one session-exclusive command."""
        barrier = self._reserve_exclusive_barrier(message)
        delegated_to_recovery = False
        try:
            await self._wait_for_barrier_predecessor(barrier)
            await self._run_chat_activity(
                message,
                lambda: self._run_exclusive_command(
                    message, operation, barrier,
                ),
            )
        except asyncio.CancelledError:
            self._start_barrier_recovery(barrier)
            delegated_to_recovery = True
            raise
        finally:
            if not delegated_to_recovery:
                self._complete_exclusive_barrier(barrier)

    def _reserve_exclusive_barrier(
        self, message: IncomingMessage,
    ) -> _ExclusiveCommandBarrier:
        chat_id = message.chat_id
        barriers = self._exclusive_barriers.setdefault(chat_id, [])
        predecessor_barrier = barriers[-1] if barriers else None
        predecessor_task = None
        if predecessor_barrier is None and chat_id in self._running_chats:
            predecessor_task = self._dispatch_tasks.get(chat_id)
        barrier = _ExclusiveCommandBarrier(
            message=message,
            predecessor_task=predecessor_task,
            predecessor_barrier=predecessor_barrier,
        )
        barriers.append(barrier)
        self._notify_activity(chat_id)
        return barrier

    async def _wait_for_barrier_predecessor(
        self, barrier: _ExclusiveCommandBarrier,
    ) -> None:
        predecessor_barrier = barrier.predecessor_barrier
        if predecessor_barrier is not None:
            await predecessor_barrier.completion.wait()
            return

        predecessor_task = barrier.predecessor_task
        if predecessor_task is None or predecessor_task is asyncio.current_task():
            return
        try:
            await asyncio.shield(predecessor_task)
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            if current_task is not None and current_task.cancelling():
                raise
            # 被观察的 activity 被取消，barrier 仍可继续。
        except Exception:
            # 前一 activity 的调用者负责自己的异常；FIFO 只等它释放。
            pass

    def _start_barrier_recovery(
        self, barrier: _ExclusiveCommandBarrier,
    ) -> None:
        if barrier.recovery_started:
            return
        barrier.recovery_started = True
        recovery_task = asyncio.create_task(self._recover_exclusive_barrier(barrier))
        self._barrier_recovery_tasks.add(recovery_task)
        recovery_task.add_done_callback(self._barrier_recovery_tasks.discard)

    async def _recover_exclusive_barrier(
        self, barrier: _ExclusiveCommandBarrier,
    ) -> None:
        """Drain text reserved behind a cancelled command, without mutation."""
        try:
            await self._wait_for_barrier_predecessor(barrier)
            if barrier.queued_messages:
                await self._run_chat_activity(
                    barrier.message,
                    lambda: self._drain_barrier_messages(barrier),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Queued recovery failed after cancelled exclusive command "
                "for chat_id=%s",
                barrier.message.chat_id,
            )
        finally:
            self._complete_exclusive_barrier(barrier)

    def _complete_exclusive_barrier(
        self, barrier: _ExclusiveCommandBarrier,
    ) -> None:
        chat_id = barrier.message.chat_id
        barriers = self._exclusive_barriers.get(chat_id)
        if barriers is not None:
            try:
                barriers.remove(barrier)
            except ValueError:
                pass
            if not barriers:
                self._exclusive_barriers.pop(chat_id, None)
        barrier.completion.set()
        self._notify_activity(chat_id)

    async def _run_chat_activity(
        self,
        message: IncomingMessage,
        operation: Callable[[], Awaitable[object]],
    ) -> None:
        """Own one chat's activity state and tracked STOP target."""
        chat_id = message.chat_id
        self._stopped_chats.discard(chat_id)
        self._running_chats.add(chat_id)
        current_task = asyncio.current_task()
        if current_task is not None:
            self._dispatch_tasks[chat_id] = current_task
        self._notify_activity(chat_id)
        try:
            await operation()
        finally:
            if self._dispatch_tasks.get(chat_id) is current_task:
                self._dispatch_tasks.pop(chat_id, None)
            self._running_chats.discard(chat_id)
            if chat_id not in self._stopped_chats:
                self._notify_activity(chat_id)

    async def _run_exclusive_command(
        self,
        message: IncomingMessage,
        operation: Callable[[], Awaitable[object]],
        barrier: _ExclusiveCommandBarrier,
    ) -> None:
        """Run a session-exclusive command, then drain its queued text."""
        chat_id = message.chat_id
        operation_error: Exception | None = None
        try:
            await operation()
        except asyncio.CancelledError:
            if chat_id not in self._stopped_chats:
                raise
            logger.info("Stopped exclusive command for chat_id=%s", chat_id)
        except Exception as error:
            operation_error = error

        try:
            await self._drain_barrier_messages(barrier)
        except (Exception, asyncio.CancelledError):
            if operation_error is None:
                raise
            logger.exception(
                "Queued follow-up failed after exclusive command error "
                "for chat_id=%s",
                chat_id,
            )

        if operation_error is not None:
            raise operation_error.with_traceback(operation_error.__traceback__)

    async def _drain_barrier_messages(
        self, barrier: _ExclusiveCommandBarrier,
    ) -> None:
        while True:
            follow_up = self._take_barrier_follow_up(barrier)
            if follow_up is None:
                return
            await self._dispatch(follow_up)

    async def _send_backend_command_turn(
        self,
        message: IncomingMessage,
        prompt: str,
        callback: "AgentCallback",
    ) -> _BackendCommandOutcome:
        """Send one command turn and retain its outcome across pool release."""
        chat_id = message.chat_id
        env = self._build_env(message)
        async with self._acquire_proc(chat_id) as backend:
            await backend.send(prompt, callback, env=env)
            turn_error = (
                backend.last_turn_error
                if isinstance(backend.last_turn_error, str)
                else ""
            )
            return _BackendCommandOutcome(
                stop_requested=chat_id in self._stopped_chats,
                turn_failed=backend.last_turn_failed is True,
                turn_error=turn_error,
            )

    # ---- Dispatch ----

    async def _dispatch(self, msg: IncomingMessage) -> str:
        """Dispatch message to AI backend. Returns collected response text.

        After each turn, drains any messages that were buffered while the
        session was busy and processes them in a follow-up turn.
        """
        chat_id = msg.chat_id
        current_msg = msg
        last_collected = ""

        while True:
            try:
                last_collected = await self._dispatch_one(current_msg)
            except asyncio.CancelledError:
                if chat_id not in self._stopped_chats:
                    raise
                logger.info("Stopped current turn for chat_id=%s", chat_id)

            # Drain pending messages that arrived during this turn
            follow_up = self._take_pending_follow_up(msg)
            if follow_up is None:
                break
            current_msg = follow_up

        return last_collected

    def _take_pending_follow_up(
        self, source_message: IncomingMessage,
    ) -> IncomingMessage | None:
        """Combine and remove messages queued behind an ordinary turn."""
        pending_messages = self._pending_messages.pop(source_message.chat_id, [])
        return self._combine_follow_up(source_message, pending_messages)

    def _take_barrier_follow_up(
        self, barrier: _ExclusiveCommandBarrier,
    ) -> IncomingMessage | None:
        """Combine and remove text reserved behind one command barrier."""
        pending_messages = barrier.queued_messages
        barrier.queued_messages = []
        return self._combine_follow_up(barrier.message, pending_messages)

    def _combine_follow_up(
        self,
        source_message: IncomingMessage,
        pending_messages: list[IncomingMessage],
    ) -> IncomingMessage | None:
        if not pending_messages:
            return None

        chat_id = source_message.chat_id
        self._stopped_chats.discard(chat_id)
        self._notify_activity(chat_id)

        lines = ["[Messages arrived while you were working]"]
        for pending_message in pending_messages:
            lines.append(f"- {pending_message.text}")
        combined_text = "\n".join(lines)

        logger.info(
            "Draining %d buffered message(s) for chat_id=%s",
            len(pending_messages), chat_id,
        )
        return IncomingMessage(
            channel=source_message.channel,
            chat_id=chat_id,
            user_id=source_message.user_id,
            text=combined_text,
            trusted=source_message.trusted,
            channel_info=source_message.channel_info,
        )

    async def _dispatch_one(self, msg: IncomingMessage) -> str:
        """Run a single dispatch turn."""
        chat_id = msg.chat_id
        env = self._build_env(msg)

        # Build system prompt and user message separately
        system_parts = []
        user_parts = []
        model_override = ""

        # Inject session context every turn via --append-system-prompt;
        # the flag is independent of the conversation so it won't be
        # compressed away by context window management.
        # passthrough bots (e.g. "raw") skip all BoxAgent injection so the
        # backend behaves identically to running its CLI standalone.
        used_compact = False
        if not env.passthrough:
            context = self._build_session_context(chat_id, env=env)
            if context:
                system_parts.append(context)

            resume_ctx = self._resume_contexts.get(chat_id, "")
            if resume_ctx:
                system_parts.append(resume_ctx)
                used_resume_ctx = True
            else:
                used_resume_ctx = False

            # Inject compact summary if available (system-level)
            compact_summary = self._compact_summaries.get(chat_id, "")
            if compact_summary:
                system_parts.append(
                    f"[Previous conversation summary]\n{compact_summary}\n"
                    f"[End of summary]\n"
                )
                used_compact = True

        text = msg.text.strip()

        # Parse @model prefix (e.g. "@opus explain this code")
        if text.startswith("@"):
            first_space = text.find(" ")
            if first_space > 0:
                model_override = text[1:first_space]
                text = text[first_space + 1:].strip()

        if text:
            user_parts.append(text)
        for att in msg.attachments:
            user_parts.append(f"[Attached {att.type}: {att.file_path}]")

        append_system_prompt = "\n".join(system_parts)
        prompt = "\n".join(user_parts)

        callback = ChannelCallback(
            channel=self._resolve_channel(msg),
            chat_id=chat_id,
            webhook_name=env.callback_webhook_name(),
        )

        # Acquire a process from the pool (or use the single backend) for the
        # turn. Capture backend state inside the with-block before release clears
        # it (backend.session_id is reset on release; pool keeps a copy though).
        async with self._acquire_proc(chat_id) as backend:
            await callback.start_typing()
            try:
                await backend.send(prompt, callback, model=model_override, chat_id=chat_id, append_system_prompt=append_system_prompt, env=env)
                drain_output = getattr(backend, "drain_output", None)
                if drain_output is not None:
                    await drain_output()
            finally:
                await callback.close()
            turn_failed = backend.last_turn_failed is True
            turn_error = backend.last_turn_error if isinstance(backend.last_turn_error, str) else ""
            proc_sid = backend.session_id

        if used_compact and not turn_failed:
            self._compact_summaries.pop(chat_id, None)
        if used_resume_ctx and not turn_failed:
            # Mirror compact_summary: only consume on success so a
            # failed send leaves the recovered context for retry
            # (yait #18).
            self._resume_contexts.pop(chat_id, None)

        sid = self.pool.get_session_id(chat_id) if self.pool is not None else proc_sid

        if turn_failed:
            logger.warning(
                "Turn failed: bot=%s chat_id=%s session=%s assistant_len=%d error=%s",
                self.bot_name,
                chat_id,
                sid,
                len(callback.collected_text),
                turn_error,
            )
        else:
            logger.info(
                "Turn complete: bot=%s chat_id=%s session=%s assistant_len=%d",
                self.bot_name,
                chat_id,
                sid,
                len(callback.collected_text),
            )

        # Log transcript
        if self.local_dir:
            assistant_text = callback.collected_text
            if turn_failed and not assistant_text and turn_error:
                assistant_text = f"Error: {turn_error}"
            log_turn(
                self.local_dir / "transcripts" / f"{sid or 'unknown'}.jsonl",
                self.bot_name, chat_id, text,
                assistant_text,
            )

        # Persist session after each turn
        if self.storage and sid:
            try:
                save_model = ""
                save_workspace = ""
                if self.pool:
                    save_model = self.pool.get_model(chat_id)
                    save_workspace = self.pool.get_workspace(chat_id)
                self.storage.save_session(
                    self.bot_name, sid,
                    preview=text, backend=self.ai_backend,
                    chat_id=chat_id,
                    model=save_model,
                    workspace=save_workspace,
                )
            except Exception as e:
                logger.warning("Failed to save session: %s", e)

        return callback.collected_text

    # ---- Internal helpers ----

    async def _reset_backend_session(self):
        """Reset session state via the backend Protocol's reset_session."""
        await self.backend.reset_session()

    def _build_env(self, msg: IncomingMessage) -> AgentEnv:
        """Create an AgentEnv snapshot for this message."""
        from boxagent.router.env_builder import build_env
        return build_env(msg, self)

    def _build_session_context(self, chat_id: str = "", env: AgentEnv | None = None) -> str:
        """Build a one-time context block for the first message of a session."""
        from boxagent.router.env_builder import build_session_context
        return build_session_context(chat_id, self, env=env)
