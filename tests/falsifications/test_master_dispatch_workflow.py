"""Popperian falsification & integration tests for Issue #28:
- master_dispatch_pipeline.yaml BPMN/YAML round-trip and structure
- POST /api/v1/dispatch end-to-end flows:
  (a) Existing workflow + tools match -> fast dispatch via CallActivity
  (b) Ambiguous goal -> AWAITING_CLARIFICATION -> /clarify -> resume & dispatch
  (c) Missing tool -> invokes tool_builder_pipeline via CallActivity
  (d) Missing workflow (NO_MATCH) -> invokes meta_workflow_architect via CallActivity
  (e) Simple chat fast-path in Concierge remains unaffected (does not enter master_dispatch)
"""

from pathlib import Path
import uuid
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from app.concierge import concierge_agent
from app.database import get_db
from app.decision_engine import decision_engine
from app.main import app
from app.models import AgentModel, MCPToolModel, WorkflowModel, WorkflowRunModel
from app.schemas import ConciergeChatRequest
from app.workflow_engine import WorkflowEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
MASTER_DISPATCH_YAML = REPO_ROOT / "workflows" / "master_dispatch_pipeline.yaml"
TOOL_BUILDER_YAML = REPO_ROOT / "workflows" / "tool_builder_pipeline.yaml"
META_ARCHITECT_YAML = REPO_ROOT / "workflows" / "meta_workflow_architect.yaml"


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


def test_master_dispatch_yaml_bpmn_roundtrip():
    engine = WorkflowEngine()
    raw_yaml = MASTER_DISPATCH_YAML.read_text(encoding="utf-8")
    parsed = engine.parse_yaml_to_graph(raw_yaml)
    normalized = engine.normalize_state_graph(parsed)

    assert parsed["id"] == "master_dispatch_pipeline"
    assert "master_dispatch" in parsed["capability_tags"]

    bpmn_xml = engine.graph_to_bpmn_xml(parsed["id"], parsed["name"], normalized)
    roundtripped = engine.bpmn_xml_to_graph(bpmn_xml)
    node_types = {n["id"]: n["type"] for n in roundtripped["nodes"]}

    assert node_types["stage_decision_match"] == "DecisionTask"
    assert node_types["stage_preflight_check"] == "PreflightTask"
    assert node_types["stage_clarify_goal"] == "ClarificationTask"
    assert node_types["stage_build_missing_tools"] == "CallActivity"
    assert node_types["stage_build_missing_workflow"] == "CallActivity"
    assert node_types["stage_execute_target_workflow"] == "CallActivity"


