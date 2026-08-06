"""Unit tests for CodexProcess — mock subprocess, test JSONL parsing."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest


def make_jsonl(*events: dict) -> bytes:
    """Create JSONL byte stream from event dicts."""
    return b"\n".join(json.dumps(e).encode() for e in events) + b"\n"


def thread_started_event(thread_id: str = "tid-001") -> dict:
    return {"type": "thread.started", "thread_id": thread_id}


def turn_started_event() -> dict:
    return {"type": "turn.started"}


def agent_message_event(text: str, item_id: str = "item_0") -> dict:
    return {
        "type": "item.completed",
        "item": {"id": item_id, "type": "agent_message", "text": text},
    }


def command_started_event(command: str, item_id: str = "item_1") -> dict:
    return {
        "type": "item.started",
        "item": {
            "id": item_id,
            "type": "command_execution",
            "command": command,
            "aggregated_output": "",
            "exit_code": None,
            "status": "in_progress",
        },
    }


def command_completed_event(
    command: str, output: str = "", exit_code: int = 0, item_id: str = "item_1"
) -> dict:
    return {
        "type": "item.completed",
        "item": {
            "id": item_id,
            "type": "command_execution",
            "command": command,
            "aggregated_output": output,
            "exit_code": exit_code,
            "status": "completed",
        },
    }


def turn_completed_event(input_tokens: int = 100, output_tokens: int = 20) -> dict:
    return {
        "type": "turn.completed",
        "usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": 0,
            "output_tokens": output_tokens,
        },
    }

from tests.unit.helpers import FakeProcess


@pytest.fixture
def callback():
    callback = AsyncMock()
    callback.on_stream = AsyncMock()
    callback.on_tool_call = AsyncMock()
    callback.on_tool_update = AsyncMock()
    callback.on_error = AsyncMock()
    return callback


@pytest.fixture
def process_factory():
    """Return a factory that creates CodexProcess with workspace set."""
    from boxagent.agent.codex_process import CodexProcess

    def _make(**kwargs):
        defaults = {"workspace": "/tmp/test"}
        defaults.update(kwargs)
        p = CodexProcess(**defaults)
        p.start()
        return p

    return _make


# --- Basic text response ---


@pytest.mark.asyncio
async def test_simple_text_response(callback, process_factory):
    """Agent returns a simple text message."""
    data = make_jsonl(
        thread_started_event("tid-abc"),
        turn_started_event(),
        agent_message_event("hello world"),
        turn_completed_event(),
    )

    with patch("asyncio.create_subprocess_exec", return_value=FakeProcess(data)):
        backend = process_factory()
        await backend.send("hi", callback)
        await backend.stop()

    callback.on_stream.assert_called_once_with("hello world")
    assert backend.session_id == "tid-abc"


# --- Multi-message turn ---


@pytest.mark.asyncio
async def test_multi_message_turn(callback, process_factory):
    """Multiple agent messages in one turn."""
    data = make_jsonl(
        thread_started_event("tid-multi"),
        turn_started_event(),
        agent_message_event("first"),
        agent_message_event("second", item_id="item_2"),
        turn_completed_event(),
    )

    with patch("asyncio.create_subprocess_exec", return_value=FakeProcess(data)):
        backend = process_factory()
        await backend.send("test", callback)
        await backend.stop()

    assert callback.on_stream.call_count == 2
    callback.on_stream.assert_any_call("first")
    callback.on_stream.assert_any_call("second")


# --- Tool call (command execution) ---


@pytest.mark.asyncio
async def test_command_execution(callback, process_factory):
    """Command execution emits tool_update (started) and tool_call (completed)."""
    data = make_jsonl(
        thread_started_event(),
        turn_started_event(),
        agent_message_event("Let me check."),
        command_started_event("cat test.txt"),
        command_completed_event("cat test.txt", output="hello\n", exit_code=0),
        agent_message_event("It says hello.", item_id="item_2"),
        turn_completed_event(),
    )

    with patch("asyncio.create_subprocess_exec", return_value=FakeProcess(data)):
        backend = process_factory()
        await backend.send("read the file", callback)
        await backend.stop()

    # on_tool_update called for started
    callback.on_tool_update.assert_called_once()
    call_args = callback.on_tool_update.call_args
    assert call_args.kwargs.get("status") == "in_progress"

    # on_tool_call called for completed
    callback.on_tool_call.assert_called_once_with(
        "shell",
        {"command": "cat test.txt"},
        "exit=0\nhello\n",
        tool_id="item_1",
    )

    # Two text messages streamed
    assert callback.on_stream.call_count == 2


# --- Session continuity (resume) ---


@pytest.mark.asyncio
async def test_session_resume_uses_thread_id(callback, process_factory):
    """After first turn, second turn should use resume subcommand."""
    first_data = make_jsonl(
        thread_started_event("tid-resume"),
        turn_started_event(),
        agent_message_event("first reply"),
        turn_completed_event(),
    )
    second_data = make_jsonl(
        thread_started_event("tid-resume"),
        turn_started_event(),
        agent_message_event("second reply"),
        turn_completed_event(),
    )

    call_count = 0

    async def fake_exec(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return FakeProcess(first_data)
        return FakeProcess(second_data)

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec) as mock_exec:
        backend = process_factory()
        await backend.send("hello", callback)
        assert backend.session_id == "tid-resume"

        await backend.send("again", callback)
        await backend.stop()

    # Second call should have "resume" in args
    second_call_args = mock_exec.call_args_list[1][0]
    assert "resume" in second_call_args
    assert "tid-resume" in second_call_args


# --- Error handling ---


@pytest.mark.asyncio
async def test_nonzero_exit_reports_error(callback, process_factory):
    """Non-zero exit code should trigger on_error."""
    data = make_jsonl(thread_started_event())

    fake = FakeProcess(data, returncode=1)
    fake.stderr.read = AsyncMock(return_value=b"something went wrong")

    with patch("asyncio.create_subprocess_exec", return_value=fake):
        backend = process_factory()
        await backend.send("fail", callback)
        await backend.stop()

    callback.on_error.assert_called_once()
    error_msg = callback.on_error.call_args[0][0]
    assert "exit code 1" in error_msg
    assert "something went wrong" in error_msg


# --- Cancel ---


@pytest.mark.asyncio
async def test_cancel_terminates_process(process_factory):
    """Cancel should terminate the running subprocess."""
    from boxagent.agent.codex_process import CodexProcess

    backend = CodexProcess(workspace="/tmp/test")

    fake = FakeProcess(b"", returncode=-15)
    fake.returncode = None  # still running

    backend._process = fake
    backend.state = "busy"
    backend._idle_event.clear()

    await backend.cancel()

    assert fake._terminated
    assert backend.state == "idle"


@pytest.mark.asyncio
async def test_cancel_during_spawn_prevents_turn_output(callback, process_factory):
    """A STOP acknowledged before _process assignment must suppress the turn."""
    spawn_started = asyncio.Event()
    release_spawn = asyncio.Event()
    process = FakeProcess(make_jsonl(agent_message_event("late output after STOP")))

    async def delayed_spawn(*arguments, **options):
        spawn_started.set()
        await release_spawn.wait()
        return process

    with patch("asyncio.create_subprocess_exec", side_effect=delayed_spawn):
        backend = process_factory()
        send_task = asyncio.create_task(backend.send("stop me", callback))
        await asyncio.wait_for(spawn_started.wait(), timeout=1)

        cancel_task = asyncio.create_task(backend.cancel())
        await asyncio.sleep(0)
        release_spawn.set()
        await asyncio.wait_for(cancel_task, timeout=1)
        await asyncio.wait_for(send_task, timeout=1)
        await backend.stop()

    callback.on_stream.assert_not_awaited()
    callback.on_tool_call.assert_not_awaited()
    callback.on_tool_update.assert_not_awaited()
    assert process._terminated or process._killed
    assert backend.state == "dead"


# --- Stdin pipe mode (codex exec -) ---


@pytest.mark.asyncio
async def test_prompt_piped_via_stdin(callback, process_factory):
    """Prompt should be piped via stdin, args should end with '-' sentinel."""
    data = make_jsonl(
        thread_started_event("tid-stdin"),
        turn_started_event(),
        agent_message_event("got it"),
        turn_completed_event(),
    )

    with patch("asyncio.create_subprocess_exec", return_value=FakeProcess(data)) as mock_exec:
        backend = process_factory()
        await backend.send("hello world", callback)
        await backend.stop()

    # Args should end with "-", not the message text
    args = mock_exec.call_args[0]
    assert args[-1] == "-"
    assert "hello world" not in args

    # stdin should be PIPE, not DEVNULL
    kwargs = mock_exec.call_args[1]
    assert kwargs["stdin"] == asyncio.subprocess.PIPE

    callback.on_stream.assert_called_once_with("got it")


@pytest.mark.asyncio
async def test_resume_also_uses_stdin_pipe(callback, process_factory):
    """Resume turns should also pipe the prompt via stdin."""
    data = make_jsonl(
        thread_started_event("tid-resume2"),
        turn_started_event(),
        agent_message_event("resumed"),
        turn_completed_event(),
    )

    with patch("asyncio.create_subprocess_exec", return_value=FakeProcess(data)) as mock_exec:
        backend = process_factory(session_id="tid-resume2")
        await backend.send("follow up", callback)
        await backend.stop()

    args = mock_exec.call_args[0]
    assert "resume" in args
    assert args[-1] == "-"
    assert "follow up" not in args


# --- Reset session ---


@pytest.mark.asyncio
async def test_reset_session_clears_id(process_factory):
    """reset_session should clear session_id."""
    from boxagent.agent.codex_process import CodexProcess

    backend = CodexProcess(workspace="/tmp/test", session_id="tid-old")
    await backend.reset_session()
    assert backend.session_id is None


# --- Model override ---


@pytest.mark.asyncio
async def test_model_override(callback, process_factory):
    """Per-turn model override should appear in CLI args."""
    data = make_jsonl(
        thread_started_event(),
        turn_started_event(),
        agent_message_event("ok"),
        turn_completed_event(),
    )

    with patch("asyncio.create_subprocess_exec", return_value=FakeProcess(data)) as mock_exec:
        backend = process_factory(model="gpt-5.4")
        await backend.send("test", callback, model="gpt-5.4-mini")
        await backend.stop()

    args = mock_exec.call_args[0]
    # Per-turn override should win
    model_idx = args.index("--model")
    assert args[model_idx + 1] == "gpt-5.4-mini"


@pytest.mark.asyncio
async def test_stop_completes_all_enqueued_turns_and_rejects_future_sends(
    process_factory,
):
    from boxagent.router.callback import TextCollector

    spawn_started = asyncio.Event()
    release_spawn = asyncio.Event()

    async def delayed_spawn(*arguments, **options):
        spawn_started.set()
        await release_spawn.wait()
        return FakeProcess(b"")

    with patch("asyncio.create_subprocess_exec", side_effect=delayed_spawn):
        backend = process_factory()
        send_tasks = [
            asyncio.create_task(backend.send(f"turn {index}", TextCollector()))
            for index in range(3)
        ]
        await asyncio.wait_for(spawn_started.wait(), timeout=1)
        stop_task = asyncio.create_task(backend.stop())
        await asyncio.sleep(0)
        release_spawn.set()
        await asyncio.wait_for(stop_task, timeout=1)
        await asyncio.wait_for(asyncio.gather(*send_tasks), timeout=1)

    assert backend.state == "dead"
    assert backend._pending_turns == []
    assert backend._active_turn is None
    assert backend._queue.empty()
    with pytest.raises(RuntimeError, match="dead"):
        await asyncio.wait_for(
            backend.send("too late", TextCollector()), timeout=0.1,
        )


@pytest.mark.asyncio
async def test_error_callback_failure_does_not_stop_serial_worker(
    process_factory, caplog,
):
    from boxagent.router.callback import TextCollector

    class FailingErrorCallback(TextCollector):
        async def on_error(self, error: str):
            raise RuntimeError("callback failed")

    failed_process = FakeProcess(b"", returncode=1)
    failed_process.stderr.read = AsyncMock(return_value=b"backend diagnostic")
    successful_process = FakeProcess(make_jsonl(agent_message_event("second completed")))

    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=[failed_process, successful_process],
    ):
        backend = process_factory()
        await asyncio.wait_for(
            backend.send("first", FailingErrorCallback()), timeout=1,
        )
        assert backend.last_turn_failed is True
        assert "backend diagnostic" in backend.last_turn_error

        second_callback = TextCollector()
        await asyncio.wait_for(backend.send("second", second_callback), timeout=1)
        await backend.stop()

    assert second_callback.text == "second completed"
    assert backend._queue_task is None or backend._queue_task.done()
    assert "Error callback delivery failed" in caplog.text
