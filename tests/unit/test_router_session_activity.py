"""Router-owned session activity, queue, and intentional stop semantics."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from boxagent.router import Router
from boxagent.sessions import SessionPool
from boxagent.testing.mocks import MockBackend, MockChannel
from boxagent.transports.base import IncomingMessage


def _message(text: str, chat_id: str = "chat-1") -> IncomingMessage:
    return IncomingMessage(
        channel="web",
        chat_id=chat_id,
        user_id="web",
        text=text,
        trusted=True,
    )


def _make_router(backend: MockBackend):
    pool = SessionPool(size=1, bot_name="bot")
    pool.start(lambda: backend)
    channel = MockChannel()
    snapshots: list[tuple[str, dict]] = []
    router = Router(
        backend=backend,
        channel=channel,
        allowed_users=[],
        pool=pool,
        bot_name="bot",
        on_activity_change=lambda chat_id, snapshot: snapshots.append(
            (chat_id, {**snapshot, "queued_messages": list(snapshot["queued_messages"])})
        ),
    )
    router._channels["web"] = channel
    return router, pool, snapshots


async def test_activity_snapshot_tracks_ordered_full_queue_and_combined_follow_up():
    backend = MockBackend(session_id="session-1")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_first_turn(message, callback, **kwargs):
        started.set()
        await release.wait()

    backend.script_handler(slow_first_turn)
    router, pool, snapshots = _make_router(backend)

    dispatch_task = asyncio.create_task(router.handle_message(_message("first")))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert router.activity_snapshot("chat-1") == {
        "state": "pending",
        "queued_messages": [],
    }

    await router.handle_message(_message("second message in full"))
    await router.handle_message(_message("third <script>alert(1)</script>"))
    assert router.activity_snapshot("chat-1") == {
        "state": "pending",
        "queued_messages": [
            "second message in full",
            "third <script>alert(1)</script>",
        ],
    }

    release.set()
    await asyncio.wait_for(dispatch_task, timeout=1)

    assert [send.message for send in backend.sends] == [
        "first",
        "[Messages arrived while you were working]\n"
        "- second message in full\n"
        "- third <script>alert(1)</script>",
    ]
    assert [snapshot["state"] for _, snapshot in snapshots] == [
        "pending", "pending", "pending", "pending", "idle",
    ]
    assert snapshots[3][1]["queued_messages"] == []
    assert router.activity_snapshot("chat-1")["state"] == "idle"
    assert pool.get_active("chat-1") is None


async def test_stop_keeps_queue_and_does_not_release_active_backend_early():
    backend = MockBackend(session_id="session-1")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_first_turn(message, callback, **kwargs):
        started.set()
        await release.wait()

    backend.script_handler(slow_first_turn)
    router, pool, snapshots = _make_router(backend)

    dispatch_task = asyncio.create_task(router.handle_message(_message("first")))
    await asyncio.wait_for(started.wait(), timeout=1)
    await router.handle_message(_message("queued one"))
    await router.handle_message(_message("queued two"))

    assert await router.cancel_chat("chat-1") is True
    assert backend.cancel_count == 1
    assert pool.get_active("chat-1") is backend
    assert router.activity_snapshot("chat-1") == {
        "state": "stopped",
        "queued_messages": ["queued one", "queued two"],
    }

    release.set()
    await asyncio.wait_for(dispatch_task, timeout=1)

    states = [snapshot["state"] for _, snapshot in snapshots]
    stopped_index = states.index("stopped")
    assert states[stopped_index + 1] == "pending"
    assert states[-1] == "idle"
    assert backend.sends[-1].message.endswith("- queued one\n- queued two")


async def test_stop_without_queue_persists_until_next_user_message():
    backend = MockBackend(session_id="session-1")
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_first_turn(message, callback, **kwargs):
        started.set()
        await release.wait()

    backend.script_handler(slow_first_turn)
    router, _pool, snapshots = _make_router(backend)

    dispatch_task = asyncio.create_task(router.handle_message(_message("first")))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert await router.cancel_chat("chat-1") is True
    release.set()
    await asyncio.wait_for(dispatch_task, timeout=1)

    assert router.activity_snapshot("chat-1") == {
        "state": "stopped",
        "queued_messages": [],
    }

    await router.handle_message(_message("restart"))
    assert [snapshot["state"] for _, snapshot in snapshots][-2:] == ["pending", "idle"]
    assert router.activity_snapshot("chat-1")["state"] == "idle"


async def test_intentional_task_cancellation_is_consumed_and_queued_turn_runs():
    backend = MockBackend(session_id="session-1")
    started = asyncio.Event()
    active_task: asyncio.Task | None = None

    async def cancellable_first_turn(message, callback, **kwargs):
        nonlocal active_task
        active_task = asyncio.current_task()
        started.set()
        await asyncio.Event().wait()

    backend.script_handler(cancellable_first_turn)
    original_cancel = backend.cancel

    async def cancel_current_task() -> None:
        await original_cancel()
        assert active_task is not None
        active_task.cancel()

    backend.cancel = cancel_current_task
    router, pool, snapshots = _make_router(backend)

    dispatch_task = asyncio.create_task(router.handle_message(_message("first")))
    await asyncio.wait_for(started.wait(), timeout=1)
    await router.handle_message(_message("queued after stop"))
    assert await router.cancel_chat("chat-1") is True
    await asyncio.wait_for(dispatch_task, timeout=1)

    assert backend.sends[-1].message.endswith("- queued after stop")
    states = [snapshot["state"] for _, snapshot in snapshots]
    assert "stopped" in states
    assert states[-2:] == ["pending", "idle"]
    assert pool.get_active("chat-1") is None


async def test_compact_owns_activity_exclusion_and_stop_then_drains_queue():
    compact_backend = MockBackend(session_id="session-compact")
    follow_up_backend = MockBackend(session_id="session-follow-up")
    compact_started = asyncio.Event()
    compact_task: asyncio.Task | None = None

    async def blocked_compact(message, callback, **kwargs):
        nonlocal compact_task
        compact_task = asyncio.current_task()
        compact_started.set()
        await asyncio.Event().wait()

    compact_backend.script_handler(blocked_compact)
    original_cancel = compact_backend.cancel

    async def cancel_compact() -> None:
        await original_cancel()
        assert compact_task is not None
        compact_task.cancel()

    compact_backend.cancel = cancel_compact
    backends = iter([compact_backend, follow_up_backend])
    pool = SessionPool(size=2, bot_name="bot")
    pool.start(lambda: next(backends))
    pool.set_session_id("chat-1", "session-compact")
    channel = MockChannel()
    snapshots: list[dict[str, object]] = []
    router = Router(
        backend=compact_backend,
        channel=channel,
        allowed_users=[],
        pool=pool,
        bot_name="bot",
        on_activity_change=lambda _chat_id, snapshot: snapshots.append({
            **snapshot,
            "queued_messages": list(snapshot["queued_messages"]),
        }),
    )
    router._channels["web"] = channel

    running_compact = asyncio.create_task(router.handle_message(_message("/compact")))
    await asyncio.wait_for(compact_started.wait(), timeout=1)
    assert router.activity_snapshot("chat-1") == {
        "state": "pending",
        "queued_messages": [],
    }

    await router.handle_message(_message("continue after compact"))
    assert follow_up_backend.sends == []
    assert router.activity_snapshot("chat-1") == {
        "state": "pending",
        "queued_messages": ["continue after compact"],
    }

    assert await router.cancel_chat("chat-1") is True
    await asyncio.wait_for(running_compact, timeout=1)

    assert compact_backend.cancel_count == 1
    assert len(compact_backend.sends) == 1
    assert [send.message for send in follow_up_backend.sends] == [
        "[Messages arrived while you were working]\n- continue after compact",
    ]
    states = [snapshot["state"] for snapshot in snapshots]
    assert "stopped" in states
    assert states[-2:] == ["pending", "idle"]
    assert pool.get_active("chat-1") is None


async def test_compact_stop_rejects_partial_summary_without_clearing_session():
    backend = MockBackend(session_id="session-compact")
    started = asyncio.Event()
    release = asyncio.Event()

    async def cooperative_compact(message, callback, **kwargs):
        await callback.on_stream("partial summary before STOP")
        started.set()
        await release.wait()

    backend.script_handler(cooperative_compact)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-compact")

    compact_task = asyncio.create_task(router.handle_message(_message("/compact")))
    await asyncio.wait_for(started.wait(), timeout=1)
    assert await router.cancel_chat("chat-1") is True
    release.set()
    await asyncio.wait_for(compact_task, timeout=1)

    assert pool.get_session_id("chat-1") == "session-compact"
    assert "chat-1" not in router._compact_summaries
    assert not any(
        text.startswith("Session compacted.")
        for _chat_id, text in router.channel.sent_texts
    )


async def test_compact_failed_turn_rejects_partial_summary_without_clearing_session():
    backend = MockBackend(session_id="session-compact")
    backend.script(["partial summary"])
    backend.fail_next_turn("backend failed after partial output")
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-compact")

    await router.handle_message(_message("/compact"))

    assert pool.get_session_id("chat-1") == "session-compact"
    assert "chat-1" not in router._compact_summaries
    assert any(
        "backend failed after partial output" in text
        for _chat_id, text in router.channel.sent_texts
    )
    assert not any(
        text.startswith("Session compacted.")
        for _chat_id, text in router.channel.sent_texts
    )


async def test_command_callback_failure_drains_queue_and_preserves_original_error():
    backend = MockBackend(session_id="session-compact")
    final_callback_started = asyncio.Event()
    release_final_callback = asyncio.Event()

    async def fail_follow_up(message, callback, **kwargs):
        raise RuntimeError("queued continuation failure")

    async def compact_turn(message, callback, **kwargs):
        await callback.on_stream("complete summary")
        backend.script_handler(fail_follow_up)

    backend.script_handler(compact_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-compact")
    channel = router.channel
    original_send_text = channel.send_text

    async def fail_final_callback(chat_id, text, **kwargs):
        if text.startswith("Session compacted."):
            final_callback_started.set()
            await release_final_callback.wait()
            raise RuntimeError("command callback failure")
        return await original_send_text(chat_id, text, **kwargs)

    channel.send_text = fail_final_callback
    compact_task = asyncio.create_task(router.handle_message(_message("/compact")))
    await asyncio.wait_for(final_callback_started.wait(), timeout=1)
    await router.handle_message(_message("queued after callback failure"))
    release_final_callback.set()

    try:
        await compact_task
    except RuntimeError as error:
        assert str(error) == "command callback failure"
    else:
        raise AssertionError("command callback failure was not preserved")

    assert [send.message for send in backend.sends][-1].endswith(
        "- queued after callback failure"
    )
    assert router.activity_snapshot("chat-1") == {
        "state": "idle",
        "queued_messages": [],
    }
    assert pool.get_active("chat-1") is None


async def test_exclusive_command_surfaces_queued_continuation_failure():
    backend = MockBackend(session_id="session-old")
    confirmation_started = asyncio.Event()
    release_confirmation = asyncio.Event()

    async def fail_follow_up(message, callback, **kwargs):
        raise RuntimeError("queued continuation failure")

    backend.script_handler(fail_follow_up)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-old")
    channel = router.channel
    original_send_text = channel.send_text

    async def block_new_confirmation(chat_id, text, **kwargs):
        if text == "Started a fresh conversation.":
            confirmation_started.set()
            await release_confirmation.wait()
        return await original_send_text(chat_id, text, **kwargs)

    channel.send_text = block_new_confirmation
    command_task = asyncio.create_task(router.handle_message(_message("/new")))
    await asyncio.wait_for(confirmation_started.wait(), timeout=1)
    await router.handle_message(_message("queued behind new"))
    release_confirmation.set()

    try:
        await command_task
    except RuntimeError as error:
        assert str(error) == "queued continuation failure"
    else:
        raise AssertionError("queued continuation failure was not raised")

    assert router.activity_snapshot("chat-1") == {
        "state": "idle",
        "queued_messages": [],
    }


async def test_new_waits_for_active_turn_before_clearing_session():
    backend = MockBackend(session_id="session-before-turn")
    started = asyncio.Event()
    release = asyncio.Event()

    async def active_turn(message, callback, **kwargs):
        started.set()
        await release.wait()
        backend.session_id = "session-after-turn"

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-before-turn")

    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(started.wait(), timeout=1)
    command_task = asyncio.create_task(router.handle_message(_message("/new")))
    await asyncio.sleep(0)
    assert not command_task.done()

    release.set()
    await asyncio.wait_for(turn_task, timeout=1)
    await asyncio.wait_for(command_task, timeout=1)

    assert pool.get_session_id("chat-1") is None


async def test_new_reserves_fifo_before_later_text_and_rebinds_follow_up():
    backend = MockBackend(session_id="session-before-turn")
    turn_started = asyncio.Event()
    release_turn = asyncio.Event()
    execution_order: list[str] = []
    follow_up_session_ids: list[str | None] = []

    async def later_text(message, callback, **kwargs):
        execution_order.append("later-text")
        follow_up_session_ids.append(backend.session_id)

    async def active_turn(message, callback, **kwargs):
        turn_started.set()
        await release_turn.wait()
        backend.session_id = "session-after-turn"
        backend.script_handler(later_text)
        execution_order.append("active-finished")

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-before-turn")
    channel = router.channel
    original_send_text = channel.send_text

    async def record_command_reply(chat_id, text, **kwargs):
        if text == "Started a fresh conversation.":
            execution_order.append("new-command")
        return await original_send_text(chat_id, text, **kwargs)

    channel.send_text = record_command_reply
    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(turn_started.wait(), timeout=1)
    command_task = asyncio.create_task(router.handle_message(_message("/new")))
    await asyncio.sleep(0)
    await router.handle_message(_message("message sent after /new"))

    assert router.activity_snapshot("chat-1")["queued_messages"] == [
        "message sent after /new",
    ]
    release_turn.set()
    await asyncio.wait_for(turn_task, timeout=1)
    await asyncio.wait_for(command_task, timeout=1)

    assert execution_order == ["active-finished", "new-command", "later-text"]
    assert [send.message for send in backend.sends] == [
        "active",
        "[Messages arrived while you were working]\n- message sent after /new",
    ]
    assert follow_up_session_ids == [None]
    assert pool.get_session_id("chat-1") is None


async def test_cancelling_waiting_new_propagates_and_later_text_recovers():
    backend = MockBackend(session_id="session-before-turn")
    turn_started = asyncio.Event()
    release_turn = asyncio.Event()

    async def active_turn(message, callback, **kwargs):
        turn_started.set()
        await release_turn.wait()
        backend.session_id = "session-after-turn"

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-before-turn")

    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(turn_started.wait(), timeout=1)
    command_task = asyncio.create_task(router.handle_message(_message("/new")))
    await asyncio.sleep(0)
    command_task.cancel()
    await asyncio.sleep(0)
    assert command_task.cancelling()

    await router.handle_message(_message("message after cancelled /new"))
    release_turn.set()
    await asyncio.wait_for(turn_task, timeout=1)
    try:
        await asyncio.wait_for(command_task, timeout=1)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("waiting /new cancellation did not propagate")

    async def wait_for_recovery() -> None:
        while router.activity_snapshot("chat-1")["state"] != "idle":
            await asyncio.sleep(0)

    await asyncio.wait_for(wait_for_recovery(), timeout=1)
    assert [send.message for send in backend.sends] == [
        "active",
        "[Messages arrived while you were working]\n"
        "- message after cancelled /new",
    ]
    assert pool.get_session_id("chat-1") == "session-after-turn"
    assert ("chat-1", "Started a fresh conversation.") not in router.channel.sent_texts
    assert router.activity_snapshot("chat-1") == {
        "state": "idle",
        "queued_messages": [],
    }


async def test_failed_exclusive_command_cleans_barrier_for_later_messages():
    backend = MockBackend(session_id="session-before-command")
    turn_started = asyncio.Event()
    release_turn = asyncio.Event()
    execution_order: list[str] = []

    async def queued_follow_up(message, callback, **kwargs):
        execution_order.append("queued-follow-up")

    async def active_turn(message, callback, **kwargs):
        turn_started.set()
        await release_turn.wait()
        backend.session_id = "session-after-turn"
        backend.script_handler(queued_follow_up)
        execution_order.append("active-finished")

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-before-command")
    channel = router.channel

    async def fail_new_confirmation(chat_id, text, **kwargs):
        if text == "Started a fresh conversation.":
            execution_order.append("new-command-failed")
            raise RuntimeError("new confirmation failed")
        return "unused"

    channel.send_text = fail_new_confirmation
    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(turn_started.wait(), timeout=1)
    command_task = asyncio.create_task(router.handle_message(_message("/new")))
    await asyncio.sleep(0)
    await router.handle_message(_message("queued behind failing /new"))
    release_turn.set()
    await asyncio.wait_for(turn_task, timeout=1)

    try:
        await asyncio.wait_for(command_task, timeout=1)
    except RuntimeError as error:
        assert str(error) == "new confirmation failed"
    else:
        raise AssertionError("exclusive command failure was not preserved")

    await asyncio.wait_for(
        router.handle_message(_message("message after failed barrier")), timeout=1,
    )
    assert execution_order == [
        "active-finished",
        "new-command-failed",
        "queued-follow-up",
    ]
    assert [send.message for send in backend.sends] == [
        "active",
        "[Messages arrived while you were working]\n"
        "- queued behind failing /new",
        "message after failed barrier",
    ]
    assert router.activity_snapshot("chat-1") == {
        "state": "idle",
        "queued_messages": [],
    }
    assert pool.get_active("chat-1") is None


async def test_resume_waits_for_active_turn_before_rebinding_session(monkeypatch):
    import boxagent.sessions.browser as browser

    backend = MockBackend(session_id="session-before-turn")
    started = asyncio.Event()
    release = asyncio.Event()

    async def active_turn(message, callback, **kwargs):
        started.set()
        await release.wait()
        backend.session_id = "session-after-turn"

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-before-turn")
    router.storage = MagicMock()
    monkeypatch.setattr(browser, "_load_all_unified_sessions", lambda **kwargs: [{
        "sessionId": "session-resumed",
        "projectPath": "",
        "model": "",
    }])

    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(started.wait(), timeout=1)
    command_task = asyncio.create_task(
        router.handle_message(_message("/resume session-resumed"))
    )
    await asyncio.sleep(0)
    assert not command_task.done()

    release.set()
    await asyncio.wait_for(turn_task, timeout=1)
    await asyncio.wait_for(command_task, timeout=1)

    assert pool.get_session_id("chat-1") == "session-resumed"


async def test_cd_waits_for_active_turn_before_rebinding_workspace(tmp_path):
    old_workspace = tmp_path / "old"
    new_workspace = tmp_path / "new"
    old_workspace.mkdir()
    new_workspace.mkdir()
    backend = MockBackend(
        session_id="session-before-turn",
        workspace=str(old_workspace),
    )
    started = asyncio.Event()
    release = asyncio.Event()

    async def active_turn(message, callback, **kwargs):
        started.set()
        await release.wait()
        backend.workspace = str(old_workspace)
        backend.session_id = "session-after-turn"

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_session_id("chat-1", "session-before-turn")
    pool.set_workspace("chat-1", str(old_workspace))

    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(started.wait(), timeout=1)
    command_task = asyncio.create_task(
        router.handle_message(_message(f"/cd {new_workspace}"))
    )
    await asyncio.sleep(0)
    assert not command_task.done()

    release.set()
    await asyncio.wait_for(turn_task, timeout=1)
    await asyncio.wait_for(command_task, timeout=1)

    assert pool.get_workspace("chat-1") == str(new_workspace)
    assert pool.get_session_id("chat-1") is None


async def test_model_waits_for_active_turn_before_rebinding_model():
    backend = MockBackend(session_id="session-before-turn", model="old-model")
    started = asyncio.Event()
    release = asyncio.Event()

    async def active_turn(message, callback, **kwargs):
        started.set()
        await release.wait()
        backend.model = "turn-model"

    backend.script_handler(active_turn)
    router, pool, _snapshots = _make_router(backend)
    pool.set_model("chat-1", "old-model")

    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(started.wait(), timeout=1)
    command_task = asyncio.create_task(
        router.handle_message(_message("/model command-model"))
    )
    await asyncio.sleep(0)
    assert not command_task.done()

    release.set()
    await asyncio.wait_for(turn_task, timeout=1)
    await asyncio.wait_for(command_task, timeout=1)

    assert pool.get_model("chat-1") == "command-model"


async def test_backend_waits_for_active_turn_before_rebinding_router(monkeypatch):
    import boxagent.agent.backend_factory as backend_factory

    active_backend = MockBackend(session_id="session-before-turn")
    placeholder_backend = MockBackend(session_id=None)
    replacement_backend = MockBackend(session_id=None)
    started = asyncio.Event()
    release = asyncio.Event()

    async def active_turn(message, callback, **kwargs):
        started.set()
        await release.wait()
        active_backend.session_id = "session-after-turn"

    active_backend.script_handler(active_turn)
    pool = SessionPool(size=1, bot_name="bot")
    pool.start(lambda: active_backend)
    channel = MockChannel()
    switched: list[tuple[str, MockBackend, str]] = []

    async def on_backend_switched(bot_name, backend, kind):
        switched.append((bot_name, backend, kind))

    router = Router(
        backend=placeholder_backend,
        channel=channel,
        allowed_users=[],
        pool=pool,
        bot_name="bot",
        ai_backend="claude-cli",
        on_backend_switched=on_backend_switched,
    )
    router._channels["web"] = channel
    monkeypatch.setattr(
        backend_factory,
        "create_backend",
        lambda config, session_id=None: replacement_backend,
    )

    turn_task = asyncio.create_task(router.handle_message(_message("active")))
    await asyncio.wait_for(started.wait(), timeout=1)
    command_task = asyncio.create_task(
        router.handle_message(_message("/backend codex-cli"))
    )
    await asyncio.sleep(0)
    assert not command_task.done()
    assert router.ai_backend == "claude-cli"

    release.set()
    await asyncio.wait_for(turn_task, timeout=1)
    await asyncio.wait_for(command_task, timeout=1)

    assert router.backend is replacement_backend
    assert router.ai_backend == "codex-cli"
    assert switched == [("bot", replacement_backend, "codex-cli")]