@pytest.mark.asyncio
async def test_dispatch_existing_workflow_and_tools_fast_dispatches(
    db_session, monkeypatch
):
    """(a) Matched workflow + ready tools -> spawns target workflow via CallActivity."""
    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    suffix = uuid.uuid4().hex[:8]
    tool_id = f"ready_tool_{suffix}"
    agent_id = f"ready_agent_{suffix}"
    target_wf_id = f"ready_wf_{suffix}"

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
            resp = await client.post(
                "/api/v1/dispatch",
                json={"goal": "Run a widget audit on service A"},
            )
            assert resp.status_code == 201, resp.text
            data = resp.json()
            assert data["status"] == "WAITING_CHILD"
            assert data["action_taken"] == "DISPATCHED_WORKFLOW"
            assert data["target_workflow_id"] == target_wf_id
            assert data["child_run_id"] is not None
            assert data["preflight"]["ready"] is True

            child_run = await db_session.get(
                WorkflowRunModel, uuid.UUID(data["child_run_id"])
            )
            assert child_run is not None
            assert child_run.workflow_id == target_wf_id
            assert child_run.context["dispatch_depth"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_dispatch_ambiguous_goal_clarifies_and_resumes(db_session, monkeypatch):
    """(b) Ambiguous goal pauses in AWAITING_CLARIFICATION, then /clarify resumes and dispatches."""
    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    suffix = uuid.uuid4().hex[:8]
    target_wf_id = f"clarified_wf_{suffix}"
    db_session.add(
        WorkflowModel(
            id=target_wf_id,
            name="Clarified Target",
            description="Target after clarification",
            state_graph={
                "nodes": [
                    {"id": "s", "type": "StartEvent", "name": "Start"},
                    {
                        "id": "t",
                        "type": "ServiceTask",
                        "name": "Work",
                        "agent_id": "architect",
                    },
                    {"id": "e", "type": "EndEvent", "name": "End"},
                ],
                "edges": [
                    {"id": "e1", "source": "s", "target": "t"},
                    {"id": "e2", "source": "t", "target": "e"},
                ],
            },
        )
    )
    await db_session.commit()

    matcher = AsyncMock(
        side_effect=[
            {
                "status": "NEEDS_CLARIFICATION",
                "workflow_id": None,
                "confidence": 0.4,
                "provider": "mock",
                "missing_capabilities": [],
            },
            {
                "status": "MATCH",
                "workflow_id": target_wf_id,
                "confidence": 0.92,
                "provider": "mock",
                "missing_capabilities": [],
            },
        ]
    )
    monkeypatch.setattr(decision_engine, "match_workflow_or_gap", matcher)

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                "/api/v1/dispatch",
                json={"goal": "fix it"},
            )
            assert resp.status_code == 201, resp.text
            data = resp.json()
            assert data["status"] == "AWAITING_CLARIFICATION"
            assert len(data["clarification_questions"]) >= 1

            clarify_resp = await client.post(
                f"/api/v1/workflows/runs/{data['run_id']}/clarify",
                json={"answers": ["Audit auth middleware", "control-plane repo"]},
            )
            assert clarify_resp.status_code == 200, clarify_resp.text
            resumed = clarify_resp.json()
            assert resumed["status"] == "WAITING_CHILD"
            assert resumed["context"]["target_workflow_id"] == target_wf_id
            assert resumed["context"]["child_workflow_id"] == target_wf_id
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_dispatch_missing_tool_invokes_tool_builder_pipeline(
    db_session, monkeypatch
):
    """(c) Matched workflow with missing tool triggers CallActivity -> tool_builder_pipeline."""
    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    await _ensure_workflow_from_yaml(db_session, TOOL_BUILDER_YAML)
    suffix = uuid.uuid4().hex[:8]
    missing_tool_id = f"missing_tool_{suffix}"
    target_wf_id = f"missing_tool_wf_{suffix}"

    db_session.add(
        WorkflowModel(
            id=target_wf_id,
            name="Needs Missing Tool",
            description="Requires a tool not in mcp_tools",
            state_graph={
                "required_tools": [missing_tool_id],
                "nodes": [
                    {"id": "s", "type": "StartEvent", "name": "Start"},
                    {
                        "id": "t",
                        "type": "ServiceTask",
                        "name": "Run Tool",
                        "agent_id": "coder",
                        "required_tools": [missing_tool_id],
                    },
                    {"id": "e", "type": "EndEvent", "name": "End"},
                ],
                "edges": [
                    {"id": "e1", "source": "s", "target": "t"},
                    {"id": "e2", "source": "t", "target": "e"},
                ],
            },
        )
    )
    await db_session.commit()

    monkeypatch.setattr(
        decision_engine,
        "match_workflow_or_gap",
        AsyncMock(
            return_value={
                "status": "MATCH",
                "workflow_id": target_wf_id,
                "confidence": 0.91,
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
            resp = await client.post(
                "/api/v1/dispatch",
                json={"goal": "Run specialized missing tool workflow"},
            )
            assert resp.status_code == 201, resp.text
            data = resp.json()
            assert data["status"] == "WAITING_CHILD"
            assert data["action_taken"] == "BUILD_MISSING_TOOLS"
            assert missing_tool_id in data["preflight"]["missing_tools"]

            child_run = await db_session.get(
                WorkflowRunModel, uuid.UUID(data["child_run_id"])
            )
            assert child_run is not None
            assert child_run.workflow_id == "tool_builder_pipeline"
            assert child_run.context["dispatch_depth"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_dispatch_no_match_invokes_meta_workflow_architect(
    db_session, monkeypatch
):
    """(d) NO_MATCH with allow_auto_build=True triggers CallActivity -> meta_workflow_architect."""
    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    await _ensure_workflow_from_yaml(db_session, META_ARCHITECT_YAML)

    monkeypatch.setattr(
        decision_engine,
        "match_workflow_or_gap",
        AsyncMock(
            return_value={
                "status": "NO_MATCH",
                "workflow_id": None,
                "confidence": 0.88,
                "provider": "mock",
                "missing_capabilities": ["kubernetes_chaos_testing"],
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
            resp = await client.post(
                "/api/v1/dispatch",
                json={"goal": "Run a full Kubernetes chaos drill across cluster"},
            )
            assert resp.status_code == 201, resp.text
            data = resp.json()
            assert data["status"] == "WAITING_CHILD"
            assert data["action_taken"] == "BUILD_MISSING_WORKFLOW"

            child_run = await db_session.get(
                WorkflowRunModel, uuid.UUID(data["child_run_id"])
            )
            assert child_run is not None
            assert child_run.workflow_id == "meta_workflow_architect"
            assert child_run.context["dispatch_depth"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_concierge_simple_chat_stays_on_fast_path(db_session, monkeypatch):
    """(e) Simple chat in Concierge MUST NOT enter master_dispatch_pipeline."""
    await _ensure_workflow_from_yaml(db_session, MASTER_DISPATCH_YAML)
    monkeypatch.setattr(
        concierge_agent,
        "_classify_intent",
        AsyncMock(
            return_value={
                "intent": "chat",
                "workflow_id": None,
                "confidence": 0.95,
                "provider": "mock",
            }
        ),
    )
    monkeypatch.setattr(
        concierge_agent,
        "_try_ollama_chat_with_tools",
        AsyncMock(return_value=("Hello! All systems nominal.", [])),
    )

    res = await concierge_agent.handle_chat(
        db_session, ConciergeChatRequest(message="hello there")
    )
    executed_names = [t.get("tool") for t in (res.tool_calls_executed or [])]
    assert "master_dispatch" not in executed_names
