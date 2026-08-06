"""Authenticated local and cross-machine Web session activity routes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from boxagent.transports.web.server import WebHttpServer


def _make_server(router=None, local_machine: str = "local") -> WebHttpServer:
    config = SimpleNamespace(
        web_token="", web_trust_header="", web_host="127.0.0.1", web_port=0, bots={},
    )
    topology = MagicMock()
    topology.local_machine_id.return_value = local_machine
    cluster_rpc = MagicMock()
    cluster_rpc.dispatch_machine_request = AsyncMock(return_value=None)
    return WebHttpServer(
        config=config,
        local_dir=Path("/tmp"),
        config_dir=Path("/tmp"),
        storage=None,
        web_channels={"bot": MagicMock()},
        pools={},
        routers={"bot": router} if router is not None else {},
        topology=topology,
        cluster_rpc=cluster_rpc,
        cluster_routes=None,
    )


def _request(*, query: dict | None = None, body: dict | None = None):
    request = MagicMock()
    request.client = SimpleNamespace(host="127.0.0.1")
    request.headers = {}
    request.query_params = query or {}
    request.path_params = {}
    request.json = AsyncMock(return_value=body or {})
    return request


def _json(response) -> dict:
    return json.loads(response.body)


async def test_session_state_returns_router_snapshot_for_local_chat():
    router = MagicMock()
    router.activity_snapshot.return_value = {
        "state": "pending",
        "queued_messages": ["full first", "full second"],
    }
    server = _make_server(router)

    response = await server._handle_web_session_state(_request(query={
        "machine": "local", "bot": "bot", "chat_id": "chat-1",
    }))

    assert response.status_code == 200
    assert _json(response) == {
        "ok": True,
        "state": "pending",
        "queued_messages": ["full first", "full second"],
    }
    router.activity_snapshot.assert_called_once_with("chat-1")
    server.cluster_rpc.dispatch_machine_request.assert_not_awaited()


async def test_session_state_forwards_to_remote_machine():
    server = _make_server()
    forwarded = MagicMock()
    server.cluster_rpc.dispatch_machine_request = AsyncMock(return_value=forwarded)
    request = _request(query={
        "machine": "remote", "bot": "bot", "chat_id": "chat-1",
    })

    response = await server._handle_web_session_state(request)

    assert response is forwarded
    server.cluster_rpc.dispatch_machine_request.assert_awaited_once_with(
        "remote", "GET", "/api/session_state", request,
    )


async def test_session_cancel_routes_to_local_router_and_returns_stopped_snapshot():
    router = MagicMock()
    router.cancel_chat = AsyncMock(return_value=True)
    router.activity_snapshot.return_value = {
        "state": "stopped", "queued_messages": ["still queued"],
    }
    server = _make_server(router)

    response = await server._handle_web_session_cancel(_request(body={
        "machine": "local", "bot": "bot", "chat_id": "chat-1",
    }))

    assert _json(response) == {
        "ok": True,
        "cancelled": True,
        "state": "stopped",
        "queued_messages": ["still queued"],
    }
    router.cancel_chat.assert_awaited_once_with("chat-1")


async def test_session_cancel_forwards_body_to_remote_machine():
    server = _make_server()
    forwarded = MagicMock()
    server.cluster_rpc.dispatch_machine_request = AsyncMock(return_value=forwarded)
    body = {"machine": "remote", "bot": "bot", "chat_id": "chat-1"}
    request = _request(body=body)

    response = await server._handle_web_session_cancel(request)

    assert response is forwarded
    server.cluster_rpc.dispatch_machine_request.assert_awaited_once_with(
        "remote", "POST", "/api/session/cancel", request, body=body,
    )


async def test_session_activity_routes_validate_selector_and_running_bot():
    server = _make_server()

    missing = await server._handle_web_session_state(_request(query={"machine": "local"}))
    assert missing.status_code == 400

    absent = await server._handle_web_session_state(_request(query={
        "machine": "local", "bot": "missing", "chat_id": "chat-1",
    }))
    assert absent.status_code == 404


@pytest.mark.parametrize("body", [
    ["not", "an", "object"],
    "not an object",
    17,
    True,
    None,
])
async def test_session_cancel_rejects_non_object_json(body):
    server = _make_server()
    request = _request()
    request.json = AsyncMock(return_value=body)

    response = await server._handle_web_session_cancel(request)

    assert response.status_code == 400
    assert _json(response)["error"] == "JSON body must be an object"
    server.cluster_rpc.dispatch_machine_request.assert_not_awaited()


@pytest.mark.parametrize("body", [
    {"machine": ["remote"], "bot": "bot", "chat_id": "chat-1"},
    {"machine": "remote", "bot": 7, "chat_id": "chat-1"},
    {"machine": "remote", "bot": "bot", "chat_id": {"value": "chat-1"}},
    {"machine": "remote", "bot": "bot", "chat_id": ""},
])
async def test_session_cancel_rejects_invalid_selectors_before_forwarding(body):
    server = _make_server()

    response = await server._handle_web_session_cancel(_request(body=body))

    assert response.status_code == 400
    assert _json(response)["error"] == "invalid bot/chat_id/machine"
    server.cluster_rpc.dispatch_machine_request.assert_not_awaited()


def test_session_activity_routes_are_registered():
    server = _make_server()
    paths = {route.path for route in server._collect_routes() if hasattr(route, "path")}
    assert "/api/session_state" in paths
    assert "/api/session/cancel" in paths
