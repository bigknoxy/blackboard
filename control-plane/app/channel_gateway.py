"""
channel_gateway.py — External Chat Channels Gateway (Telegram & Discord)

Implements SOLID Principles:
- Single Responsibility (SRP): Centralizes external channel communications,
  formatting, inline interactive buttons, and webhook callback processing.
- Open/Closed (OCP): Extensible channel abstractions (BaseChannel, TelegramChannel, DiscordChannel).
- Dependency Inversion (DIP): Workflow engine and MCP gateway depend on channel_gateway,
  not direct HTTP webhook calls or ad-hoc formatting.
"""

import asyncio
import html
import logging
import os
import json
import re
import uuid
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_redis, AsyncSessionLocal
from app.models import (
    HITLTicketModel,
    ApprovalPolicyModel,
    BlackboardEntryModel,
    AgentModel,
    WorkflowModel,
    WorkflowRunModel,
)
from app.schemas import (
    ChannelConfigRequest,
    ChannelIncomingMessage,
    ConciergeChatRequest,
    ToolInvokeRequest,
)

logger = logging.getLogger("blackboard.channel_gateway")


class BaseChannel(ABC):
    """Abstract interface for external notification & chat channels."""

    @abstractmethod
    async def send_text(self, text: str) -> Dict[str, Any]:
        """Send a standard text notification."""
        pass

    @abstractmethod
    async def send_hitl_notification(self, ticket: HITLTicketModel) -> Dict[str, Any]:
        """Send an interactive HITL approval card with inline decision buttons."""
        pass

    @abstractmethod
    async def send_workflow_completed(
        self,
        workflow_id: str,
        run_id: str,
        summary: str,
        status: str = "COMPLETED",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send a formatted workflow completion summary notification."""
        pass


class TelegramChannel(BaseChannel):
    """
    Interactive Telegram Bot Gateway:
    - Inbound commands (/status, /cockpit, /approvals, /steer) and natural chat
    - Outbound notifications with InlineKeyboardMarkup for 1-tap mobile decisions
    - Callback query processing (resolves tickets and graduates trust directly from Telegram)
    - Telegram Mini-App (TWA) launcher
    """

    def __init__(self):
        self.default_cockpit_url = os.getenv("COCKPIT_URL", "http://192.168.8.109:5173")

    async def get_credentials(self) -> Dict[str, Any]:
        redis_client = await get_redis()
        token = await redis_client.get("channel:telegram:token") or os.getenv("TELEGRAM_BOT_TOKEN", "")
        chat_id = await redis_client.get("channel:telegram:chat_id") or os.getenv("TELEGRAM_CHAT_ID", "")
        en_raw = await redis_client.get("channel:telegram:enabled")
        enabled = (str(en_raw).lower() in ("true", "1", "none")) if en_raw is not None else bool(token and chat_id)
        cockpit_url = await redis_client.get("channel:cockpit:url") or self.default_cockpit_url
        return {
            "token": str(token).strip() if token else "",
            "chat_id": str(chat_id).strip() if chat_id else "",
            "enabled": enabled,
            "cockpit_url": str(cockpit_url).strip(),
        }

    async def send_chat_action(self, action: str = "typing", chat_id: Optional[str] = None) -> Dict[str, Any]:
        """Send a chat action (such as 'typing') to Telegram."""
        creds = await self.get_credentials()
        tok = creds.get("token")
        target_chat = chat_id or creds.get("chat_id")
        if not tok or not target_chat:
            return {"status": "SKIPPED"}
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                res = await client.post(
                    f"https://api.telegram.org/bot{tok}/sendChatAction",
                    json={"chat_id": target_chat, "action": action},
                )
                return {"status": "SENT", "http_code": res.status_code}
        except Exception as exc:
            logger.debug("Telegram sendChatAction failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}

    @asynccontextmanager
    async def typing_indicator(self, token: Optional[str] = None, chat_id: Optional[str] = None):
        """
        Async context manager that sends an initial 'typing' action to the Telegram chat
        and continues pulsing it periodically (every 4.5s) while a long-running turn
        or LLM synthesis is being processed.
        """
        creds = await self.get_credentials()
        tok = token or creds.get("token")
        c_id = chat_id or creds.get("chat_id")

        if not tok or not c_id:
            yield
            return

        stop_event = asyncio.Event()

        async def _typing_loop():
            async with httpx.AsyncClient(timeout=4.0) as client:
                while not stop_event.is_set():
                    try:
                        await client.post(
                            f"https://api.telegram.org/bot{tok}/sendChatAction",
                            json={"chat_id": c_id, "action": "typing"},
                        )
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=4.5)
                    except (asyncio.TimeoutError, TimeoutError):
                        pass

        task = asyncio.create_task(_typing_loop())
        try:
            yield
        finally:
            stop_event.set()
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def send_text(self, text: str) -> Dict[str, Any]:
        creds = await self.get_credentials()
        if not creds["token"] or not creds["chat_id"] or not creds["enabled"]:
            return {"status": "SKIPPED", "reason": "not configured or disabled"}

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.post(
                    f"https://api.telegram.org/bot{creds['token']}/sendMessage",
                    json={
                        "chat_id": creds["chat_id"],
                        "text": text[:4000],
                        "parse_mode": "Markdown",
                    },
                )
                return {"status": "DELIVERED", "http_code": res.status_code}
        except Exception as exc:
            logger.warning("Telegram send_text failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}

    async def send_hitl_notification(self, ticket: HITLTicketModel) -> Dict[str, Any]:
        creds = await self.get_credentials()
        if not creds["token"] or not creds["chat_id"] or not creds["enabled"]:
            return {"status": "SKIPPED", "reason": "not configured or disabled"}

        # Command or args preview
        cmd_str = ""
        if ticket.tool_arguments and "command" in ticket.tool_arguments:
            cmd_str = f"\n`$ {ticket.tool_arguments['command']}`"

        card_text = (
            f"🔒 *[Blackboard HITL Gate]* Approval Required!\n\n"
            f"• *Tool:* `{ticket.tool_id}`\n"
            f"• *Agent:* `@{ticket.agent_id}`\n"
            f"• *Pipeline:* `{ticket.workflow_id}`\n"
            f"• *Gate Type:* `{ticket.gate_type}`\n"
            f"• *Ticket ID:* `{ticket.id}`"
            f"{cmd_str}\n\n"
            f"_Choose an action below to resolve immediately from Telegram:_"
        )

        cockpit_url = creds["cockpit_url"]
        # Telegram inline keyboard buttons: Approve Once, Always Allow, Reject, WebApp
        keyboard = [
            [
                {
                    "text": "✅ Approve Once",
                    "callback_data": f"hitl:{ticket.id}:APPROVED:once",
                },
                {
                    "text": "🛡️ Always Allow",
                    "callback_data": f"hitl:{ticket.id}:APPROVED:tool",
                },
                {
                    "text": "❌ Reject",
                    "callback_data": f"hitl:{ticket.id}:REJECTED:once",
                },
            ],
            self._cockpit_button_row(cockpit_url),
        ]

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.post(
                    f"https://api.telegram.org/bot{creds['token']}/sendMessage",
                    json={
                        "chat_id": creds["chat_id"],
                        "text": card_text,
                        "parse_mode": "Markdown",
                        "reply_markup": {"inline_keyboard": keyboard},
                    },
                )
                return {"status": "DELIVERED", "http_code": res.status_code}
        except Exception as exc:
            logger.warning("Telegram send_hitl_notification failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}

    @staticmethod
    def _cockpit_button_row(cockpit_url: str) -> List[Dict[str, Any]]:
        """Build a Telegram inline keyboard row linking to the Web Cockpit."""
        if cockpit_url.startswith("https://"):
            return [{"text": "🌐 Open Web Cockpit", "web_app": {"url": cockpit_url}}]
        return [{"text": "🌐 Open Web Cockpit", "url": cockpit_url}]

    async def send_workflow_completed(
        self,
        workflow_id: str,
        run_id: str,
        summary: str,
        status: str = "COMPLETED",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        creds = await self.get_credentials()
        target_chat = (metadata or {}).get("chat_id") or creds["chat_id"]
        if not creds["token"] or not target_chat or not creds["enabled"]:
            return {"status": "SKIPPED", "reason": "not configured or disabled"}

        icon = "✅" if status == "COMPLETED" else "⚠️"
        md_text = (
            f"{icon} **Workflow `{workflow_id}` {status}**\n"
            f"Run: `{run_id[:8]}`\n\n"
            f"{summary}"
        )
        # Chunk cleanly at <=3800 chars, attach cockpit button to final chunk only
        MAX_CHUNK = 3800
        chunks = [md_text[i:i + MAX_CHUNK] for i in range(0, max(1, len(md_text)), MAX_CHUNK)]
        cockpit_markup = {"inline_keyboard": [self._cockpit_button_row(creds["cockpit_url"])]}

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = None
                for i, chunk in enumerate(chunks):
                    is_last = (i == len(chunks) - 1)
                    formatted_html = ChannelGateway._markdown_to_telegram_html(chunk)
                    payload: Dict[str, Any] = {
                        "chat_id": target_chat,
                        "text": formatted_html,
                        "parse_mode": "HTML",
                    }
                    if is_last:
                        payload["reply_markup"] = cockpit_markup
                    res = await client.post(
                        f"https://api.telegram.org/bot{creds['token']}/sendMessage",
                        json=payload,
                    )
                    if res.status_code != 200:
                        fallback_payload: Dict[str, Any] = {
                            "chat_id": target_chat,
                            "text": chunk,
                        }
                        if is_last:
                            fallback_payload["reply_markup"] = cockpit_markup
                        res = await client.post(
                            f"https://api.telegram.org/bot{creds['token']}/sendMessage",
                            json=fallback_payload,
                        )
                return {"status": "DELIVERED", "http_code": res.status_code if res else 200}
        except Exception as exc:
            logger.warning("Telegram send_workflow_completed failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}

    async def handle_callback_query(
        self, callback_query: Dict[str, Any], session: AsyncSession
    ) -> Dict[str, Any]:
        """
        Process Telegram 1-tap inline button decision.
        Data format: "hitl:{ticket_id}:{decision}:{policy_mode}"
        """
        from app.mcp_gateway import mcp_gateway
        from app.workflow_engine import workflow_engine

        cb_id = callback_query.get("id")
        from_user = callback_query.get("from", {}).get("username") or str(
            callback_query.get("from", {}).get("id", "telegram_operator")
        )
        data = callback_query.get("data", "")
        message = callback_query.get("message", {})
        chat_id = str(message.get("chat", {}).get("id", ""))
        message_id = message.get("message_id")

        if data == "noop":
            await self._answer_callback(cb_id, "Ticket is already resolved.")
            return {"status": "NOOP"}

        parts = data.split(":")
        if len(parts) < 4 or parts[0] != "hitl":
            return {"status": "IGNORED", "reason": "invalid_callback_data"}

        _, ticket_id_str, decision, policy_mode = parts[:4]
        try:
            ticket_uuid = uuid.UUID(ticket_id_str)
        except ValueError:
            return {"status": "ERROR", "reason": "invalid_uuid"}

        ticket = await session.get(HITLTicketModel, ticket_uuid)
        if not ticket:
            await self._answer_callback(cb_id, "Ticket not found.")
            return {"status": "ERROR", "reason": "ticket_not_found"}

        creds = await self.get_credentials()
        cockpit_url = creds.get("cockpit_url", "http://localhost:5173")
        is_https = cockpit_url.startswith("https://")

        if ticket.status != "PENDING":
            status_icon = "✅" if ticket.status == "APPROVED" else "❌"
            await self._answer_callback(cb_id, f"Ticket already {ticket.status}.")
            resolved_text = (
                f"{status_icon} *[Ticket {ticket.status}]* Tool `{ticket.tool_id}`\n"
                f"• Already resolved with status `{ticket.status}`\n"
                f"• Resolved at: `{ticket.resolved_at.strftime('%Y-%m-%d %H:%M:%S UTC') if ticket.resolved_at else 'Earlier'}`"
            )
            keyboard = [
                [{"text": f"{status_icon} {ticket.status}", "callback_data": "noop"}],
                [{"text": "🌐 Open Web Cockpit", "web_app": {"url": cockpit_url}} if is_https else {"text": "🌐 Open Web Cockpit", "url": cockpit_url}],
            ]
            await self._edit_message_text(chat_id, message_id, resolved_text, reply_markup={"inline_keyboard": keyboard})
            return {"status": "ALREADY_RESOLVED"}

        # Immediate callback acknowledgment to stop spinner on Telegram client
        ack_text = f"Deciding: {decision} ({policy_mode})..."
        await self._answer_callback(cb_id, ack_text)

        # Resolve ticket in DB
        reviewer_tag = f"@{from_user}"
        ticket.status = decision
        ticket.reviewer_id = reviewer_tag
        ticket.reviewer_comment = f"Decided via Telegram 1-tap inline button ({decision}:{policy_mode})"
        ticket.resolved_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(ticket)

        tool_result = None
        # Execute tool if approved
        if decision == "APPROVED" and ticket.gate_type == "tool_approval" and ticket.tool_id:
            try:
                invoke_res = await mcp_gateway.invoke_tool(
                    session,
                    ToolInvokeRequest(
                        agent_id=ticket.agent_id,
                        workflow_id=ticket.workflow_id,
                        task_id=ticket.task_id,
                        tool_id=ticket.tool_id,
                        arguments=ticket.tool_arguments or {},
                        bypass_approval=True,
                    ),
                )
                tool_result = invoke_res.result
                ticket.execution_result = tool_result
                await session.commit()
            except Exception as e:
                logger.error("Tool execution following Telegram approval failed: %s", e)

            # Record result on Blackboard
            bb_entry = BlackboardEntryModel(
                workflow_id=ticket.workflow_id,
                task_id=ticket.task_id,
                agent_id=ticket.agent_id,
                entry_type="test_result",
                content=(
                    f"HITL Approved Tool `{ticket.tool_id}` executed.\n"
                    f"Reviewer: {reviewer_tag} (via Telegram)\n"
                    f"Result: {json.dumps(tool_result)}"
                ),
                metadata_={"hitl_ticket_id": str(ticket.id), "channel": "telegram"},
            )
            session.add(bb_entry)
            await session.commit()

            # If workflow_activator was approved, persist the new workflow into the database
            if ticket.tool_id == "workflow_activator" and isinstance(tool_result, dict):
                act_wf_id = tool_result.get("workflow_id")
                act_yaml = (ticket.tool_arguments or {}).get("yaml_content")
                if act_wf_id and act_yaml:
                    await workflow_engine.upsert_workflow_from_yaml(
                        session=session,
                        workflow_id=act_wf_id,
                        name=tool_result.get("workflow_name", act_wf_id),
                        description=tool_result.get("description", "Architect-generated workflow"),
                        yaml_content=act_yaml,
                        source="workflow_activator_telegram",
                    )

        # If policy graduation requested
        policy_note = ""
        if decision == "APPROVED" and policy_mode == "tool" and ticket.tool_id:
            policy = ApprovalPolicyModel(
                policy_type="tool",
                tool_id=ticket.tool_id,
                agent_id=ticket.agent_id,
                workflow_id=ticket.workflow_id,
                enabled=True,
                created_by=reviewer_tag,
            )
            session.add(policy)
            await session.commit()
            policy_note = f"\n• 🛡️ **Auto-Approval Policy Active:** Future `{ticket.tool_id}` calls for `@{ticket.agent_id}` in `{ticket.workflow_id}` will auto-approve."

        # If workflow user_task, advance or fail workflow
        if ticket.gate_type == "user_task":
            run_id_str = (ticket.tool_arguments or {}).get("run_id")
            wf = await session.get(WorkflowModel, ticket.workflow_id)
            if run_id_str and wf:
                try:
                    run = await session.get(WorkflowRunModel, uuid.UUID(str(run_id_str)))
                    if run:
                        if decision == "APPROVED":
                            await workflow_engine.advance_from_node(
                                session, wf, run, ticket.tool_id, branch_outcome="PASS"
                            )
                        else:
                            run.status = "FAILED"
                            await session.commit()
                except Exception as ex:
                    logger.warning("Failed to advance workflow from telegram callback: %s", ex)

        # Update Telegram message & replace interactive buttons with confirmed badge
        status_icon = "✅" if decision == "APPROVED" else "❌"
        result_preview = ""
        if isinstance(tool_result, dict):
            out = tool_result.get("stdout") or tool_result.get("output") or tool_result.get("message") or tool_result.get("status")
            if out:
                result_preview = f"\n• **Output:** `{str(out).strip()[:300]}`"
        updated_text = (
            f"{status_icon} *[Ticket {decision}]* Tool `{ticket.tool_id}`\n"
            f"• Decided by: `{reviewer_tag}` via Telegram\n"
            f"• Policy: `{policy_mode}`\n"
            f"• Resolved at: `{ticket.resolved_at.strftime('%Y-%m-%d %H:%M:%S UTC')}`"
            f"{policy_note}"
            f"{result_preview}"
        )
        resolved_keyboard = [
            [{"text": f"{status_icon} {decision} ({policy_mode})", "callback_data": "noop"}],
            [{"text": "🌐 Open Web Cockpit", "web_app": {"url": cockpit_url}} if is_https else {"text": "🌐 Open Web Cockpit", "url": cockpit_url}],
        ]
        await self._edit_message_text(chat_id, message_id, updated_text, reply_markup={"inline_keyboard": resolved_keyboard})

        if (ticket.tool_arguments or {}).get("_continuation"):
            try:
                from app.continuation import continuation_engine

                await continuation_engine.handle_ticket_resolved(session, ticket.id)
            except Exception:
                pass

        return {
            "status": "RESOLVED",
            "ticket_id": str(ticket.id),
            "decision": decision,
            "policy_mode": policy_mode,
        }

    async def _answer_callback(self, callback_query_id: str, text: str) -> None:
        creds = await self.get_credentials()
        if not creds["token"] or not callback_query_id:
            return
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                await client.post(
                    f"https://api.telegram.org/bot{creds['token']}/answerCallbackQuery",
                    json={"callback_query_id": callback_query_id, "text": text},
                )
        except Exception:
            pass

    async def _edit_message_text(
        self,
        chat_id: str,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> None:
        creds = await self.get_credentials()
        if not creds["token"] or not chat_id or not message_id:
            return
        payload: Dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "Markdown",
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=4.0) as client:
                res = await client.post(
                    f"https://api.telegram.org/bot{creds['token']}/editMessageText",
                    json=payload,
                )
                if res.status_code != 200:
                    payload.pop("parse_mode", None)
                    await client.post(
                        f"https://api.telegram.org/bot{creds['token']}/editMessageText",
                        json=payload,
                    )
        except Exception:
            pass


class DiscordChannel(BaseChannel):
    """Discord Webhook Channel Gateway for Rich Embed Alerts."""

    async def get_credentials(self) -> Dict[str, Any]:
        redis_client = await get_redis()
        webhook = await redis_client.get("channel:discord:webhook") or os.getenv("DISCORD_WEBHOOK_URL", "")
        en_raw = await redis_client.get("channel:discord:enabled")
        enabled = (str(en_raw).lower() in ("true", "1", "none")) if en_raw is not None else bool(webhook)
        return {"webhook": str(webhook).strip() if webhook else "", "enabled": enabled}

    async def send_text(self, text: str) -> Dict[str, Any]:
        creds = await self.get_credentials()
        if not creds["webhook"] or not creds["enabled"]:
            return {"status": "SKIPPED", "reason": "not configured or disabled"}

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.post(creds["webhook"], json={"content": text[:1900]})
                return {"status": "DELIVERED", "http_code": res.status_code}
        except Exception as exc:
            logger.warning("Discord send_text failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}

    async def send_hitl_notification(self, ticket: HITLTicketModel) -> Dict[str, Any]:
        creds = await self.get_credentials()
        if not creds["webhook"] or not creds["enabled"]:
            return {"status": "SKIPPED", "reason": "not configured or disabled"}

        embed = {
            "title": "🔒 Human-in-the-Loop Gate Required",
            "description": f"Agent `@{ticket.agent_id}` requested protected tool `{ticket.tool_id}`.",
            "color": 0xF59E0B,  # Amber
            "fields": [
                {"name": "Pipeline", "value": f"`{ticket.workflow_id}`", "inline": True},
                {"name": "Gate Type", "value": f"`{ticket.gate_type}`", "inline": True},
                {"name": "Ticket ID", "value": f"`{ticket.id}`", "inline": False},
            ],
            "footer": {"text": "Review and approve in Blackboard Web Cockpit"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        if ticket.tool_arguments and "command" in ticket.tool_arguments:
            embed["fields"].append(
                {"name": "Command", "value": f"```bash\n{ticket.tool_arguments['command']}\n```"}
            )

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.post(
                    creds["webhook"],
                    json={
                        "content": "⚠️ **[Blackboard Alert]** Operator approval required for agent execution.",
                        "embeds": [embed],
                    },
                )
                return {"status": "DELIVERED", "http_code": res.status_code}
        except Exception as exc:
            logger.warning("Discord send_hitl_notification failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}

    async def send_workflow_completed(
        self,
        workflow_id: str,
        run_id: str,
        summary: str,
        status: str = "COMPLETED",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        creds = await self.get_credentials()
        if not creds["webhook"] or not creds["enabled"]:
            return {"status": "SKIPPED", "reason": "not configured or disabled"}

        is_ok = status == "COMPLETED"
        embed = {
            "title": f"{'✅' if is_ok else '⚠️'} Workflow {status}: {workflow_id}",
            "description": summary[:3800],
            "color": 0x10B981 if is_ok else 0xEF4444,
            "fields": [
                {"name": "Workflow", "value": f"`{workflow_id}`", "inline": True},
                {"name": "Run ID", "value": f"`{run_id[:8]}`", "inline": True},
            ],
            "footer": {"text": "Blackboard Workflow Engine"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        try:
            async with httpx.AsyncClient(timeout=6.0) as client:
                res = await client.post(
                    creds["webhook"],
                    json={
                        "content": f"{'✅' if is_ok else '⚠️'} **[Blackboard]** Workflow `{workflow_id}` finished ({status}).",
                        "embeds": [embed],
                    },
                )
                return {"status": "DELIVERED", "http_code": res.status_code}
        except Exception as exc:
            logger.warning("Discord send_workflow_completed failed: %s", exc)
            return {"status": "ERROR", "error": str(exc)}


class ChannelGateway:
    """
    Unified Channel Gateway Service (SOLID: Dependency Inversion & Centralized Facade).
    Coordinates Telegram, Discord, and Custom Inbound Webhooks.
    """

    def __init__(self):
        self.telegram = TelegramChannel()
        self.discord = DiscordChannel()
        self._channels: Dict[str, BaseChannel] = {
            "telegram": self.telegram,
            "discord": self.discord,
        }
        self._polling_running = True
        self._polling_task: Optional[asyncio.Task] = None

    def register_channel(self, name: str, channel: BaseChannel) -> None:
        """Register an external BaseChannel implementation (Open/Closed Principle)."""
        self._channels[name] = channel

    def stop_telegram_polling(self) -> None:
        """Signal background polling loop to terminate immediately without waiting on long-poll."""
        self._polling_running = False
        if self._polling_task and not self._polling_task.done():
            self._polling_task.cancel()

    async def get_status(self) -> Dict[str, Any]:
        tg = await self.telegram.get_credentials()
        dc = await self.discord.get_credentials()
        return {
            "telegram": {
                "enabled": tg["enabled"],
                "configured": bool(tg["token"] and tg["chat_id"]),
                "bot_token_masked": f"{tg['token'][:5]}...{tg['token'][-4:]}" if len(tg["token"]) > 10 else None,
                "chat_id_masked": f"***{tg['chat_id'][-4:]}" if len(tg["chat_id"]) > 4 else tg["chat_id"] or None,
                "webhook_path": "/api/v1/channels/telegram/webhook",
                "cockpit_url": tg["cockpit_url"],
            },
            "discord": {
                "enabled": dc["enabled"],
                "configured": bool(dc["webhook"]),
                "webhook_url_masked": f"{dc['webhook'][:25]}...{dc['webhook'][-6:]}" if len(dc["webhook"]) > 35 else None,
                "inbound_path": "/api/v1/channels/message",
            },
            "easy_chat": {
                "endpoint": "/api/v1/channels/message",
                "supported_actions": [
                    "steer: <directive>",
                    "run workflow",
                    "inspect state",
                    "prune blackboard",
                ],
            },
        }

    async def update_config(self, payload: ChannelConfigRequest) -> Dict[str, Any]:
        redis_client = await get_redis()
        if payload.telegram_bot_token is not None:
            await redis_client.set("channel:telegram:token", payload.telegram_bot_token.strip())
        if payload.telegram_chat_id is not None:
            await redis_client.set("channel:telegram:chat_id", payload.telegram_chat_id.strip())
        if payload.telegram_enabled is not None:
            await redis_client.set("channel:telegram:enabled", "true" if payload.telegram_enabled else "false")

        if payload.discord_webhook_url is not None:
            await redis_client.set("channel:discord:webhook", payload.discord_webhook_url.strip())
        if payload.discord_enabled is not None:
            await redis_client.set("channel:discord:enabled", "true" if payload.discord_enabled else "false")
        if payload.cockpit_url is not None:
            await redis_client.set("channel:cockpit:url", payload.cockpit_url.strip())

        return await self.get_status()

    async def _broadcast(self, method_name: str, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        """Dispatch a BaseChannel method uniformly across all registered channels."""
        results: Dict[str, Any] = {}
        for name, channel in self._channels.items():
            try:
                results[name] = await getattr(channel, method_name)(*args, **kwargs)
            except Exception as exc:
                logger.warning("Channel %s %s error: %s", name, method_name, exc)
                results[name] = {"status": "ERROR", "error": str(exc)}
        return results

    async def notify_text(self, text: str) -> Dict[str, Any]:
        """Broadcast text to all configured external channels."""
        return await self._broadcast("send_text", text)

    async def notify_hitl_ticket(self, ticket: HITLTicketModel) -> Dict[str, Any]:
        """Send rich interactive HITL ticket notification to all registered channels."""
        return await self._broadcast("send_hitl_notification", ticket)

    async def notify_workflow_completed(
        self,
        workflow_id: str,
        run_id: str,
        summary: str,
        status: str = "COMPLETED",
        origin_channel: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Channel-agnostic workflow completion dispatch across all registered channels."""
        meta = dict(metadata or {})
        if origin_channel:
            meta["origin_channel"] = origin_channel
        return await self._broadcast(
            "send_workflow_completed",
            workflow_id=workflow_id,
            run_id=run_id,
            summary=summary,
            status=status,
            metadata=meta,
        )

    async def process_telegram_webhook(
        self, request_data: Dict[str, Any], session: AsyncSession
    ) -> Dict[str, Any]:
        """
        Handle inbound updates from Telegram:
        1. callback_query: User tapped an inline button ([Approve Once], [Always Allow], [Reject]).
        2. message: User sent a command (/status, /cockpit, /approvals, /steer) or chat message.
        """
        from app.concierge import concierge_agent

        # 1. Inline Button Callback Query
        if "callback_query" in request_data:
            return await self.telegram.handle_callback_query(
                request_data["callback_query"], session
            )

        # 2. Inbound Message
        message = request_data.get("message", {})
        text = str(message.get("text", "")).strip()
        chat_id = str(message.get("chat", {}).get("id", ""))
        from_user = message.get("from", {}).get("username") or str(
            message.get("from", {}).get("id", "operator")
        )
        reply_obj = message.get("reply_to_message") or {}
        reply_quote = str(reply_obj.get("text") or reply_obj.get("caption") or "").strip()

        if not text or not chat_id:
            return {"status": "ok", "reason": "empty_message"}

        creds = await self.telegram.get_credentials()
        token = creds["token"]

        # Send immediate typing action to indicate message receipt
        if token and chat_id:
            await self.telegram.send_chat_action("typing", chat_id=chat_id)

        # Command: /start -> Auto-register chat_id and send welcome guide
        if text.startswith("/start"):
            redis_client = await get_redis()
            await redis_client.set("channel:telegram:chat_id", chat_id)
            await redis_client.set("channel:telegram:enabled", "true")

            cockpit_url = creds["cockpit_url"]
            is_https = cockpit_url.startswith("https://")
            keyboard = [
                [
                    {
                        "text": "🌐 Launch Blackboard Web Cockpit",
                        "web_app": {"url": cockpit_url} if is_https else {"url": cockpit_url},
                    }
                ]
            ]
            welcome_text = (
                f"👋 *Welcome to Multi-Agent Blackboard Cockpit!*\n\n"
                f"✅ Your Telegram Chat ID (`{chat_id}`) has been **automatically registered**!\n\n"
                f"• Real-time HITL gate alerts will appear here with 1-tap `[Approve]` / `[Reject]` buttons.\n"
                f"• Type `/status` to see running agents and pending gates.\n"
                f"• Type `/approvals` to review pending Human-in-the-Loop tickets.\n"
                f"• Type `/cockpit` to launch the mobile Web Cockpit.\n"
                f"• Or simply reply with any instruction to steer agents and query platform state!"
            )
            if token:
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": welcome_text,
                                "parse_mode": "Markdown",
                                "reply_markup": {"inline_keyboard": keyboard},
                            },
                        )
                except Exception as e:
                    logger.warning("Telegram /start reply failed: %s", e)
            return {"status": "ok", "command": "/start", "chat_id": chat_id}

        # Command: /approvals -> List pending HITL tickets with inline buttons
        if text.startswith("/approvals"):
            hitl_stmt = (
                select(HITLTicketModel)
                .where(HITLTicketModel.status == "PENDING")
                .order_by(HITLTicketModel.created_at.desc())
            )
            res_hitl = await session.execute(hitl_stmt)
            tickets = res_hitl.scalars().all()
            if not tickets:
                reply_text = "🎉 *No Pending Approvals*\nAll Human-in-the-Loop gates are currently clear!"
                if token:
                    try:
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            await client.post(
                                f"https://api.telegram.org/bot{token}/sendMessage",
                                json={"chat_id": chat_id, "text": reply_text, "parse_mode": "Markdown"},
                            )
                    except Exception as e:
                        logger.warning("Telegram /approvals reply failed: %s", e)
                return {"status": "ok", "command": "/approvals", "pending": 0}

            for t in tickets[:5]:
                await self.telegram.send_hitl_notification(t)
            return {"status": "ok", "command": "/approvals", "pending": len(tickets)}

        # Command: /cockpit -> Send WebApp inline button (or dynamically update URL)
        if text.startswith("/cockpit"):
            parts = text.split()
            if len(parts) > 1 and (parts[1].startswith("http://") or parts[1].startswith("https://")):
                new_url = parts[1].strip()
                redis_client = await get_redis()
                await redis_client.set("channel:cockpit:url", new_url)
                cockpit_url = new_url
                reply_text = f"🚀 *Cockpit URL Updated:*\n`{cockpit_url}`\n\nTap below to open:"
            else:
                cockpit_url = creds["cockpit_url"]
                reply_text = f"🚀 *Multi-Agent Blackboard Cockpit*\nURL: `{cockpit_url}`\n\nTap below to open the mobile cockpit interface:"

            is_https = cockpit_url.startswith("https://")
            keyboard = [
                [
                    {
                        "text": "🌐 Launch Blackboard Web Cockpit",
                        "web_app": {"url": cockpit_url} if is_https else {"url": cockpit_url},
                    }
                ]
            ]
            if token:
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": reply_text,
                                "parse_mode": "Markdown",
                                "reply_markup": {"inline_keyboard": keyboard},
                            },
                        )
                except Exception as e:
                    logger.warning("Telegram /cockpit reply failed: %s", e)
            return {"status": "ok", "command": "/cockpit", "cockpit_url": cockpit_url}

        # Command: /status -> Overview of agents, tools, workflows, HITL
        if text.startswith("/status"):
            # Query counts
            agents_stmt = select(AgentModel)
            res_ag = await session.execute(agents_stmt)
            agent_names = [a.id for a in res_ag.scalars().all()]

            hitl_stmt = select(HITLTicketModel).where(HITLTicketModel.status == "PENDING")
            res_hitl = await session.execute(hitl_stmt)
            pending_count = len(res_hitl.scalars().all())

            status_text = (
                f"📊 *Multi-Agent Blackboard Status*\n\n"
                f"• *Active Agents ({len(agent_names)}):* {', '.join(agent_names)}\n"
                f"• *Pending HITL Approvals:* `{pending_count}`\n"
                f"• *UTC Time:* `{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}`\n\n"
                f"Use `/approvals` to review gates or send any instruction to steer."
            )
            if token:
                try:
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": status_text,
                                "parse_mode": "Markdown",
                            },
                        )
                except Exception as e:
                    logger.warning("Telegram /status reply failed: %s", e)
            return {"status": "ok", "command": "/status"}

        # Retrieve recent conversation history for this chat
        history = []
        try:
            redis_client = await get_redis()
            hist_raw = await redis_client.get(f"channel:telegram:history:{chat_id}")
            if hist_raw:
                history = json.loads(hist_raw)
        except Exception as e:
            logger.debug("Could not load Telegram chat history: %s", e)

        concierge_input = (
            f"[Replying to previous message: \"{reply_quote[:400]}\"]\n{text}"
            if reply_quote
            else text
        )

        # Default: Route to Concierge Admin Agent
        async with self.telegram.typing_indicator(token=token, chat_id=chat_id):
            concierge_res = await concierge_agent.handle_chat(
                session,
                ConciergeChatRequest(
                    message=concierge_input,
                    workflow_id="code_review_pipeline",
                    history=history,
                    origin_channel="telegram",
                    origin_chat_id=str(chat_id),
                ),
            )

        full_text = concierge_res.reply or ""

        # Update conversation history in Redis
        try:
            history.append({"role": "user", "content": concierge_input})
            history.append({"role": "assistant", "content": full_text})
            history = history[-10:]
            redis_client = await get_redis()
            await redis_client.set(
                f"channel:telegram:history:{chat_id}",
                json.dumps(history),
                ex=86400,
            )
        except Exception as e:
            logger.debug("Could not save Telegram chat history: %s", e)

        if token:
            try:
                # Chunk messages up to 3800 chars to avoid Telegram's 4096 cutoff
                chunks = [full_text[i:i + 3800] for i in range(0, max(1, len(full_text)), 3800)]
                async with httpx.AsyncClient(timeout=10.0) as client:
                    for chunk in chunks:
                        formatted_html = self._markdown_to_telegram_html(chunk)
                        resp = await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": chat_id,
                                "text": formatted_html,
                                "parse_mode": "HTML",
                            },
                        )
                        if resp.status_code != 200:
                            await client.post(
                                f"https://api.telegram.org/bot{token}/sendMessage",
                                json={
                                    "chat_id": chat_id,
                                    "text": chunk,
                                },
                            )
            except Exception as e:
                logger.warning("Telegram chat reply failed: %s", e)

        return {"status": "ok", "reply": concierge_res.reply}

    @staticmethod
    def _markdown_to_telegram_html(text: str) -> str:
        """Convert Markdown (**bold**, `code`, ```blocks```, ### headings) to safe Telegram HTML."""
        if not text:
            return ""
        # Strip leaked <tool_call>/<tool_name>/<arg_key>/<arg_value> XML fragments first
        clean = re.sub(r"<tool_call>.*?</tool_call>", "", text, flags=re.DOTALL)
        clean = re.sub(r"<tool_name>.*?</tool_name>", "", clean, flags=re.DOTALL)
        clean = re.sub(r"<arg_key>.*?</arg_key>", "", clean, flags=re.DOTALL)
        clean = re.sub(r"<arg_value>.*?</arg_value>", "", clean, flags=re.DOTALL)
        clean = re.sub(r"corund[a-zA-Z]*>", "", clean)
        clean = re.sub(r"<[^>]+>", "", clean)
        # Escape HTML-special characters (&, <, >, ") first
        escaped = html.escape(clean, quote=False)
        # Convert Markdown links [label](https://...) to Telegram HTML <a href="https://...">label</a>
        # html.escape does not escape [, ], (, ), so the regex still matches
        escaped = re.sub(r"\[([^\]]+)\]\((https?://[^ )]+)\)", r'<a href="\2">\1</a>', escaped)

        # Fenced code blocks ```lang\n...\n```
        escaped = re.sub(
            r"```(?:[a-zA-Z0-9_+-]*)\n([\s\S]*?)```",
            lambda m: f"<pre><code>{m.group(1).strip()}</code></pre>",
            escaped,
        )
        # Inline code `...`
        escaped = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", escaped)
        # Markdown headings ### Title -> <b>Title</b>
        escaped = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", escaped)
        # Bold **text**
        escaped = re.sub(r"\*\*([^\n*]+?)\*\*", r"<b>\1</b>", escaped)
        return escaped

    async def start_telegram_polling(self) -> None:
        """
        Background long-polling loop for Telegram updates.
        Allows local/homelab nodes to receive commands and inline button callbacks
        without needing public HTTPS webhook domains or port forwarding.
        """
        last_offset = 0
        logger.info("Starting Telegram background long-polling service...")

        # Sync credentials from environment variables to Redis on boot
        env_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        env_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        env_enabled = os.getenv("TELEGRAM_ENABLED", "true").lower() in ("true", "1", "yes")
        if env_token:
            try:
                redis_client = await get_redis()
                if not await redis_client.get("channel:telegram:token"):
                    await redis_client.set("channel:telegram:token", env_token)
                if env_chat_id and not await redis_client.get("channel:telegram:chat_id"):
                    await redis_client.set("channel:telegram:chat_id", env_chat_id)
                if await redis_client.get("channel:telegram:enabled") is None:
                    await redis_client.set("channel:telegram:enabled", "true" if env_enabled else "false")
                logger.info("Synchronized Telegram credentials from environment to Redis.")
            except Exception as e:
                logger.warning("Could not sync Telegram credentials from environment: %s", e)

        self._polling_running = True
        self._polling_task = asyncio.current_task()
        try:
            async with httpx.AsyncClient(timeout=35.0) as client:
                while self._polling_running:
                    try:
                        creds = await self.telegram.get_credentials()
                        token = creds["token"]
                        enabled = creds["enabled"]

                        # Skip polling if not configured, disabled, or using a test mock token
                        if not token or not enabled or token.startswith("mock-"):
                            # Responsive sleep check so stop_telegram_polling exits immediately
                            for _ in range(10):
                                if not self._polling_running:
                                    break
                                await asyncio.sleep(0.1)
                            continue

                        resp = await client.get(
                            f"https://api.telegram.org/bot{token}/getUpdates",
                            params={"offset": last_offset, "timeout": 20},
                        )
                        if resp.status_code == 200:
                            data = resp.json()
                            updates = data.get("result", [])
                            for update in updates:
                                update_id = update.get("update_id", 0)
                                last_offset = max(last_offset, update_id + 1)
                                logger.info("Processing inbound Telegram update: update_id=%s", update_id)
                                asyncio.create_task(self._process_single_telegram_update(update))
                        else:
                            logger.warning(
                                "Telegram getUpdates returned HTTP %s: %s",
                                resp.status_code,
                                (resp.text or "")[:300],
                            )
                            await asyncio.sleep(2)
                    except asyncio.CancelledError:
                        logger.info("Telegram background polling cancelled.")
                        break
                    except Exception as exc:
                        logger.warning("Telegram polling transient exception: %s", exc)
                        await asyncio.sleep(2)
        except asyncio.CancelledError:
            pass
        finally:
            logger.info("Telegram background polling stopped cleanly.")

    async def _process_single_telegram_update(self, update: Dict[str, Any]) -> None:
        async with AsyncSessionLocal() as session:
            try:
                await self.process_telegram_webhook(update, session)
            except Exception as e:
                logger.warning("Error processing telegram update %s: %s", update.get("update_id"), e)
                chat_id = (
                    (update.get("message") or {}).get("chat", {}).get("id")
                    or (update.get("callback_query") or {}).get("message", {}).get("chat", {}).get("id")
                )
                if chat_id:
                    try:
                        creds = await self.telegram.get_credentials()
                        token = creds.get("token")
                        if token:
                            err_summary = str(e).strip()[:200] or type(e).__name__
                            async with httpx.AsyncClient(timeout=5.0) as client:
                                await client.post(
                                    f"https://api.telegram.org/bot{token}/sendMessage",
                                    json={
                                        "chat_id": chat_id,
                                        "text": f"⚠️ Request failed ({err_summary}). Please try again or check control-plane logs.",
                                    },
                                )
                    except Exception as send_exc:
                        logger.warning("Failed to send Telegram fallback error reply: %s", send_exc)


# Singleton Instance
channel_gateway = ChannelGateway()
