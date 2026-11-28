"""Popperian falsification & integration tests for Issue #29:
- Append-only DispatchRecordModel ledger populated on Master Dispatch & updated on completion/rework
- GET /api/v1/dispatch/records inspection endpoint
- Overnight copy-on-write Dreaming dispatch analysis (dream_dispatch_improvements) via POST /api/v1/memory/dream
- Morning proposal retrieval via GET /api/v1/memory/dream/proposals
- Strict copy-on-write guarantee: dreaming MUST NEVER silently mutate live workflows or mcp_tools
"""

from pathlib import Path
import uuid
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.database import get_db
from app.decision_engine import decision_engine
from app.main import app
from app.models import (
    AgentModel,
    BlackboardEntryModel,
    DispatchRecordModel,
    MCPToolModel,
    WorkflowModel,
    WorkflowRunModel,
)
from app.workflow_engine import WorkflowEngine

REPO_ROOT = Path(__file__).resolve().parents[2]
MASTER_DISPATCH_YAML = REPO_ROOT / "workflows" / "master_dispatch_pipeline.yaml"


async def _ensure_master_dispatch(session) -> WorkflowModel:
    engine = WorkflowEngine()
    existing = await session.get(WorkflowModel, "master_dispatch_pipeline")
    if existing is not None:
        return existing
    raw_yaml = MASTER_DISPATCH_YAML.read_text(encoding="utf-8")
    parsed = engine.parse_yaml_to_graph(raw_yaml)
    state_graph = engine.ensure_lifecycle_events(engine.normalize_state_graph(parsed))
    wf = WorkflowModel(
        id="master_dispatch_pipeline",
        name=parsed["name"],
        description=parsed.get("description", ""),
        state_graph=state_graph,
        yaml_source=raw_yaml,
        bpmn_xml=engine.graph_to_bpmn_xml(
            "master_dispatch_pipeline", parsed["name"], state_graph
        ),
    )
    session.add(wf)
    await session.commit()
    await session.refresh(wf)
    return wf


