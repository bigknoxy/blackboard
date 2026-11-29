import asyncio
import inspect
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal, get_redis
from app.models import (
    BlackboardEntryModel,
    HITLTicketModel,
)
from app.channel_gateway import channel_gateway

logger = logging.getLogger("blackboard.continuation")
REDIS_EVENTS_CHANNEL = "channel:blackboard:events"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class ContinuationEngine:
    async def _acquire_lease(self, ticket_id: uuid.UUID) -> tuple:
        redis_client = get_redis()
        if inspect.isawaitable(redis_client):
            redis_client = await redis_client
        worker_id = f"continuation-{uuid.uuid4().hex[:8]}"
        acquired = await redis_client.set(
            f"continuation:{ticket_id}:lease", worker_id, nx=True, ex=60
        )
        return redis_client, worker_id, bool(acquired)

    def _format_followup(self, ticket: HITLTicketModel, cont: Dict[str, Any]) -> str:
        status = (ticket.status or "").upper()
        user_message = cont.get("user_message") or ""
        tool_id = ticket.tool_id or "tool"
        result = ticket.execution_result if isinstance(ticket.execution_result, dict) else (ticket.execution_result or {})
        if not isinstance(result, dict):
            result = {"value": result} if result is not None else {}

        if status == "REJECTED":
            return (
                f"Follow-up: Your earlier request \"{user_message}\" was not approved. "
                f"The `{tool_id}` action was rejected, so no command was run. "
                "Let me know if you'd like to try a different approach."
            )

        exit_code = result.get("exit_code")
        stdout = (result.get("stdout") or "").strip()
        stderr = (result.get("stderr") or "").strip()
        err = result.get("error")
        tool_status = str(result.get("status") or "").upper()
        failed = (
            (exit_code not in (None, 0))
            or tool_status in ("FAILED", "ERROR", "TIMEOUT")
            or bool(err and tool_status not in ("SUCCESS", "EXECUTED"))
        )

        if failed:
            detail = stderr or err or stdout or "no additional output"
            ec = exit_code if exit_code is not None else "?"
            return (
                f"Follow-up: The `{tool_id}` command finished with exit code {ec} and did NOT succeed. "
                f"Details: {detail[:800]}"
            )
        out = stdout or result.get("output") or result.get("message") or "no output"
        ec = 0 if exit_code is None else exit_code
        return (
            f"Follow-up: The `{tool_id}` command succeeded (exit code {ec}). "
            f"Output: {str(out)[:800]}"
        )

    async def handle_ticket_resolved(
        self, session: AsyncSession, ticket_id: uuid.UUID
    ) -> Optional[Dict[str, Any]]:
        ticket = await session.get(HITLTicketModel, ticket_id)
        if not ticket:
            return None

        tool_args = dict(ticket.tool_arguments or {})
        cont = tool_args.get("_continuation")
        if not isinstance(cont, dict):
            return None
        if cont.get("continuation_status") == "COMPLETED":
            return None

        depth = int(cont.get("continuation_depth", 0) or 0)
        if depth >= 1:
            updated_cont = dict(cont)
            updated_cont["continuation_status"] = "SKIPPED_DEPTH_LIMIT"
            new_args = dict(ticket.tool_arguments or {})
            new_args["_continuation"] = updated_cont
            ticket.tool_arguments = new_args
            await session.commit()
            return None

        redis_client, worker_id, acquired = await self._acquire_lease(ticket_id)
        if not acquired:
            return None

        try:
            ctype = cont.get("continuation_type")
            origin_channel = cont.get("origin_channel") or "cockpit"
            reply_text = None

            if ctype == "concierge_followup":
                reply_text = self._format_followup(ticket, cont)

                if origin_channel == "telegram":
                    try:
                        await channel_gateway.notify_text(reply_text)
                    except Exception as exc:
                        logger.warning("Telegram follow-up delivery failed: %s", exc)

                try:
                    await redis_client.publish(
                        REDIS_EVENTS_CHANNEL,
                        json.dumps(
                            {
                                "event": "concierge.followup",
                                "ticket_id": str(ticket.id),
                                "tool_id": ticket.tool_id,
                                "decision": ticket.status,
                                "origin_channel": origin_channel,
                                "reply": reply_text,
                                "execution_result": ticket.execution_result,
                            }
                        ),
                    )
                except Exception as exc:
                    logger.warning("Redis follow-up publish failed: %s", exc)

                try:
                    entry = BlackboardEntryModel(
                        workflow_id=ticket.workflow_id,
                        task_id=ticket.task_id,
                        agent_id=ticket.agent_id,
                        entry_type="test_result",
                        content=reply_text,
                        metadata_={
                            "hitl_ticket_id": str(ticket.id),
                            "continuation": True,
                        },
                    )
                    session.add(entry)
                    await session.commit()
                except Exception as exc:
                    logger.warning("Blackboard follow-up log failed: %s", exc)

            elif ctype == "worker_task_resume":
                try:
                    await redis_client.xadd(
                        "stream:tasks",
                        {
                            "ticket_id": str(ticket.id),
                            "tool_result": json.dumps(ticket.execution_result or {}),
                        },
                    )
                except Exception as exc:
                    logger.warning("worker_task_resume enqueue failed: %s", exc)

            completed_cont = dict(cont)
            completed_cont["continuation_status"] = "COMPLETED"
            completed_cont["completed_at"] = utcnow().isoformat()
            new_args = dict(ticket.tool_arguments or {})
            new_args["_continuation"] = completed_cont
            ticket.tool_arguments = new_args
            await session.commit()
        finally:
            try:
                await redis_client.delete(f"continuation:{ticket_id}:lease")
            except Exception:
                pass

        return {"ticket_id": str(ticket.id), "reply": reply_text}

    def schedule_ticket_resolved(self, ticket_id: uuid.UUID) -> None:
        async def _runner():
            try:
                async with AsyncSessionLocal() as session:
                    await self.handle_ticket_resolved(session, ticket_id)
            except Exception as exc:
                logger.exception("Scheduled continuation failed for %s: %s", ticket_id, exc)

        try:
            asyncio.create_task(_runner())
        except RuntimeError:
            pass

    async def sweep_pending_continuations(self, session: AsyncSession) -> int:
        stmt = select(HITLTicketModel).where(
            HITLTicketModel.status.in_(["APPROVED", "REJECTED"])
        )
        res = await session.execute(stmt)
        tickets = list(res.scalars().all())
        count = 0
        for ticket in tickets:
            cont = (ticket.tool_arguments or {}).get("_continuation")
            if not isinstance(cont, dict):
                continue
            if cont.get("continuation_status") != "PENDING":
                continue
            result = await self.handle_ticket_resolved(session, ticket.id)
            if result is not None:
                count += 1
        return count


continuation_engine = ContinuationEngine()