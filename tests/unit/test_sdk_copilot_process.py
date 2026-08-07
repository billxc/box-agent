"""Smoke tests for AgentSDKCopilot backend."""

import asyncio

import pytest

from boxagent.agent.protocol import AgentBackend


class TestAgentSDKCopilot:
    def test_satisfies_protocol(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")
        assert isinstance(backend, AgentBackend)

    def test_initial_state(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        backend = AgentSDKCopilot(workspace="/tmp/work", model="gpt-5", bot_name="t")
        assert backend.state == "idle"
        assert backend.session_id is None
        assert backend.supports_session_persistence is True
        assert backend.last_turn_failed is False
        assert backend.last_turn_error == ""
        assert backend.context_tier == "long_context"

    def test_start_is_sync_marker(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")
        backend.start()
        assert backend._started is True
        # Real client/session not yet created — that happens on first send.
        assert backend._client is None
        assert backend._session is None

    def test_non_yolo_permission_handler_returns_public_no_result(self):
        from boxagent.agent.sdk_copilot_process import _deny_all

        result = _deny_all(object(), {})

        assert type(result).__name__ == "PermissionNoResult"

    def test_backend_uses_public_event_api(self):
        import inspect
        import boxagent.agent.sdk_copilot_process as module

        assert "copilot.generated.session_events" not in inspect.getsource(module)

    @pytest.mark.asyncio
    async def test_message_delta_uses_public_event_type_and_delta_content(self):
        from types import SimpleNamespace
        from copilot import SessionEventType
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot

        chunks = []

        class Callback:
            async def on_stream(self, text):
                chunks.append(text)

        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")
        backend._active_callback = Callback()
        backend._on_event(SimpleNamespace(
            type=SessionEventType.ASSISTANT_MESSAGE_DELTA,
            data=SimpleNamespace(delta_content="streamed"),
        ))
        await asyncio.sleep(0)

        assert chunks == ["streamed"]
        assert backend.record_received_stream is True

    @pytest.mark.asyncio
    async def test_per_turn_model_override_is_passed_to_resume(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot

        options_seen = []
        backend = AgentSDKCopilot(
            workspace="/tmp",
            session_id="session-1",
            model="old-model",
            bot_name="t",
        )

        class Session:
            session_id = "session-1"

            async def send(self, _message):
                backend._turn_complete.set()

            async def disconnect(self):
                return None

        class Client:
            async def resume_session(self, _session_id, **options):
                options_seen.append(options)
                return Session()

        backend._client = Client()

        await backend.send("hello", object(), model="new-model")

        assert options_seen[0]["model"] == "new-model"
        assert options_seen[0]["context_tier"] == "long_context"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("session_id", [None, "session-existing"])
    async def test_create_and_resume_default_to_long_context(self, session_id):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot

        options_seen = []

        class Session:
            session_id = "session-created"

        class Client:
            async def create_session(self, **options):
                options_seen.append(options)
                return Session()

            async def resume_session(self, _session_id, **options):
                options_seen.append(options)
                return Session()

        backend = AgentSDKCopilot(
            workspace="/tmp",
            session_id=session_id,
            bot_name="t",
        )
        backend._client = Client()

        await backend._ensure_session(model="", chat_id="chat")

        assert options_seen[0]["context_tier"] == "long_context"
        assert options_seen[0]["system_message"]["mode"] == "customize"
        assert callable(
            options_seen[0]["system_message"]["sections"]["runtime_instructions"]["action"]
        )

    @pytest.mark.asyncio
    async def test_runtime_instructions_refresh_on_every_turn(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot

        runtime_prompts = []
        options_seen = []
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")

        class Session:
            session_id = "session-1"

            def __init__(self, options):
                self.options = options

            async def send(self, _message):
                system_message = self.options["system_message"]
                transform = system_message["sections"]["runtime_instructions"]["action"]
                runtime_prompts.append(transform("COPILOT RUNTIME"))
                backend._turn_complete.set()

            async def disconnect(self):
                return None

        class Client:
            async def create_session(self, **options):
                options_seen.append(options)
                return Session(options)

            async def resume_session(self, _session_id, **options):
                options_seen.append(options)
                return Session(options)

        backend._client = Client()

        await backend.send(
            "first", object(), chat_id="chat-1", append_system_prompt="BOXAGENT ONE",
        )
        await backend.send(
            "second", object(), chat_id="chat-1", append_system_prompt="BOXAGENT TWO",
        )

        assert [options["system_message"]["mode"] for options in options_seen] == [
            "customize", "customize",
        ]
        assert runtime_prompts == [
            "COPILOT RUNTIME\n\nBOXAGENT ONE",
            "COPILOT RUNTIME\n\nBOXAGENT TWO",
        ]
        assert backend._session is None

    @pytest.mark.asyncio
    async def test_pool_rebuilds_session_and_tool_context_per_chat(self, monkeypatch):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        from boxagent.agent_env import AgentEnv
        import boxagent.tools.adapters.copilot_sdk as tool_adapter

        sessions = []
        tool_chat_ids = []
        monkeypatch.setattr(
            tool_adapter,
            "build_tools",
            lambda *, ctx, env: tool_chat_ids.append(ctx.chat_id) or [],
        )
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")

        class Session:
            def __init__(self, session_id):
                self.session_id = session_id
                self.messages = []
                self.disconnect_count = 0

            async def send(self, message):
                self.messages.append(message)
                backend._turn_complete.set()

            async def disconnect(self):
                self.disconnect_count += 1

        class Client:
            async def create_session(self, **_options):
                session = Session(f"session-{len(sessions) + 1}")
                sessions.append(session)
                return session

        backend._client = Client()

        from boxagent.sessions import SessionPool

        pool = SessionPool(size=1, bot_name="t")
        pool.start(lambda: backend)
        try:
            borrowed = await pool.acquire("chat-a")
            await borrowed.send(
                "chat a", object(), chat_id="chat-a", env=AgentEnv(chat_id="chat-a"),
            )
            pool.release("chat-a", borrowed)

            borrowed = await pool.acquire("chat-b")
            await borrowed.send(
                "chat b", object(), chat_id="chat-b", env=AgentEnv(chat_id="chat-b"),
            )

            assert len(sessions) == 2
            assert sessions[0].messages == ["chat a"]
            assert sessions[0].disconnect_count == 1
            assert sessions[1].messages == ["chat b"]
            assert sessions[1].disconnect_count == 1
            assert tool_chat_ids == ["chat-a", "chat-b"]
            assert backend.session_id == "session-2"
            assert backend._session is None
            pool.release("chat-b", borrowed)
        finally:
            await pool.stop()

    @pytest.mark.asyncio
    async def test_resumes_requested_persisted_session_on_next_turn(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot

        created_sessions = []
        resumed_session_ids = []
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")

        class Session:
            def __init__(self, session_id):
                self.session_id = session_id
                self.disconnect_count = 0

            async def send(self, _message):
                backend._turn_complete.set()

            async def disconnect(self):
                self.disconnect_count += 1

        class Client:
            async def create_session(self, **_options):
                session = Session("session-created")
                created_sessions.append(session)
                return session

            async def resume_session(self, session_id, **_options):
                resumed_session_ids.append(session_id)
                return Session(session_id)

        backend._client = Client()
        await backend.send("first", object(), chat_id="chat-a")

        backend.session_id = "session-persisted-b"
        await backend.send("second", object(), chat_id="chat-b")

        assert created_sessions[0].disconnect_count == 1
        assert resumed_session_ids == ["session-persisted-b"]
        assert backend.session_id == "session-persisted-b"
        assert backend._session is None

    @pytest.mark.asyncio
    async def test_resume_failure_preserves_session_id_for_retry(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot

        create_count = 0
        errors = []
        backend = AgentSDKCopilot(
            workspace="/tmp",
            session_id="session-persisted",
            bot_name="t",
        )

        class Callback:
            async def on_error(self, error):
                errors.append(error)

        class Client:
            async def resume_session(self, _session_id, **_options):
                raise RuntimeError("temporary auth network failure")

            async def create_session(self, **_options):
                nonlocal create_count
                create_count += 1
                raise AssertionError("must not create a fresh session")

        backend._client = Client()

        await backend.send("retry later", Callback(), chat_id="chat-1")

        assert backend.last_turn_failed is True
        assert "temporary auth network failure" in backend.last_turn_error
        assert backend.session_id == "session-persisted"
        assert backend._session is None
        assert create_count == 0
        assert errors == [backend.last_turn_error]

    @pytest.mark.asyncio
    async def test_cancel_when_idle_no_session(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")
        # Should not raise even without an active session.
        await backend.cancel()
        assert backend.state == "idle"

    @pytest.mark.asyncio
    async def test_cancel_during_client_startup_prevents_send_and_allows_next_turn(
        self, monkeypatch,
    ):
        import boxagent.agent.sdk_copilot_process as module

        startup_started = asyncio.Event()
        release_startup = asyncio.Event()
        backend = module.AgentSDKCopilot(workspace="/tmp", bot_name="t")

        class Session:
            session_id = "session-1"

            def __init__(self):
                self.messages = []

            async def send(self, message):
                self.messages.append(message)
                backend._turn_complete.set()

            async def abort(self):
                return None

            async def disconnect(self):
                return None

        session = Session()

        class Client:
            async def create_session(self, **options):
                return session

        client = Client()

        async def delayed_acquire():
            startup_started.set()
            await release_startup.wait()
            return client

        monkeypatch.setattr(module, "_acquire_shared_client", delayed_acquire)
        backend.start()
        first_turn = asyncio.create_task(backend.send(
            "first",
            module._deny_all,
            append_system_prompt="BOXAGENT CANCELLED",
        ))
        await asyncio.wait_for(startup_started.wait(), timeout=1)
        cancellation = asyncio.create_task(backend.cancel())
        await asyncio.sleep(0)
        release_startup.set()
        await asyncio.wait_for(cancellation, timeout=1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first_turn, timeout=1)

        assert backend._session is None
        assert session.messages == []
        await backend.send("second", module._deny_all)
        assert session.messages == ["second"]

    @pytest.mark.asyncio
    async def test_cancel_returns_while_client_startup_cleanup_finishes_later(
        self, monkeypatch,
    ):
        import boxagent.agent.sdk_copilot_process as module

        startup_started = asyncio.Event()
        cleanup_started = asyncio.Event()
        release_cleanup = asyncio.Event()
        constructed_clients = []
        sent_messages: list[str] = []

        class Session:
            session_id = "future-session"

            async def send(self, message):
                sent_messages.append(message)
                backend._turn_complete.set()

            async def abort(self):
                return None

            async def disconnect(self):
                return None

        class Client:
            def __init__(self):
                self.number = len(constructed_clients) + 1
                constructed_clients.append(self)

            async def start(self):
                if self.number == 1:
                    startup_started.set()
                    await asyncio.Event().wait()

            async def stop(self):
                if self.number == 1:
                    cleanup_started.set()
                    await release_cleanup.wait()

            async def create_session(self, **options):
                return Session()

        module._SHARED_CLIENT = None
        module._SHARED_REFCOUNT = 0
        module._SHARED_LOCK = None
        monkeypatch.setattr(module, "CopilotClient", Client)
        from boxagent.router import Router
        from boxagent.sessions import SessionPool
        from boxagent.testing.mocks import MockChannel
        from boxagent.transports.base import IncomingMessage

        backend = module.AgentSDKCopilot(workspace="/tmp", bot_name="t")
        backend.start()
        pool = SessionPool(size=1, bot_name="t")
        pool.start(lambda: backend)
        channel = MockChannel()
        router = Router(
            backend=backend,
            channel=channel,
            allowed_users=[],
            pool=pool,
            bot_name="t",
        )
        router._channels["web"] = channel

        def message(text: str) -> IncomingMessage:
            return IncomingMessage(
                channel="web",
                chat_id="chat-1",
                user_id="web",
                text=text,
                trusted=True,
            )

        first_turn = asyncio.create_task(router.handle_message(message("first")))
        await asyncio.wait_for(startup_started.wait(), timeout=1)
        cancel_task = asyncio.create_task(router.cancel_chat("chat-1"))
        completed, pending_tasks = await asyncio.wait({cancel_task}, timeout=0.05)
        assert pending_tasks in ({cancel_task}, set())
        returned_promptly = cancel_task in completed
        if not returned_promptly:
            first_turn.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)

        assert not first_turn.done()
        assert pool.get_active("chat-1") is backend
        assert sent_messages == []
        release_cleanup.set()
        await asyncio.wait_for(first_turn, timeout=1)
        await asyncio.wait_for(cancel_task, timeout=1)
        assert returned_promptly

        assert pool.get_active("chat-1") is None
        assert backend.state == "idle"
        assert backend._active_turn_finished is None
        assert module._SHARED_CLIENT is None
        assert module._SHARED_REFCOUNT == 0

        await asyncio.wait_for(router.handle_message(message("second")), timeout=1)
        assert len(constructed_clients) == 2
        assert sent_messages == ["second"]
        await backend.stop()

    @pytest.mark.asyncio
    async def test_cancel_during_session_startup_prevents_session_before_next_turn(
        self, monkeypatch,
    ):
        import boxagent.agent.sdk_copilot_process as module

        session_startup_started = asyncio.Event()
        release_session_startup = asyncio.Event()
        backend = module.AgentSDKCopilot(workspace="/tmp", bot_name="t")

        class Session:
            def __init__(self, session_id):
                self.session_id = session_id
                self.messages = []
                self.disconnect_count = 0

            async def send(self, message):
                self.messages.append(message)
                backend._turn_complete.set()

            async def abort(self):
                return None

            async def disconnect(self):
                self.disconnect_count += 1

        cancelled_session = Session("cancelled-session")
        next_session = Session("next-session")

        class Client:
            def __init__(self):
                self.create_count = 0

            async def create_session(self, **options):
                self.create_count += 1
                if self.create_count == 1:
                    session_startup_started.set()
                    await release_session_startup.wait()
                    return cancelled_session
                return next_session

        client = Client()

        async def acquire():
            return client

        monkeypatch.setattr(module, "_acquire_shared_client", acquire)
        backend.start()
        first_turn = asyncio.create_task(backend.send("first", module._deny_all))
        await asyncio.wait_for(session_startup_started.wait(), timeout=1)
        cancellation = asyncio.create_task(backend.cancel())
        await asyncio.sleep(0)
        release_session_startup.set()
        await asyncio.wait_for(cancellation, timeout=1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first_turn, timeout=1)

        assert cancelled_session.messages == []
        assert cancelled_session.disconnect_count == 0
        assert backend._session is None

        await backend.send("second", module._deny_all)
        assert next_session.messages == ["second"]
        assert backend.session_id == "next-session"

    @pytest.mark.asyncio
    async def test_reset_session_clears_id(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t", session_id="abc-1")
        await backend.reset_session()
        assert backend.session_id is None

    @pytest.mark.asyncio
    async def test_stop_marks_dead_without_started_client(self):
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        backend = AgentSDKCopilot(workspace="/tmp", bot_name="t")
        backend.start()
        await backend.stop()
        assert backend.state == "dead"


class TestFactoryWiring:
    def test_create_backend_dispatches_to_sdk_copilot(self):
        from boxagent.agent.backend_factory import create_backend
        from boxagent.agent.sdk_copilot_process import AgentSDKCopilot
        from boxagent.config import BotConfig

        config = BotConfig(
            name="t", ai_backend="agent-sdk-copilot",
            workspace="/tmp", model="gpt-5",
            copilot_context_tier="default",
        )
        backend = create_backend(config, session_id="s-9")
        assert isinstance(backend, AgentSDKCopilot)
        assert backend.session_id == "s-9"
        assert backend.workspace == "/tmp"
        assert backend.model == "gpt-5"
        assert backend.context_tier == "default"

    def test_supports_persistent_session_includes_sdk_copilot(self):
        from boxagent.agent.agent_manager import _supports_persistent_session
        assert _supports_persistent_session("agent-sdk-copilot") is True

    def test_router_recognises_kind(self):
        from boxagent.agent.protocol import BACKEND_KINDS
        assert "agent-sdk-copilot" in BACKEND_KINDS

    def test_config_validator_accepts_kind(self, tmp_path):
        from textwrap import dedent
        from boxagent.config import load_config
        config = dedent("""\
            global: {}
            bots:
              cop:
                ai_backend: agent-sdk-copilot
                workspace: /tmp/cop
                copilot_context_tier: default
                channels:
                  telegram:
                    token: "123:ABC"
                    allowed_users: [111]
        """)
        (tmp_path / "config.yaml").write_text(config)
        config = load_config(tmp_path)
        assert config.bots["cop"].ai_backend == "agent-sdk-copilot"
        assert config.bots["cop"].copilot_context_tier == "default"

    def test_config_rejects_unknown_copilot_context_tier(self, tmp_path):
        from textwrap import dedent
        from boxagent.config import ConfigError, load_config

        (tmp_path / "config.yaml").write_text(dedent("""\
            global: {}
            bots:
              cop:
                ai_backend: agent-sdk-copilot
                workspace: /tmp/cop
                copilot_context_tier: enormous
        """))

        with pytest.raises(ConfigError, match="copilot_context_tier"):
            load_config(tmp_path)


class TestSharedClient:
    """The CopilotClient subprocess is heavy (~7s spawn, dozens of MB).
    All AgentSDKCopilot instances share one via refcount-tracked acquire/release."""

    def setup_method(self):
        # Reset module globals between tests to keep refcount sane.
        import boxagent.agent.sdk_copilot_process as mod
        mod._SHARED_CLIENT = None
        mod._SHARED_REFCOUNT = 0
        mod._SHARED_LOCK = None

    @pytest.mark.asyncio
    async def test_acquire_then_release_drops_refcount(self):
        from unittest.mock import AsyncMock, patch
        import boxagent.agent.sdk_copilot_process as mod

        fake_client = AsyncMock()
        with patch.object(mod, "CopilotClient", return_value=fake_client):
            client = await mod._acquire_shared_client()
            assert client is fake_client
            assert mod._SHARED_REFCOUNT == 1
            fake_client.start.assert_awaited_once()

            await mod._release_shared_client()
            assert mod._SHARED_REFCOUNT == 0
            assert mod._SHARED_CLIENT is None
            fake_client.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_startup_exception_does_not_publish_provisional_client(self, monkeypatch):
        import boxagent.agent.sdk_copilot_process as module

        constructed_clients = []

        class Client:
            def __init__(self):
                self.start_count = 0
                self.stop_count = 0
                constructed_clients.append(self)

            async def start(self):
                self.start_count += 1
                if len(constructed_clients) == 1:
                    raise RuntimeError("startup failed")

            async def stop(self):
                self.stop_count += 1

        monkeypatch.setattr(module, "CopilotClient", Client)

        with pytest.raises(RuntimeError, match="startup failed"):
            await module._acquire_shared_client()

        assert module._SHARED_CLIENT is None
        assert module._SHARED_REFCOUNT == 0
        assert constructed_clients[0].stop_count == 1

        acquired_client = await module._acquire_shared_client()
        assert acquired_client is constructed_clients[1]
        assert acquired_client.start_count == 1
        assert module._SHARED_REFCOUNT == 1
        await module._release_shared_client()

    @pytest.mark.asyncio
    async def test_startup_cancellation_does_not_publish_provisional_client(self, monkeypatch):
        import boxagent.agent.sdk_copilot_process as module

        startup_started = asyncio.Event()
        constructed_clients = []

        class Client:
            def __init__(self):
                self.start_count = 0
                self.stop_count = 0
                constructed_clients.append(self)

            async def start(self):
                self.start_count += 1
                if len(constructed_clients) == 1:
                    startup_started.set()
                    await asyncio.Event().wait()

            async def stop(self):
                self.stop_count += 1

        monkeypatch.setattr(module, "CopilotClient", Client)

        acquire_task = asyncio.create_task(module._acquire_shared_client())
        await asyncio.wait_for(startup_started.wait(), timeout=1)
        acquire_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await acquire_task

        assert module._SHARED_CLIENT is None
        assert module._SHARED_REFCOUNT == 0
        assert constructed_clients[0].stop_count == 1

        acquired_client = await module._acquire_shared_client()
        assert acquired_client is constructed_clients[1]
        assert acquired_client.start_count == 1
        assert module._SHARED_REFCOUNT == 1
        await module._release_shared_client()

    @pytest.mark.asyncio
    async def test_multiple_acquire_share_one_client(self):
        from unittest.mock import AsyncMock, patch
        import boxagent.agent.sdk_copilot_process as mod

        fake_client = AsyncMock()
        with patch.object(mod, "CopilotClient", return_value=fake_client) as MockClient:
            c1 = await mod._acquire_shared_client()
            c2 = await mod._acquire_shared_client()
            c3 = await mod._acquire_shared_client()
            assert c1 is c2 is c3 is fake_client
            # Only constructed ONCE, even after 3 acquires.
            MockClient.assert_called_once()
            assert mod._SHARED_REFCOUNT == 3
            fake_client.start.assert_awaited_once()

            # Two releases — still alive, refcount=1
            await mod._release_shared_client()
            await mod._release_shared_client()
            assert mod._SHARED_REFCOUNT == 1
            fake_client.stop.assert_not_awaited()

            # Final release — stops.
            await mod._release_shared_client()
            assert mod._SHARED_REFCOUNT == 0
            assert mod._SHARED_CLIENT is None
            fake_client.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multi_instance_through_backend_lifecycle(self):
        """Three AgentSDKCopilot.start() + send() → one shared client.

        We don't actually call send (would hit the real CLI); just verify
        that ensure_started routes through _acquire_shared_client and
        stop() releases."""
        from unittest.mock import AsyncMock, patch
        import boxagent.agent.sdk_copilot_process as mod

        fake_client = AsyncMock()
        with patch.object(mod, "CopilotClient", return_value=fake_client) as MockClient:
            backends = [
                mod.AgentSDKCopilot(workspace="/tmp", bot_name=f"b{i}")
                for i in range(3)
            ]
            for b in backends:
                b.start()
                await b._ensure_started()

            MockClient.assert_called_once()
            assert mod._SHARED_REFCOUNT == 3

            for b in backends:
                await b.stop()

            assert mod._SHARED_REFCOUNT == 0
            assert mod._SHARED_CLIENT is None