@pytest.mark.asyncio
async def test_dispatch_writes_append_only_ledger_and_updates_on_completion(
    db_session, monkeypatch
):
    """Master Dispatch writes a DispatchRecordModel row and marks COMPLETED when child finishes."""
    await _ensure_master_dispatch(db_session)
    suffix = uuid.uuid4().hex[:8]
    tool_id = f"ledger_tool_{suffix}"
    agent_id = f"ledger_agent_{suffix}"
    wf_id = f"ledger_wf_{suffix}"

    target_wf = WorkflowModel(
        id=wf_id,
        name="Ledger Target",
        description="Target for ledger verification",
        state_graph={
            "required_tools": [tool_id],
            "nodes": [
                {"id": "s", "type": "StartEvent", "name": "Start"},
                {
                    "id": "t",
                    "type": "ServiceTask",
                    "name": "Run",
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
    )
    db_session.add_all(
        [
            MCPToolModel(
                id=tool_id,
                name=tool_id,
                description="Ledger tool",
                consumes_type="text",
                produces_type="out",
            ),
            AgentModel(
                id=agent_id,
                name=agent_id,
                role="worker",
                system_prompt="worker",
                allowed_tools=[tool_id],
            ),
            target_wf,
        ]
    )
    await db_session.commit()

    monkeypatch.setattr(
        decision_engine,
        "match_workflow_or_gap",
        AsyncMock(
            return_value={
                "status": "MATCH",
                "workflow_id": wf_id,
                "confidence": 0.93,
                "latency_ms": 42.5,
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
                json={"goal": f"Execute ledger verification {suffix}"},
            )
            assert resp.status_code == 201, resp.text
            dispatched = resp.json()
            run_id = dispatched["run_id"]
            child_run_id = dispatched["child_run_id"]
            assert child_run_id is not None

            # Verify ledger entry exists via API
            rec_resp = await client.get("/api/v1/dispatch/records?limit=20")
            assert rec_resp.status_code == 200
            records = rec_resp.json()
            rec = next((r for r in records if r["run_id"] == run_id), None)
            assert rec is not None
            assert rec["decision_status"] == "MATCH"
            assert rec["matched_workflow_id"] == wf_id
            assert rec["target_run_id"] == child_run_id
            assert rec["final_outcome"] == "PENDING"

            # Complete child run -> parent Master Dispatch completes -> ledger updates to COMPLETED
            child_run = await db_session.get(WorkflowRunModel, uuid.UUID(child_run_id))
            engine = WorkflowEngine()
            await engine.advance_from_node(db_session, target_wf, child_run, "t")

            rec_resp2 = await client.get("/api/v1/dispatch/records?limit=20")
            rec2 = next((r for r in rec_resp2.json() if r["run_id"] == run_id), None)
            assert rec2 is not None
            assert rec2["final_outcome"] == "COMPLETED"
            assert rec2["completed_at"] is not None
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_overnight_dreaming_clusters_gaps_and_is_strictly_copy_on_write(
    db_session,
):
    """Overnight Dreaming clusters missing tools, NO_MATCH goals & high-rework workflows without mutating live tables."""
    suffix = uuid.uuid4().hex[:8]
    missing_tool = f"k8s_chaos_tool_{suffix}"
    noisy_wf = f"noisy_wf_{suffix}"

    # Seed append-only dispatch records simulating overnight activity
    db_session.add_all(
        [
            DispatchRecordModel(
                run_id=f"r1_{suffix}",
                goal=f"Run chaos test 1 {suffix}",
                decision_status="MATCH",
                matched_workflow_id=noisy_wf,
                missing_tools=[missing_tool],
                final_outcome="COMPLETED",
                rework_count=3,
            ),
            DispatchRecordModel(
                run_id=f"r2_{suffix}",
                goal=f"Run chaos test 2 {suffix}",
                decision_status="MATCH",
                matched_workflow_id=noisy_wf,
                missing_tools=[missing_tool],
                final_outcome="REWORK_HEAVY",
                rework_count=2,
            ),
            DispatchRecordModel(
                run_id=f"r3_{suffix}",
                goal=f"Synthesize Terraform DR failover {suffix}",
                decision_status="NO_MATCH",
                matched_workflow_id=None,
                missing_tools=[],
                final_outcome="COMPLETED",
                rework_count=0,
            ),
        ]
    )
    await db_session.commit()

    # Snapshot live workflow & tool counts before dreaming
    wf_before = len((await db_session.execute(select(WorkflowModel.id))).scalars().all())
    tools_before = len((await db_session.execute(select(MCPToolModel.id))).scalars().all())

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            # 1. Dry-run MUST analyze and emit proposals without persisting Blackboard entries
            dry_resp = await client.post(
                "/api/v1/memory/dream",
                json={"dry_run": True, "include_dispatch_analysis": True},
            )
            assert dry_resp.status_code == 200, dry_resp.text
            dry_analysis = dry_resp.json()["dispatch_analysis"]
            assert dry_analysis["dry_run"] is True
            assert dry_analysis["copy_on_write"] is True
            assert dry_analysis["persisted_entry_id"] is None
            proposal_types = {p["proposal_type"] for p in dry_analysis["proposals"]}
            assert "tool_gap" in proposal_types
            assert "workflow_gap" in proposal_types
            assert "workflow_optimization" in proposal_types

            tool_prop = next(
                p
                for p in dry_analysis["proposals"]
                if p["proposal_type"] == "tool_gap" and p["target_id"] == missing_tool
            )
            assert tool_prop["occurrences"] == 2

            # 2. Live dream pass persists copy-on-write dream_proposal and exposes it via API
            live_resp = await client.post(
                "/api/v1/memory/dream",
                json={"dry_run": False, "include_dispatch_analysis": True},
            )
            assert live_resp.status_code == 200, live_resp.text
            live_analysis = live_resp.json()["dispatch_analysis"]
            assert live_analysis["persisted_entry_id"] is not None

            prop_resp = await client.get("/api/v1/memory/dream/proposals?limit=10")
            assert prop_resp.status_code == 200
            proposal_ids = {p["id"] for p in prop_resp.json()}
            assert live_analysis["persisted_entry_id"] in proposal_ids
    finally:
        app.dependency_overrides.pop(get_db, None)

    # Copy-on-write invariant: live workflows and mcp_tools tables MUST NOT be mutated
    wf_after = len((await db_session.execute(select(WorkflowModel.id))).scalars().all())
    tools_after = len((await db_session.execute(select(MCPToolModel.id))).scalars().all())
    assert wf_after == wf_before
    assert tools_after == tools_before
    assert await db_session.get(MCPToolModel, missing_tool) is None
