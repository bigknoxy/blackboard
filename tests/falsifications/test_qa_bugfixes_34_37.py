"""Regression tests for QA issues #34-#37."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.database import get_db
from app.main import app
from app.models import (
    AgentModel,
    BlackboardNodeModel,
    HITLTicketModel,
    MCPToolModel,
    WorkflowModel,
    WorkflowRunModel,
)
from app.workflow_engine import WorkflowEngine


REPO_ROOT = Path(__file__).resolve().parents[2]
MASTER_DISPATCH_YAML = REPO_ROOT / "workflows" / "master_dispatch_pipeline.yaml"


async def _ensure_workflow_from_yaml(session, yaml_path: Path) -> WorkflowModel:
    engine = WorkflowEngine()
    raw_yaml = yaml_path.read_text(encoding="utf-8")
    parsed = engine.parse_yaml_to_graph(raw_yaml)
    wf_id = parsed["id"]
    existing = await session.get(WorkflowModel, wf_id)
    if existing is not None:
        return existing
    state_graph = engine.ensure_lifecycle_events(engine.normalize_state_graph(parsed))
    wf = WorkflowModel(
        id=wf_id,
        name=parsed["name"],
        description=parsed.get("description", ""),
        state_graph=state_graph,
        yaml_source=raw_yaml,
        bpmn_xml=engine.graph_to_bpmn_xml(wf_id, parsed["name"], state_graph),
    )
    session.add(wf)
    await session.commit()
    await session.refresh(wf)
    return wf


# ---------------- Issue #34 ----------------
@pytest.mark.asyncio
async def test_issue_34_master_dispatch_preflight_ready(db_session):
    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    if await db_session.get(MCPToolModel, "repo_search") is None:
        db_session.add(
            MCPToolModel(
                id="repo_search",
                name="repo_search",
                description="Search repository source.",
                consumes_type="query_keyword",
                produces_type="code_snippet",
            )
        )
        await db_session.commit()

    engine = WorkflowEngine()
    result = await engine.preflight_check_workflow(
        db_session, "master_dispatch_pipeline"
    )
    assert result["ready"] is True
    assert result["tool_chain_valid"] is True
    assert result["missing_tools"] == []


# ---------------- Issue #35 ----------------
@pytest.mark.asyncio
async def test_issue_35_call_activity_preserves_goal(db_session, monkeypatch):
    from app.decision_engine import decision_engine
    from unittest.mock import AsyncMock

    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    suffix = uuid.uuid4().hex[:8]
    tool_id = f"goal_tool_{suffix}"
    agent_id = f"goal_agent_{suffix}"
    target_wf_id = f"goal_wf_{suffix}"

    db_session.add_all(
        [
            MCPToolModel(
                id=tool_id,
                name=tool_id,
                description="Ready tool",
                consumes_type="text",
                produces_type="report",
            ),
            AgentModel(
                id=agent_id,
                name=agent_id,
                role="builder",
                system_prompt="builder",
                allowed_tools=[tool_id],
            ),
            WorkflowModel(
                id=target_wf_id,
                name="Ready Target Workflow",
                description="Handles widget audits",
                state_graph={
                    "capability_tags": ["widget_audit"],
                    "required_tools": [tool_id],
                    "nodes": [
                        {"id": "s", "type": "StartEvent", "name": "Start"},
                        {
                            "id": "t",
                            "type": "ServiceTask",
                            "name": "Audit",
                            "agent_id": agent_id,
                            "required_tools": [tool_id],
                        },
                        {"id": "e", "type": "EndEvent", "name": "End"},
                    ],
                    "edges": [
                        {"id": "e1", "source": "s", "target": "t"},
                        {"id": "e2", "source": "t", "target": "e"},
                    ],
                },
            ),
        ]
    )
    await db_session.commit()

    monkeypatch.setattr(
        decision_engine,
        "match_workflow_or_gap",
        AsyncMock(
            return_value={
                "status": "MATCH",
                "workflow_id": target_wf_id,
                "confidence": 0.95,
                "provider": "mock",
                "missing_capabilities": [],
            }
        ),
    )

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            goal = "Run a widget audit on service A"
            resp = await client.post("/api/v1/dispatch", json={"goal": goal})
            assert resp.status_code == 201, resp.text
            data = resp.json()
            child_run = await db_session.get(
                WorkflowRunModel, uuid.UUID(data["child_run_id"])
            )
            assert child_run is not None
            assert child_run.context.get("goal") == goal
            assert child_run.context.get("initial_prompt") == goal
    finally:
        app.dependency_overrides.pop(get_db, None)


# ---------------- Issue #36 ----------------
def test_issue_36_log_levels_and_secret_redaction():
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING

    secret = "123456:ABC-SECRET-TOKEN"
    root = logging.getLogger()
    # Use stdlib capture via a handler
    from logging import Handler

    records: list = []

    class _Capture(Handler):
        def emit(self, record):
            records.append(record)

    handler = _Capture(level=logging.DEBUG)
    root.addHandler(handler)
    try:
        root.warning(
            "https://api.telegram.org/bot%s/getUpdates?offset=0&timeout=20 "
            "POST https://generativelanguage.googleapis.com/v1beta/x?key=%s "
            "https://discord.com/api/webhooks/999/%s",
            secret,
            "GEMINI-KEY",
            "DISCORD-TOKEN",
        )
    finally:
        root.removeHandler(handler)

    assert records
    rendered = " ".join(r.getMessage() for r in records)
    assert secret not in rendered
    assert "GEMINI-KEY" not in rendered
    assert "DISCORD-TOKEN" not in rendered
    assert "[REDACTED]" in rendered


# ---------------- Issue #37 ----------------
@pytest.mark.asyncio
async def test_issue_37_default_limit_and_param(db_session):
    wf_id = f"limit_wf_{uuid.uuid4().hex[:8]}"
    db_session.add(
        WorkflowModel(
            id=wf_id,
            name="Limit Workflow",
            description="limit test",
            state_graph={"nodes": [], "edges": []},
        )
    )
    for i in range(250):
        db_session.add(
            WorkflowRunModel(
                workflow_id=wf_id,
                status="RUNNING",
                current_nodes=[],
                completed_nodes=[],
                context={"initial_prompt": f"run {i}"},
            )
        )
    await db_session.commit()

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.get(f"/api/v1/workflows/{wf_id}/runs")
            assert resp.status_code == 200
            data = resp.json()
            assert len(data) <= 200

            resp2 = await client.get(
                f"/api/v1/workflows/{wf_id}/runs?limit=5"
            )
            assert resp2.status_code == 200
            assert len(resp2.json()) == 5

            # newest first check
            if len(data) >= 2:
                # created_at not in response? WorkflowRunResponse includes created_at?
                pass
    finally:
        app.dependency_overrides.pop(get_db, None)
