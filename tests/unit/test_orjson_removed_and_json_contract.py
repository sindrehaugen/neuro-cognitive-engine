"""Regression tests verifying removal of vulnerable orjson and JSON contract parity."""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_orjson_removed_from_manifests_and_code() -> None:
    """orjson has unpatched CVEs (PYSEC-2026-4403..4406) and must not be depended on or imported."""
    for rel in (
        "requirements.txt",
        "requirements.lock",
        "pyproject.toml",
        "deploy/cognitive-service/requirements.txt",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "orjson" not in text.lower(), f"orjson reference still present in {rel}"

    for root_name in ("nce", "deploy"):
        for py_path in sorted((REPO_ROOT / root_name).rglob("*.py")):
            if "__pycache__" in py_path.parts:
                continue
            tree = ast.parse(py_path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert alias.name != "orjson", f"orjson imported in {py_path}"
                elif isinstance(node, ast.ImportFrom):
                    assert node.module != "orjson", f"orjson imported in {py_path}"


@pytest.mark.asyncio
async def test_a2a_server_json_roundtrip_and_special_types() -> None:
    """Verify A2A task Redis persistence, agent card, and artifact serialization."""
    from nce import a2a_server
    from nce.auth import NamespaceContext

    stored: dict[str, bytes] = {}

    class _FakeRedis:
        async def set(self, key: str, value: str, ex: int | None = None) -> None:
            stored[key] = value.encode("utf-8")

        async def get(self, key: str) -> bytes | None:
            return stored.get(key)

    fake_engine = SimpleNamespace(redis_client=_FakeRedis())
    ns_id = uuid.uuid4()
    ts = datetime(2026, 12, 14, 8, 0, 0, tzinfo=timezone.utc)
    task_id = str(uuid.uuid4())

    try:
        with (
            patch.object(a2a_server, "_engine", fake_engine),
            patch.object(a2a_server, "_AGENT_CARD_JSON_CACHE", None),
            patch.object(a2a_server, "_SHUTDOWN_EVENT", None),
            patch("nce.auth._check_admin_http_rate_limit", new=AsyncMock(return_value=True)),
            patch.object(
                a2a_server,
                "_dispatch_skill",
                new=AsyncMock(
                    return_value={
                        "namespace_id": ns_id,
                        "timestamp": ts,
                        "nan_val": float("nan"),
                    }
                ),
            ),
        ):
            card_req = Request(
                {"type": "http", "method": "GET", "path": "/.well-known/agent-card", "headers": []}
            )
            card_resp = await a2a_server.get_agent_card(card_req)
            assert card_resp.status_code == 200
            assert json.loads(card_resp.body.decode("utf-8"))["name"] == "NCE Memory Engine"

            body = {
                "id": task_id,
                "skill": "recall_relevant_context",
                "params": {"query": "test", "namespace_id": str(ns_id)},
            }

            async def _receive() -> dict[str, object]:
                return {"type": "http.request", "body": json.dumps(body).encode("utf-8")}

            req = Request(
                {"type": "http", "method": "POST", "path": "/tasks/send", "headers": []},
                receive=_receive,
            )
            req.state.namespace_ctx = NamespaceContext(namespace_id=ns_id, agent_id="default")

            resp = await a2a_server.tasks_send(req)
            assert resp.status_code == 200
            payload = json.loads(resp.body.decode("utf-8"))
            artifact_text = payload["artifacts"][0]["text"]
            artifact_data = json.loads(artifact_text)
            assert artifact_data["namespace_id"] == str(ns_id)
            assert artifact_data["timestamp"].startswith("2026-12-14T08:00:00")
            assert artifact_data["nan_val"] is None

            persisted = await a2a_server._get_task(task_id)
            assert persisted is not None
            assert persisted["status"]["state"] == "completed"
    finally:
        a2a_server._tasks.pop(task_id, None)


def test_mcp_http_gateway_json_strict_parsing_and_serialization() -> None:
    """Verify MCP HTTP gateway parses JSON-RPC, rejects NaN/malformed JSON, and serves SSE/JSON."""
    from nce.mcp_http_gateway import (
        _GATEWAY_SESSIONS,
        _IN_MEMORY_MCP_CLIENT_TOKENS,
        create_mcp_gateway_app,
        register_test_mcp_client_token,
    )

    _GATEWAY_SESSIONS.clear()
    _IN_MEMORY_MCP_CLIENT_TOKENS.clear()
    try:
        token = f"tok-{uuid.uuid4().hex}"
        ns_id = str(uuid.uuid4())
        register_test_mcp_client_token(token, namespace_id=ns_id, principal_id="test-user")

        app = create_mcp_gateway_app(engine=None)
        client = TestClient(app, raise_server_exceptions=False)

        init_resp = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}", "Origin": "http://localhost"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "nce-memory-gateway"
        session_id = init_resp.headers["Mcp-Session-Id"]

        nan_resp = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Mcp-Session-Id": session_id,
                "Origin": "http://localhost",
                "Content-Type": "application/json",
            },
            content=b'{"jsonrpc":"2.0","id":2,"method":"ping","params":{"x":NaN}}',
        )
        assert nan_resp.status_code == 400
        assert nan_resp.json()["error"]["code"] == -32700

        sse_resp = client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {token}",
                "Mcp-Session-Id": session_id,
                "Origin": "http://localhost",
                "Accept": "text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 3, "method": "ping", "params": {}},
        )
        assert sse_resp.status_code == 200
        assert "event: message\ndata: " in sse_resp.text
    finally:
        _GATEWAY_SESSIONS.clear()
        _IN_MEMORY_MCP_CLIENT_TOKENS.clear()


