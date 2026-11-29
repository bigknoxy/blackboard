"""Popperian falsification tests for Issue #44:
Stateless Event-Driven Post-HITL Continuation Architecture.
"""

import json
import uuid
from unittest.mock import AsyncMock

import pytest

from app import continuation as continuation_mod
from app.continuation import ContinuationEngine
from app.models import HITLTicketModel


def _make_ticket(
    *,
    status: str = "APPROVED",
    tool_id: str = "bash_executor",
    execution_result=None,
    origin_channel: str = "telegram",
    continuation_depth: int = 0,
    continuation_status: str = "PENDING",
    user_message: str = "I want to know if you have access to gh cli",
) -> HITLTicketModel:
    return HITLTicketModel(
        id=uuid.uuid4(),
        workflow_id="code_review_pipeline",
        task_id=f"concierge-chat-{uuid.uuid4().hex[:6]}",
        agent_id="concierge-admin",
        gate_type="tool_approval",
        tool_id=tool_id,
        tool_arguments={
            "command": "gh --version",
            "_continuation": {
                "continuation_type": "concierge_followup",
                "origin_channel": origin_channel,
                "origin_chat_id": "123456",
                "user_message": user_message,
                "agent_id": "concierge-admin",
                "continuation_depth": continuation_depth,
                "continuation_status": continuation_status,
            },
        },
        status=status,
        execution_result=execution_result,
    )


@pytest.mark.asyncio
async def test_approved_failed_command_sends_grounded_followup_and_marks_completed(
    db_session, fake_redis, monkeypatch
):
    """(a) Approved tool with exit_code=127 produces accurate failure follow-up (never claims success)."""
    monkeypatch.setattr(continuation_mod, "get_redis", lambda: fake_redis)
    tg_mock = AsyncMock(return_value={"telegram": {"ok": True}})
    monkeypatch.setattr(continuation_mod.channel_gateway, "notify_text", tg_mock)

    published = []
    orig_publish = fake_redis.publish

    async def capture_publish(channel, payload):
        published.append((channel, json.loads(payload)))
        return await orig_publish(channel, payload)

    monkeypatch.setattr(fake_redis, "publish", capture_publish)

    ticket = _make_ticket(
        status="APPROVED",
        execution_result={
            "status": "FAILED",
            "exit_code": 127,
            "stdout": "",
            "stderr": "/bin/sh: 1: gh: not found",
        },
    )
    db_session.add(ticket)
    await db_session.commit()

    engine = ContinuationEngine()
    res = await engine.handle_ticket_resolved(db_session, ticket.id)
    assert res is not None
    assert "did NOT succeed" in res["reply"]
    assert "127" in res["reply"]
    assert "gh: not found" in res["reply"]

    tg_mock.assert_awaited_once()
    assert any(ev.get("event") == "concierge.followup" for _, ev in published)

    await db_session.refresh(ticket)
    assert ticket.tool_arguments["_continuation"]["continuation_status"] == "COMPLETED"


@pytest.mark.asyncio
async def test_rejected_ticket_sends_polite_rejection_followup(
    db_session, fake_redis, monkeypatch
):
    """(b) Rejected ticket produces grounded rejection acknowledgement without claiming execution."""
    monkeypatch.setattr(continuation_mod, "get_redis", lambda: fake_redis)
    tg_mock = AsyncMock(return_value={"telegram": {"ok": True}})
    monkeypatch.setattr(continuation_mod.channel_gateway, "notify_text", tg_mock)

    ticket = _make_ticket(status="REJECTED", execution_result=None)
    db_session.add(ticket)
    await db_session.commit()

    engine = ContinuationEngine()
    res = await engine.handle_ticket_resolved(db_session, ticket.id)
    assert res is not None
    assert "rejected" in res["reply"].lower()
    assert "no command was run" in res["reply"].lower()
    tg_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_continuation_idempotency_sends_followup_exactly_once(
    db_session, fake_redis, monkeypatch
):
    """(c) Double-dispatching the same resolved ticket MUST deliver follow-up exactly once."""
    monkeypatch.setattr(continuation_mod, "get_redis", lambda: fake_redis)
    tg_mock = AsyncMock(return_value={"telegram": {"ok": True}})
    monkeypatch.setattr(continuation_mod.channel_gateway, "notify_text", tg_mock)

    ticket = _make_ticket(
        status="APPROVED",
        execution_result={"status": "EXECUTED", "exit_code": 0, "stdout": "gh version 2.60.0"},
    )
    db_session.add(ticket)
    await db_session.commit()

    engine = ContinuationEngine()
    first = await engine.handle_ticket_resolved(db_session, ticket.id)
    second = await engine.handle_ticket_resolved(db_session, ticket.id)

    assert first is not None
    assert second is None
    assert tg_mock.await_count == 1


@pytest.mark.asyncio
async def test_continuation_recursion_guard_blocks_depth_gte_1(
    db_session, fake_redis, monkeypatch
):
    """(d) continuation_depth >= 1 MUST be skipped with SKIPPED_DEPTH_LIMIT."""
    monkeypatch.setattr(continuation_mod, "get_redis", lambda: fake_redis)
    tg_mock = AsyncMock(return_value={"telegram": {"ok": True}})
    monkeypatch.setattr(continuation_mod.channel_gateway, "notify_text", tg_mock)

    ticket = _make_ticket(
        status="APPROVED",
        continuation_depth=1,
        execution_result={"exit_code": 0, "stdout": "ok"},
    )
    db_session.add(ticket)
    await db_session.commit()

    engine = ContinuationEngine()
    res = await engine.handle_ticket_resolved(db_session, ticket.id)
    assert res is None
    assert tg_mock.await_count == 0

    await db_session.refresh(ticket)
    assert (
        ticket.tool_arguments["_continuation"]["continuation_status"]
        == "SKIPPED_DEPTH_LIMIT"
    )


@pytest.mark.asyncio
async def test_startup_sweep_recovers_pending_continuations(
    db_session, fake_redis, monkeypatch
):
    """(e) sweep_pending_continuations recovers resolved tickets whose continuation is PENDING."""
    monkeypatch.setattr(continuation_mod, "get_redis", lambda: fake_redis)
    tg_mock = AsyncMock(return_value={"telegram": {"ok": True}})
    monkeypatch.setattr(continuation_mod.channel_gateway, "notify_text", tg_mock)

    ticket = _make_ticket(
        status="APPROVED",
        origin_channel="cockpit",
        continuation_status="PENDING",
        execution_result={"exit_code": 0, "stdout": "recovered"},
    )
    db_session.add(ticket)
    await db_session.commit()

    engine = ContinuationEngine()
    recovered = await engine.sweep_pending_continuations(db_session)
    assert recovered >= 1

    await db_session.refresh(ticket)
    assert ticket.tool_arguments["_continuation"]["continuation_status"] == "COMPLETED"
