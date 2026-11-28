"""Popperian falsification tests for Issue #27:
- Composable CallActivity sub-workflows with dispatch_depth <= 1 recursion guard
- Bounded AWAITING_CLARIFICATION loop (<= 3 questions, max 1 round) + /clarify API
- Deterministic tool_builder_pipeline.yaml & HITL-gated ToolRegistrationTask
"""

from pathlib import Path
import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.database import get_db
from app.main import app
from app.models import (
    AgentModel,
    BlackboardEntryModel,
    MCPToolModel,
    WorkflowModel,
    WorkflowRunModel,
)
from app.workflow_engine import (
    ClarificationStateError,
    RecursionGuardViolation,
    ToolRegistrationError,
    WorkflowDispatchDepthExceeded,
    WorkflowEngine,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOL_BUILDER_YAML = REPO_ROOT / "workflows" / "tool_builder_pipeline.yaml"


@pytest.mark.asyncio
async def test_call_activity_spawns_child_pauses_and_resumes_parent(db_session):
    """Parent CallActivity pauses in WAITING_CHILD and auto-resumes when child completes."""
    engine = WorkflowEngine()
    suffix = uuid.uuid4().hex[:8]

    child_wf = WorkflowModel(
        id=f"child_wf_{suffix}",
        name="Child Workflow",
        description="Child sub-workflow",
        state_graph={
            "nodes": [
                {"id": "c_start", "type": "StartEvent", "name": "Start"},
                {
                    "id": "c_task",
                    "type": "ServiceTask",
                    "name": "Child Work",
                    "agent_id": "architect",
                    "entry_type": "spec",
                },
                {"id": "c_end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [
                {"id": "ce1", "source": "c_start", "target": "c_task"},
                {"id": "ce2", "source": "c_task", "target": "c_end"},
            ],
        },
    )
    parent_wf = WorkflowModel(
        id=f"parent_wf_{suffix}",
        name="Parent Workflow",
        description="Parent workflow calling child",
        state_graph={
            "nodes": [
                {"id": "p_start", "type": "StartEvent", "name": "Start"},
                {
                    "id": "p_call",
                    "type": "CallActivity",
                    "name": "Invoke Child",
                    "workflow_id": child_wf.id,
                    "input_mapping": {"goal_spec": "child_goal"},
                },
                {"id": "p_end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [
                {"id": "pe1", "source": "p_start", "target": "p_call"},
                {"id": "pe2", "source": "p_call", "target": "p_end"},
            ],
        },
    )
    db_session.add_all([child_wf, parent_wf])
    await db_session.commit()

    parent_run = await engine.start_workflow_run(
        db_session,
        parent_wf,
        "Run parent goal",
        context={"goal_spec": "build-widget"},
    )
    await db_session.refresh(parent_run)

    assert parent_run.status == "WAITING_CHILD"
    assert parent_run.context["dispatch_depth"] == 0
    child_run_id = parent_run.context.get("child_run_id")
    assert child_run_id is not None

    child_run = await db_session.get(WorkflowRunModel, uuid.UUID(child_run_id))
    assert child_run is not None
    assert child_run.status == "RUNNING"
    assert child_run.context["parent_run_id"] == str(parent_run.id)
    assert child_run.context["dispatch_depth"] == 1
    assert child_run.context["child_goal"] == "build-widget"

    # Complete child task -> child completes -> parent auto-resumes to EndEvent -> COMPLETED
    await engine.advance_from_node(db_session, child_wf, child_run, "c_task")
    await db_session.refresh(child_run)
    await db_session.refresh(parent_run)

    assert child_run.status == "COMPLETED"
    assert parent_run.status == "COMPLETED"


@pytest.mark.asyncio
async def test_call_activity_enforces_strict_recursion_guard_depth_1(db_session):
    """dispatch_depth > 1 MUST fail deterministically with WorkflowDispatchDepthExceeded."""
    engine = WorkflowEngine()
    suffix = uuid.uuid4().hex[:8]

    grandchild_wf = WorkflowModel(
        id=f"grandchild_wf_{suffix}",
        name="Grandchild",
        description="Should never be reached",
        state_graph={
            "nodes": [
                {"id": "g_start", "type": "StartEvent", "name": "Start"},
                {"id": "g_end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [{"id": "ge1", "source": "g_start", "target": "g_end"}],
        },
    )
    child_calling_wf = WorkflowModel(
        id=f"child_calling_wf_{suffix}",
        name="Recursive Child",
        description="Attempts illegal nested CallActivity",
        state_graph={
            "nodes": [
                {"id": "cc_start", "type": "StartEvent", "name": "Start"},
                {
                    "id": "cc_call",
                    "type": "CallActivity",
                    "name": "Nested Call",
                    "workflow_id": grandchild_wf.id,
                },
                {"id": "cc_end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [
                {"id": "cce1", "source": "cc_start", "target": "cc_call"},
                {"id": "cce2", "source": "cc_call", "target": "cc_end"},
            ],
        },
    )
    db_session.add_all([grandchild_wf, child_calling_wf])
    await db_session.commit()

    with pytest.raises((WorkflowDispatchDepthExceeded, RecursionGuardViolation)):
        await engine.start_workflow_run(
            db_session,
            child_calling_wf,
            "Attempt illegal depth 2",
            context={"dispatch_depth": 1},
        )

    runs = (
        await db_session.execute(
            select(WorkflowRunModel).where(
                WorkflowRunModel.workflow_id == child_calling_wf.id
            )
        )
    ).scalars().all()
    assert len(runs) == 1
    assert runs[0].status == "FAILED"


@pytest.mark.asyncio
async def test_clarification_caps_questions_resumes_via_api_and_blocks_second_round(
    db_session,
):
    """ClarificationTask caps questions at <=3, resumes via /clarify, and enforces max 1 round."""
    engine = WorkflowEngine()
    suffix = uuid.uuid4().hex[:8]

    wf = WorkflowModel(
        id=f"clarify_wf_{suffix}",
        name="Clarification Workflow",
        description="Tests bounded clarification",
        state_graph={
            "nodes": [
                {"id": "start", "type": "StartEvent", "name": "Start"},
                {
                    "id": "ask_user",
                    "type": "ClarificationTask",
                    "name": "Ask Clarifying Questions",
                    "questions": [
                        "Target environment?",
                        "Auth method?",
                        "Output format?",
                        "Extra question 4 (must be capped)",
                        "Extra question 5 (must be capped)",
                    ],
                },
                {"id": "end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "target": "ask_user"},
                {"id": "e2", "source": "ask_user", "target": "end"},
            ],
        },
    )
    db_session.add(wf)
    await db_session.commit()

    run = await engine.start_workflow_run(db_session, wf, "Ambiguous request")
    await db_session.refresh(run)

    assert run.status == "AWAITING_CLARIFICATION"
    questions = run.context.get("clarification_questions") or []
    assert len(questions) == 3

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            resp = await client.post(
                f"/api/v1/workflows/runs/{run.id}/clarify",
                json={
                    "answers": ["production", "oauth2", "json"],
                    "reviewer_id": "operator-1",
                },
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["status"] == "COMPLETED"
            assert data["context"]["clarification_answered"] is True
            assert len(data["context"]["clarification_answers"]) == 3

            # Second clarify call must be rejected with 409 Conflict
            resp2 = await client.post(
                f"/api/v1/workflows/runs/{run.id}/clarify",
                json={"answers": ["again"]},
            )
            assert resp2.status_code == 409
    finally:
        app.dependency_overrides.pop(get_db, None)

    # Verify Blackboard logged both clarification_request and clarification_answer
    entries = (
        await db_session.execute(
            select(BlackboardEntryModel).where(
                BlackboardEntryModel.workflow_id == wf.id
            )
        )
    ).scalars().all()
    entry_types = {e.entry_type for e in entries}
    assert "clarification_request" in entry_types
    assert "clarification_answer" in entry_types


@pytest.mark.asyncio
async def test_clarification_blocks_second_round_in_same_workflow(db_session):
    """A workflow with two ClarificationTasks MUST fail on the second round."""
    engine = WorkflowEngine()
    suffix = uuid.uuid4().hex[:8]

    wf = WorkflowModel(
        id=f"two_round_clarify_{suffix}",
        name="Two Round Clarify",
        description="Must fail on round 2",
        state_graph={
            "nodes": [
                {"id": "start", "type": "StartEvent", "name": "Start"},
                {
                    "id": "ask_1",
                    "type": "ClarificationTask",
                    "name": "Round 1",
                    "questions": ["Q1?"],
                },
                {
                    "id": "ask_2",
                    "type": "ClarificationTask",
                    "name": "Round 2",
                    "questions": ["Q2?"],
                },
                {"id": "end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "target": "ask_1"},
                {"id": "e2", "source": "ask_1", "target": "ask_2"},
                {"id": "e3", "source": "ask_2", "target": "end"},
            ],
        },
    )
    db_session.add(wf)
    await db_session.commit()

    run = await engine.start_workflow_run(db_session, wf, "Need answers")
    assert run.status == "AWAITING_CLARIFICATION"

    with pytest.raises(ClarificationStateError):
        await engine.clarify_workflow_run(db_session, wf, run, ["Answer 1"])

    await db_session.refresh(run)
    assert run.status == "FAILED"


@pytest.mark.asyncio
async def test_tool_builder_pipeline_yaml_bpmn_roundtrip_and_preflight(db_session):
    """tool_builder_pipeline.yaml parses, round-trips through BPMN, and passes preflight."""
    engine = WorkflowEngine()
    raw_yaml = TOOL_BUILDER_YAML.read_text(encoding="utf-8")
    parsed = engine.parse_yaml_to_graph(raw_yaml)
    normalized = engine.normalize_state_graph(parsed)

    assert parsed["id"] == "tool_builder_pipeline"
    assert "tool_creation" in parsed["capability_tags"]
    assert "bash_executor" in parsed["required_tools"]

    bpmn_xml = engine.graph_to_bpmn_xml(parsed["id"], parsed["name"], normalized)
    assert "bpmn:userTask" in bpmn_xml
    roundtripped = engine.bpmn_xml_to_graph(bpmn_xml)
    node_types = {n["id"]: n["type"] for n in roundtripped["nodes"]}
    assert node_types["stage_register_tool"] == "ToolRegistrationTask"

    # Seed required tools & agents for preflight
    tool_contracts = {
        "repo_search": ("query_keyword", "code_snippet"),
        "ast_complexity_analyzer": ("code_snippet", "ast_report"),
        "pytest_sandbox_runner": ("test_suite", "test_results"),
        "bash_executor": ("shell_command", "command_output"),
        "static_security_scanner": ("ast_report", "security_audit_report"),
    }
    for tid, (c_type, p_type) in tool_contracts.items():
        t = await db_session.get(MCPToolModel, tid)
        if t is None:
            db_session.add(
                MCPToolModel(
                    id=tid,
                    name=tid,
                    description=tid,
                    consumes_type=c_type,
                    produces_type=p_type,
                    requires_approval=(tid == "bash_executor"),
                )
            )
        else:
            t.consumes_type = c_type
            t.produces_type = p_type

    agent_tools = {
        "architect": {"repo_search", "ast_complexity_analyzer"},
        "coder": {"repo_search", "ast_complexity_analyzer"},
        "qa-tester": {"pytest_sandbox_runner", "bash_executor", "repo_search"},
        "sec-auditor": {"ast_complexity_analyzer", "static_security_scanner"},
    }
    for aid, tools_set in agent_tools.items():
        a = await db_session.get(AgentModel, aid)
        if a is None:
            db_session.add(
                AgentModel(
                    id=aid,
                    name=aid,
                    role=aid,
                    system_prompt=aid,
                    allowed_tools=sorted(tools_set),
                )
            )
        else:
            a.allowed_tools = sorted(set(a.allowed_tools or []) | tools_set)

    suffix = uuid.uuid4().hex[:8]
    wf = WorkflowModel(
        id=f"tool_builder_preflight_{suffix}",
        name=parsed["name"],
        description=parsed["description"],
        state_graph=normalized,
    )
    db_session.add(wf)
    await db_session.commit()

    preflight = await engine.preflight_check_workflow(
        db_session,
        wf.id,
        required_capabilities=parsed["capability_tags"],
    )
    assert preflight["ready"] is True, preflight


@pytest.mark.asyncio
async def test_tool_registration_task_requires_hitl_approval(db_session):
    """ToolRegistrationTask MUST refuse unapproved registration and succeed after HITL approval."""
    engine = WorkflowEngine()
    suffix = uuid.uuid4().hex[:8]
    tool_id = f"custom_echo_tool_{suffix}"

    wf = WorkflowModel(
        id=f"tool_reg_wf_{suffix}",
        name="Tool Registration Test",
        description="Tests HITL gating before registering a tool",
        state_graph={
            "nodes": [
                {"id": "start", "type": "StartEvent", "name": "Start"},
                {
                    "id": "reg",
                    "type": "ToolRegistrationTask",
                    "name": "Register Tool",
                    "approval_node_id": "stage_tool_hitl",
                },
                {"id": "end", "type": "EndEvent", "name": "End"},
            ],
            "edges": [
                {"id": "e1", "source": "start", "target": "reg"},
                {"id": "e2", "source": "reg", "target": "end"},
            ],
        },
    )
    db_session.add(wf)
    await db_session.commit()

    reg_spec = {
        "tool_id": tool_id,
        "description": "Echo tool created via pipeline",
        "consumes_type": "text_input",
        "produces_type": "text_output",
        "command": "echo hello",
    }

    # 1. Without HITL approval -> MUST fail with ToolRegistrationError
    with pytest.raises(ToolRegistrationError):
        await engine.start_workflow_run(
            db_session,
            wf,
            "Register without approval",
            context={"tool_registration": reg_spec},
        )
    assert await db_session.get(MCPToolModel, tool_id) is None

    # 2. With HITL approval -> MUST register tool in mcp_tools with requires_approval=True
    ok_run = await engine.start_workflow_run(
        db_session,
        wf,
        "Register with approval",
        context={
            "tool_registration": reg_spec,
            "approved_workflow_nodes": ["stage_tool_hitl"],
        },
    )
    await db_session.refresh(ok_run)
    assert ok_run.status == "COMPLETED"
    created_tool = await db_session.get(MCPToolModel, tool_id)
    assert created_tool is not None
    assert created_tool.requires_approval is True