@pytest.mark.asyncio
async def test_consolidation_rejects_nan_json_embeddings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify ConsolidationWorker._cluster_memories_async drops non-standard NaN JSON embeddings."""
    import logging

    import numpy as np

    from nce.consolidation import ConsolidationWorker

    captured_shapes: list[tuple[int, ...]] = []

    class _FakeHDBSCAN:
        def __init__(self, min_cluster_size: int = 2) -> None:
            self.min_cluster_size = min_cluster_size

        def fit_predict(self, x: np.ndarray) -> np.ndarray:
            captured_shapes.append(tuple(x.shape))
            return np.zeros(len(x), dtype=int)

    worker = ConsolidationWorker(pool=MagicMock(), provider=MagicMock())
    nan_id = uuid.uuid4()
    memories = [
        {"id": uuid.uuid4(), "embedding": "[0.1, 0.2]"},
        {"id": uuid.uuid4(), "embedding": "[0.1, 0.2]"},
        {"id": nan_id, "embedding": "[NaN, 0.2]"},
    ]
    with (
        caplog.at_level(logging.WARNING, logger="nce.consolidation"),
        patch("sklearn.cluster.HDBSCAN", _FakeHDBSCAN),
    ):
        valid_mems, clusters = await worker._cluster_memories_async(memories)

    assert len(valid_mems) == 2
    assert captured_shapes == [(2, 2)]
    assert 0 in clusters and len(clusters[0]) == 2
    assert f"Failed to parse embedding for memory {nan_id}" in caplog.text


@pytest.mark.asyncio
async def test_cognitive_service_json_without_orjson() -> None:
    """Verify deploy/cognitive-service/app.py handles JSON responses and invalid JSON bodies."""
    app_path = REPO_ROOT / "deploy" / "cognitive-service" / "app.py"
    mod_name = "nce_cognitive_app_json_test"
    if mod_name in sys.modules:
        mod = sys.modules[mod_name]
    else:
        spec = importlib.util.spec_from_file_location(mod_name, app_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)

    resp = mod._json_response({"status": "ok", "dim": 768})
    assert resp.status_code == 200
    assert json.loads(resp.body.decode("utf-8")) == {"status": "ok", "dim": 768}

    async def _bad_receive() -> dict[str, object]:
        return {"type": "http.request", "body": b"{not-json"}

    bad_req = Request(
        {"type": "http", "method": "POST", "path": "/v1/embeddings", "headers": []},
        receive=_bad_receive,
    )
    parsed, code, err = await mod._read_json_body(bad_req)
    assert parsed is None
    assert code == 400
    assert err is not None and "invalid JSON" in err
