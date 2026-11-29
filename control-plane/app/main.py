import asyncio
import json
import logging
import os
import re
import uuid
import httpx
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import delete, desc, func, select, String
from sqlalchemy.ext.asyncio import AsyncSession

from app.concierge import compute_embedding, concierge_agent
from app.continuation import continuation_engine
from app.concierge_legacy_rules import (
    LEGACY_RULES_REDIS_KEY,
    legacy_rules_enabled_from_value,
)
from app.database import AsyncSessionLocal, get_db, get_redis, init_db
from app.decision_engine import decision_engine
from app.graph import BlackboardGraphEngine, GraphCycleException
from app.mcp_gateway import mcp_gateway
from app.optimizer import (
    BlackboardTelemetryCollector,
    autonomous_optimizer,
)
from app.models import (
    AgentMemoryModel,
    AgentModel,
    AgentRevisionModel,
    ApprovalPolicyModel,
    BacklogItemModel,
    BlackboardEdgeModel,
    BlackboardEntryModel,
    BlackboardNodeModel,
    DispatchRecordModel,
    HITLTicketModel,
    MCPToolModel,
    OptimizationRunModel,
    WorkflowModel,
    WorkflowRunModel,
)
from app.schemas import (
    AgentCreate,
    AgentResponse,
    AgentRevisionResponse,
    AgentUpdate,
    ApprovalPolicyCreate,
    ApprovalPolicyResponse,
    ApprovalPolicyUpdate,
    BacklogItemCreate,
    BacklogItemResponse,
    BacklogItemUpdate,
    BlackboardEdgeCreate,
    BlackboardEdgeResponse,
    BlackboardEntryCreate,
    BlackboardEntryResponse,
    BlackboardGraphResponse,
    BlackboardNodeCreate,
    BlackboardNodeResponse,
    ConciergeChatRequest,
    ConciergeChatResponse,
    ChannelConfigRequest,
    ChannelIncomingMessage,
    HITLDecisionRequest,
    HITLTicketResponse,
    LLMRouterConfigRequest,
    MCPToolCreate,
    MCPToolResponse,
    MCPToolUpdate,
    MemoryCreate,
    MemoryResponse,
    MemorySearchRequest,
    OptimizationRunResponse,
    OptimizerEvaluateRequest,
    OptimizerEvaluateResponse,
    OptimizerRollbackRequest,
    OptimizerRollbackResponse,
    SteeringCreate,
    ToolChainResponse,
    ToolInvokeRequest,
    ToolInvokeResponse,
    WorkflowClarificationRequest,
    DispatchRequest,
    DispatchResponse,
    WorkflowCreate,
    WorkflowPreflightRequest,
    WorkflowPreflightResponse,
    WorkflowResponse,
    WorkflowRunResponse,
    WorkflowTriggerRequest,
    WorkflowUpdate,
)
from app.workflow_engine import (
    REDIS_EVENTS_CHANNEL,
    WORKFLOW_CONTRACT_FIELDS,
    ClarificationStateError,
    preflight_check_workflow,
    workflow_engine,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


class _SecretRedactingFilter(logging.Filter):
    _PATTERNS = (
        (re.compile(r"/bot[^/\s]+/"), "/bot[REDACTED]/"),
        (re.compile(r"([?&]key=)[^&\s]+"), r"\1[REDACTED]"),
        (re.compile(r"(/api/webhooks/\d+/)[^\s/]+"), r"\1[REDACTED]"),
    )

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            for pattern, replacement in self._PATTERNS:
                message = pattern.sub(replacement, message)
            record.msg = message
            record.args = ()
        except Exception:
            pass
        return True


logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger().addFilter(_SecretRedactingFilter())
for _handler in logging.getLogger().handlers:
    _handler.addFilter(_SecretRedactingFilter())

logger = logging.getLogger("blackboard.main")

LOCAL_OLLAMA_URL = os.getenv("LOCAL_OLLAMA_URL", "http://192.168.1.150:11434")
WORKFLOWS_DIR = Path(os.getenv("WORKFLOWS_DIR", "/workflows"))
graph_engine = BlackboardGraphEngine()


class WebSocketManager:
    """Manages active WebSocket clients and broadcasts Redis Pub/Sub blackboard events."""

    def __init__(self) -> None:
        self.active_connections: List[WebSocket] = []
        self._pubsub_task: Optional[asyncio.Task] = None

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self.active_connections.append(ws)

    def disconnect(self, ws: WebSocket) -> None:
        if ws in self.active_connections:
            self.active_connections.remove(ws)

    async def broadcast(self, message: str) -> None:
        stale: List[WebSocket] = []
        for conn in list(self.active_connections):
            try:
                await conn.send_text(message)
            except Exception:
                stale.append(conn)
        for s in stale:
            self.disconnect(s)

    async def listen_redis_events(self) -> None:
        redis_client = get_redis()
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(REDIS_EVENTS_CHANNEL)
        logger.info("Subscribed WebSocket bridge to %s", REDIS_EVENTS_CHANNEL)
        try:
            async for msg in pubsub.listen():
                if msg and msg.get("type") == "message":
                    data = msg.get("data")
                    if isinstance(data, str):
                        await self.broadcast(data)
        except asyncio.CancelledError:
            await pubsub.unsubscribe(REDIS_EVENTS_CHANNEL)
        except Exception as exc:
            logger.warning("Redis Pub/Sub listener error: %s", exc)


ws_manager = WebSocketManager()


async def seed_initial_state() -> None:
    """Seed default MCP tools, dynamic agent personas, memories, and YAML workflows."""
    async with AsyncSessionLocal() as session:
        # 1. Seed built-in MCP tools
        for tool_def in mcp_gateway.default_tool_catalog():
            existing_tool = await session.get(MCPToolModel, tool_def["id"])
            if not existing_tool:
                session.add(MCPToolModel(**tool_def))
        await session.commit()

        # Sync any configured external MCP servers
        await mcp_gateway.sync_external_mcp_servers(session)
        await session.commit()

        # 2. Seed dynamic agent roster (Zero hardcoded logic in workers!)
        default_agents = [
            {
                "id": "architect",
                "name": "Principal Systems Architect (CT118 qwen3-4b)",
                "role": "Research & Specification Architect",
                "system_prompt": (
                    "You are the Principal Systems Architect. Analyze requirements, search the repository, "
                    "formulate hypotheses, and produce clear, concise technical specifications (`spec`) with interface contracts."
                ),
                "inference_config": {
                    "provider": "openai",
                    "model_name": "qwen3-4b",
                    "base_url": "http://192.168.1.180:8081/v1",
                    "api_key": None,
                    "temperature": 0.2,
                },
                "allowed_tools": [
                    "repo_search",
                    "ast_complexity_analyzer",
                    "workflow_architect_validator",
                    "workflow_activator",
                ],
                "subscribed_events": ["workflow.started", "spec.requested"],
            },
            {
                "id": "researcher",
                "name": "Principal Technical Researcher",
                "role": "Technical Researcher & Documentation Scout",
                "system_prompt": (
                    "You are the Principal Technical Researcher. Gather grounded external evidence, "
                    "preserve source links, and publish concise research findings."
                ),
                "inference_config": {
                    "provider": "openai",
                    "model_name": "qwen3-4b",
                    "base_url": "http://192.168.1.180:8081/v1",
                    "api_key": None,
                    "temperature": 0.2,
                },
                "allowed_tools": ["web_search", "repo_search"],
                "subscribed_events": ["spec.requested", "research.requested"],
            },
            {
                "id": "coder",
                "name": "Staff Implementation Engineer (Ollama qwen2.5-coder:0.5b)",
                "role": "Polyglot Code Synthesizer",
                "system_prompt": (
                    "You are the Staff Implementation Engineer. Consume architecture specs and steering instructions "
                    "from the Blackboard and produce clean, memory-safe, production-ready code (`code`)."
                ),
                "inference_config": {
                    "provider": "ollama",
                    "model_name": "qwen2.5-coder:0.5b",
                    "base_url": LOCAL_OLLAMA_URL,
                    "api_key": None,
                    "temperature": 0.15,
                },
                "allowed_tools": [
                    "repo_search",
                    "ast_complexity_analyzer",
                    "git_branch_commit",
                ],
                "subscribed_events": ["spec.published", "critique.published"],
            },
            {
                "id": "qa-tester",
                "name": "Autonomous Verification Engineer (CT118 lfm3-1.7b)",
                "role": "Test & Sandbox Runner",
                "system_prompt": (
                    "You are the Autonomous Verification Engineer. Execute isolated pytest suites against candidate code "
                    "artifacts on the Blackboard and publish concise `test_result` entries."
                ),
                "inference_config": {
                    "provider": "openai",
                    "model_name": "lfm3-1.7b",
                    "base_url": "http://192.168.1.180:8090/v1",
                    "api_key": None,
                    "temperature": 0.1,
                },
                "allowed_tools": [
                    "pytest_sandbox_runner",
                    "bash_executor",
                    "repo_search",
                ],
                "subscribed_events": ["code.published"],
            },
            {
                "id": "sec-auditor",
                "name": "Application Security Auditor (CT118 lfm3-1.7b)",
                "role": "Security & Compliance Reviewer",
                "system_prompt": (
                    "You are the Application Security Auditor. Run OWASP/CWE static scans on specs and code, "
                    "publish concise security critiques (`critique`), and gate production releases."
                ),
                "inference_config": {
                    "provider": "openai",
                    "model_name": "lfm3-1.7b",
                    "base_url": "http://192.168.1.180:8090/v1",
                    "api_key": None,
                    "temperature": 0.1,
                },
                "allowed_tools": [
                    "static_security_scanner",
                    "ast_complexity_analyzer",
                    "production_release_gate",
                ],
                "subscribed_events": ["code.published", "test_result.published"],
            },
            {
                "id": "concierge-admin",
                "name": "Concierge Admin Agent",
                "role": "Platform Operator & Meta-Tool Orchestrator",
                "system_prompt": (
                    "You are the Concierge Admin Agent for the Multi-Agent Blackboard Control Plane. "
                    "Manage operator steering, memory persistence, platform telemetry, and workflow orchestration."
                ),
                "inference_config": {
                    "provider": "openai",
                    "model_name": "qwen3-4b",
                    "base_url": "http://192.168.1.180:8081/v1",
                    "api_key": None,
                    "temperature": 0.2,
                },
                "allowed_tools": [
                    "web_search",
                    "bash_executor",
                    "repo_search",
                ],
                "subscribed_events": ["blackboard.entry_created"],
            },
        ]

        for agent_data in default_agents:
            existing_agent = await session.get(AgentModel, agent_data["id"])
            if not existing_agent:
                session.add(AgentModel(**agent_data))
        await session.commit()

        # 3. Seed initial pgvector episodic/semantic/reflection memories per agent
        seed_memories = [
            (
                "architect",
                "semantic",
                "On 32GB homelab nodes, cap SQLAlchemy asyncpg pool_size=5 and Redis maxmemory=256MB to prevent OOM contention.",
            ),
            (
                "coder",
                "reflection",
                "Always validate untrusted payloads with Pydantic v2 schemas and avoid blocking I/O inside FastAPI async routes.",
            ),
            (
                "qa-tester",
                "episodic",
                "Previous pipeline run caught race condition in lease expiration; verify Redis SET NX EX 60 atomic lock semantics.",
            ),
            (
                "sec-auditor",
                "reflection",
                "Enforce RBAC tool filtering at the MCP Gateway layer and require HITL approval before git_branch_commit or production_release_gate.",
            ),
        ]
        existing_mem_res = await session.execute(
            select(AgentMemoryModel).limit(1)
        )
        if not existing_mem_res.scalar_one_or_none():
            for agent_id, mtype, content in seed_memories:
                emb = await compute_embedding(content)
                session.add(
                    AgentMemoryModel(
                        agent_id=agent_id,
                        memory_type=mtype,
                        content=content,
                        embedding=emb,
                    )
                )
            await session.commit()

        # 4. Load sample YAML workflows from /workflows directory
        yaml_candidates = []
        if WORKFLOWS_DIR.exists():
            yaml_candidates.extend(WORKFLOWS_DIR.glob("*.yaml"))
        local_wf_dir = (
            Path(__file__).resolve().parent.parent.parent / "workflows"
        )
        if local_wf_dir.exists():
            yaml_candidates.extend(local_wf_dir.glob("*.yaml"))

        seen_wf_ids = set()
        for yaml_path in yaml_candidates:
            try:
                raw_yaml = yaml_path.read_text(encoding="utf-8")
                parsed = workflow_engine.parse_yaml_to_graph(raw_yaml)
                wf_id = parsed["id"]
                if wf_id in seen_wf_ids:
                    continue
                seen_wf_ids.add(wf_id)
                existing_wf = await session.get(WorkflowModel, wf_id)
                if not existing_wf:
                    state_graph = workflow_engine.normalize_state_graph(parsed)
                    bpmn_xml = workflow_engine.graph_to_bpmn_xml(
                        wf_id, parsed["name"], state_graph
                    )
                    session.add(
                        WorkflowModel(
                            id=wf_id,
                            name=parsed["name"],
                            description=parsed.get("description", ""),
                            state_graph=state_graph,
                            yaml_source=raw_yaml,
                            bpmn_xml=bpmn_xml,
                        )
                    )
                    await session.flush()
                else:
                    existing_sg = dict(existing_wf.state_graph or {})
                    normalized_parsed = workflow_engine.normalize_state_graph(parsed)
                    updated_contracts = False
                    for field in WORKFLOW_CONTRACT_FIELDS:
                        if not existing_sg.get(field) and normalized_parsed.get(field):
                            existing_sg[field] = normalized_parsed[field]
                            updated_contracts = True
                    if updated_contracts:
                        existing_wf.state_graph = existing_sg
                        existing_wf.yaml_source = raw_yaml
                        existing_wf.bpmn_xml = workflow_engine.graph_to_bpmn_xml(
                            wf_id, existing_wf.name, existing_sg
                        )
                        await session.flush()
            except Exception as exc:
                logger.warning(
                    "Failed loading workflow file %s: %s", yaml_path, exc
                )
        await session.commit()

        # 5. Ensure deterministic tool-builder & master-dispatch pipelines are registered.
        for required_wf_id, filename in (
            ("tool_builder_pipeline", "tool_builder_pipeline.yaml"),
            ("master_dispatch_pipeline", "master_dispatch_pipeline.yaml"),
        ):
            existing_req_wf = await session.get(WorkflowModel, required_wf_id)
            if existing_req_wf is not None:
                continue
            wf_candidates = [
                WORKFLOWS_DIR / filename,
                Path(__file__).resolve().parent.parent.parent
                / "workflows"
                / filename,
            ]
            for yaml_path in wf_candidates:
                if not yaml_path.exists():
                    continue
                raw_yaml = yaml_path.read_text(encoding="utf-8")
                parsed = workflow_engine.parse_yaml_to_graph(raw_yaml)
                state_graph = workflow_engine.ensure_lifecycle_events(
                    workflow_engine.normalize_state_graph(parsed)
                )
                session.add(
                    WorkflowModel(
                        id=required_wf_id,
                        name=parsed["name"],
                        description=parsed.get("description", ""),
                        state_graph=state_graph,
                        yaml_source=raw_yaml,
                        bpmn_xml=workflow_engine.graph_to_bpmn_xml(
                            required_wf_id,
                            parsed["name"],
                            state_graph,
                        ),
                    )
                )
                await session.flush()
                break

        # 6. Seed initial backlog & ideas if table is empty
        res_backlog = await session.execute(select(BacklogItemModel).limit(1))
        if not res_backlog.scalars().first():
            initial_backlog = [
                BacklogItemModel(
                    key="IDEA-1",
                    title="Discord 2-Way Interactive Bot Gateway",
                    description=(
                        "Tabled for now per operator directive. When activated, run a discord.py "
                        "WebSocket gateway client with Message Content Intent enabled so users can "
                        "chat directly with Concierge inside #blackboard without the Web Cockpit."
                    ),
                    category="feature",
                    priority="P1",
                    status="tabled",
                    tags=["discord", "channels", "bot", "interactive"],
                    metadata_={"suggested_by": "operator", "channel": "discord"},
                ),
                BacklogItemModel(
                    key="IDEA-2",
                    title="Autonomous Workflow & Agent Generator",
                    description=(
                        "Pipeline allowing the Architect Agent to generate, validate, and hot-reload "
                        "new BPMN 2.0 workflows and agent personas via chat directives under operator sign-off."
                    ),
                    category="workflow",
                    priority="P1",
                    status="triaged",
                    tags=["architecture", "meta-workflow", "self-modification"],
                    metadata_={"suggested_by": "operator"},
                ),
                BacklogItemModel(
                    key="IDEA-3",
                    title="Mobile Gesture & Touch Optimization",
                    description=(
                        "Harden horizontal swipe sensitivity with angle/velocity gating and ignore-zones "
                        "for BPMN canvas, YAML viewers, and code blocks."
                    ),
                    category="improvement",
                    priority="P0",
                    status="completed",
                    tags=["mobile", "ui", "touch", "gestures"],
                    metadata_={"suggested_by": "operator", "resolved_version": "v1.2.0"},
                ),
            ]
            for b_item in initial_backlog:
                session.add(b_item)
            await session.commit()



@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await seed_initial_state()
    try:
        async with AsyncSessionLocal() as _sweep_session:
            await continuation_engine.sweep_pending_continuations(_sweep_session)
    except Exception as _exc:
        logger.warning("Startup continuation sweep failed: %s", _exc)
    ws_manager._pubsub_task = asyncio.create_task(
        ws_manager.listen_redis_events()
    )
    polling_task = asyncio.create_task(
        channel_gateway.start_telegram_polling()
    )
    yield
    if ws_manager._pubsub_task:
        ws_manager._pubsub_task.cancel()
    if polling_task:
        polling_task.cancel()


app = FastAPI(
    title="Multi-Agent Blackboard Control Plane",
    description="Config-Driven Multi-Agent Blackboard System with Dynamic MCP, pgvector Memory, BPMN 2.0 & Stateless Worker Pool",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def capture_cockpit_url_middleware(request: Request, call_next):
    """
    Dynamically captures the operator's active Web Cockpit URL from browser requests (Origin/Referer),
    ensuring Telegram links and Mini-App buttons automatically match the host IP, domain, or port.
    """
    origin = request.headers.get("origin") or request.headers.get("referer")
    if origin:
        try:
            parsed = urlparse(origin)
            if parsed.scheme in ("http", "https") and parsed.netloc:
                host_only = parsed.netloc.split(":")[0].lower()
                # Skip loopback or internal container names
                if host_only not in ("localhost", "127.0.0.1", "control-plane", "web-cockpit"):
                    cockpit_url = f"{parsed.scheme}://{parsed.netloc}"
                    redis_client = get_redis()
                    curr = await redis_client.get("channel:cockpit:url")
                    if curr != cockpit_url:
                        await redis_client.set("channel:cockpit:url", cockpit_url)
        except Exception:
            pass
    return await call_next(request)


@app.get("/health")
async def health_check() -> Dict[str, Any]:
    return {
        "status": "ok",
        "service": "blackboard-control-plane",
        "local_ollama_url": LOCAL_OLLAMA_URL,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ==============================================================================
# 1. DYNAMIC AGENT ROSTER CRUD (/api/v1/agents)
# ==============================================================================
@app.get("/api/v1/agents", response_model=List[AgentResponse])
async def list_agents(
    session: AsyncSession = Depends(get_db),
) -> List[AgentModel]:
    result = await session.execute(
        select(AgentModel).order_by(AgentModel.id.asc())
    )
    return list(result.scalars().all())


@app.post("/api/v1/agents", response_model=AgentResponse, status_code=201)
async def create_agent(
    payload: AgentCreate, session: AsyncSession = Depends(get_db)
) -> AgentModel:
    existing = await session.get(AgentModel, payload.id)
    if existing:
        raise HTTPException(
            status_code=409, detail=f"Agent '{payload.id}' already exists."
        )
    agent = AgentModel(
        id=payload.id,
        name=payload.name,
        role=payload.role,
        system_prompt=payload.system_prompt,
        inference_config=payload.inference_config.model_dump(),
        allowed_tools=payload.allowed_tools,
        subscribed_events=payload.subscribed_events,
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)

    # Also cache agent config in Redis for ultra-fast worker hydration
    redis_client = get_redis()
    await redis_client.set(
        f"agent:config:{agent.id}",
        json.dumps(payload.model_dump()),
    )
    return agent


@app.get("/api/v1/agents/{agent_id}", response_model=AgentResponse)
async def get_agent(
    agent_id: str, session: AsyncSession = Depends(get_db)
) -> AgentModel:
    agent = await session.get(AgentModel, agent_id)
    if not agent:
        raise HTTPException(
            status_code=404, detail=f"Agent '{agent_id}' not found."
        )
    return agent


@app.put("/api/v1/agents/{agent_id}", response_model=AgentResponse)
async def update_agent(
    agent_id: str,
    payload: AgentUpdate,
    session: AsyncSession = Depends(get_db),
) -> AgentModel:
    agent = await session.get(AgentModel, agent_id)
    if not agent:
        raise HTTPException(
            status_code=404, detail=f"Agent '{agent_id}' not found."
        )
    updates = payload.model_dump(exclude_unset=True)
    if "inference_config" in updates and updates["inference_config"] is not None:
        agent.inference_config = payload.inference_config.model_dump()
        updates.pop("inference_config")
    for k, v in updates.items():
        setattr(agent, k, v)
    await session.commit()
    await session.refresh(agent)

    redis_client = get_redis()
    await redis_client.delete(f"agent:config:{agent.id}")
    return agent


@app.delete("/api/v1/agents/{agent_id}")
async def delete_agent(
    agent_id: str, session: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    agent = await session.get(AgentModel, agent_id)
    if not agent:
        raise HTTPException(
            status_code=404, detail=f"Agent '{agent_id}' not found."
        )
    await session.delete(agent)
    await session.commit()
    redis_client = get_redis()
    await redis_client.delete(f"agent:config:{agent_id}")
    return {"status": "deleted", "agent_id": agent_id}


@app.get(
    "/api/v1/agents/{agent_id}/tools", response_model=List[MCPToolResponse]
)
async def get_agent_allowed_tools(
    agent_id: str, session: AsyncSession = Depends(get_db)
) -> List[MCPToolModel]:
    """Return RBAC-filtered MCP tool schemas exposed to this specific agent."""
    return await mcp_gateway.get_tools_for_agent(session, agent_id)


# ==============================================================================
# 2. PER-AGENT PERSISTENT MEMORY CRUD & PGVECTOR RETRIEVAL
# ==============================================================================
@app.get(
    "/api/v1/agents/{agent_id}/memories", response_model=List[MemoryResponse]
)
async def list_agent_memories(
    agent_id: str,
    memory_type: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
) -> List[AgentMemoryModel]:
    stmt = (
        select(AgentMemoryModel)
        .where(AgentMemoryModel.agent_id == agent_id)
        .order_by(AgentMemoryModel.created_at.desc())
        .limit(limit)
    )
    if memory_type:
        stmt = stmt.where(AgentMemoryModel.memory_type == memory_type)
    result = await session.execute(stmt)
    return list(result.scalars().all())


@app.post(
    "/api/v1/agents/{agent_id}/memories",
    response_model=MemoryResponse,
    status_code=201,
)
async def create_agent_memory(
    agent_id: str,
    payload: MemoryCreate,
    session: AsyncSession = Depends(get_db),
) -> AgentMemoryModel:
    agent = await session.get(AgentModel, agent_id)
    if not agent:
        raise HTTPException(
            status_code=404, detail=f"Agent '{agent_id}' not found."
        )
    embedding = payload.embedding or await compute_embedding(payload.content)
    mem = AgentMemoryModel(
        agent_id=agent_id,
        memory_type=payload.memory_type,
        content=payload.content,
        embedding=embedding,
    )
    session.add(mem)
    await session.commit()
    await session.refresh(mem)
    return mem


@app.post(
    "/api/v1/agents/{agent_id}/memories/search",
    response_model=List[MemoryResponse],
)
async def search_agent_memories(
    agent_id: str,
    payload: MemorySearchRequest,
    session: AsyncSession = Depends(get_db),
) -> List[MemoryResponse]:
    """
    Hydration Memory Retrieval:
    Embed the task description and retrieve top-k nearest memories scoped to `agent_id`
    using pgvector cosine distance (`<=>`).
    """
    query_vec = await compute_embedding(payload.query)
    distance_expr = AgentMemoryModel.embedding.cosine_distance(query_vec)

    stmt = select(AgentMemoryModel, distance_expr.label("distance")).where(
        AgentMemoryModel.agent_id == agent_id
    )
    if payload.memory_type:
        stmt = stmt.where(AgentMemoryModel.memory_type == payload.memory_type)
    stmt = stmt.order_by(distance_expr.asc()).limit(payload.top_k)

    result = await session.execute(stmt)
    items: List[MemoryResponse] = []
    for mem, dist in result.all():
        sim = max(0.0, round(1.0 - float(dist or 0.0), 4))
        items.append(
            MemoryResponse(
                id=mem.id,
                agent_id=mem.agent_id,
                memory_type=mem.memory_type,
                content=mem.content,
                similarity=sim,
                created_at=mem.created_at,
            )
        )
    return items


@app.delete("/api/v1/agents/{agent_id}/memories/{memory_id}")
async def delete_agent_memory(
    agent_id: str,
    memory_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, str]:
    mem = await session.get(AgentMemoryModel, memory_id)
    if not mem or mem.agent_id != agent_id:
        raise HTTPException(status_code=404, detail="Memory not found.")
    await session.delete(mem)
    await session.commit()
    return {"status": "deleted", "memory_id": str(memory_id)}


# ==============================================================================
# 3. CENTRALIZED MCP TOOLBOX GATEWAY (/api/v1/tools)
# ==============================================================================
@app.get("/api/v1/tools", response_model=List[MCPToolResponse])
async def list_tools(
    agent_id: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> List[MCPToolModel]:
    if agent_id:
        return await mcp_gateway.get_tools_for_agent(session, agent_id)
    # Ensure default builtins exist in DB
    for tool_def in mcp_gateway.default_tool_catalog():
        existing = await session.get(MCPToolModel, tool_def["id"])
        if not existing:
            session.add(MCPToolModel(**tool_def))
    await session.commit()
    result = await session.execute(
        select(MCPToolModel).order_by(MCPToolModel.id.asc())
    )
    return list(result.scalars().all())


@app.post("/api/v1/tools", response_model=MCPToolResponse, status_code=201)
async def create_tool(
    payload: MCPToolCreate, session: AsyncSession = Depends(get_db)
) -> MCPToolModel:
    existing = await session.get(MCPToolModel, payload.id)
    if existing:
        raise HTTPException(
            status_code=409, detail=f"Tool '{payload.id}' already exists."
        )
    tool = MCPToolModel(**payload.model_dump())
    session.add(tool)
    await session.commit()
    await session.refresh(tool)
    return tool


@app.get("/api/v1/tools/{tool_id}", response_model=MCPToolResponse)
async def get_tool(
    tool_id: str, session: AsyncSession = Depends(get_db)
) -> MCPToolModel:
    tool = await session.get(MCPToolModel, tool_id)
    if not tool:
        raise HTTPException(
            status_code=404, detail=f"Tool '{tool_id}' not found."
        )
    return tool


@app.put("/api/v1/tools/{tool_id}", response_model=MCPToolResponse)
async def update_tool(
    tool_id: str,
    payload: MCPToolUpdate,
    session: AsyncSession = Depends(get_db),
) -> MCPToolModel:
    tool = await session.get(MCPToolModel, tool_id)
    if not tool:
        raise HTTPException(
            status_code=404, detail=f"Tool '{tool_id}' not found."
        )
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(tool, k, v)
    await session.commit()
    await session.refresh(tool)
    return tool


@app.delete("/api/v1/tools/{tool_id}")
async def delete_tool(
    tool_id: str, session: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    tool = await session.get(MCPToolModel, tool_id)
    if not tool:
        raise HTTPException(
            status_code=404, detail=f"Tool '{tool_id}' not found."
        )
    await session.delete(tool)
    await session.commit()
    return {"status": "deleted", "tool_id": tool_id}


@app.post("/api/v1/tools/invoke", response_model=ToolInvokeResponse)
async def invoke_mcp_tool(
    payload: ToolInvokeRequest, session: AsyncSession = Depends(get_db)
) -> ToolInvokeResponse:
    return await mcp_gateway.invoke_tool(session, payload)


@app.post("/api/v1/tools/sync")
async def sync_mcp_servers(
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    discovered = await mcp_gateway.sync_external_mcp_servers(session)
    await session.commit()
    return {"status": "synced", "external_tools_discovered": discovered}


# ==============================================================================
# 4. WORKFLOW ENGINE & BPMN 2.0 DUAL REPRESENTATION (/api/v1/workflows)
# ==============================================================================
@app.get("/api/v1/workflows", response_model=List[WorkflowResponse])
async def list_workflows(
    session: AsyncSession = Depends(get_db),
) -> List[WorkflowModel]:
    result = await session.execute(
        select(WorkflowModel).order_by(WorkflowModel.id.asc())
    )
    return list(result.scalars().all())


@app.post(
    "/api/v1/workflows", response_model=WorkflowResponse, status_code=201
)
async def create_workflow(
    payload: WorkflowCreate, session: AsyncSession = Depends(get_db)
) -> WorkflowModel:
    existing = await session.get(WorkflowModel, payload.id)
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Workflow '{payload.id}' already exists.",
        )

    state_graph: Dict[str, Any] = {"nodes": [], "edges": []}
    yaml_source = payload.yaml_source
    bpmn_xml = payload.bpmn_xml

    if payload.state_graph:
        state_graph = payload.state_graph.model_dump(exclude_unset=True)
    elif yaml_source:
        parsed = workflow_engine.parse_yaml_to_graph(yaml_source)
        state_graph = workflow_engine.normalize_state_graph(parsed)
    elif bpmn_xml:
        state_graph = workflow_engine.bpmn_xml_to_graph(bpmn_xml)

    for field in WORKFLOW_CONTRACT_FIELDS:
        if field in payload.model_fields_set:
            state_graph[field] = getattr(payload, field)
    state_graph = workflow_engine.ensure_lifecycle_events(state_graph)

    if not yaml_source:
        yaml_source = workflow_engine.graph_to_yaml(
            payload.id, payload.name, payload.description, state_graph
        )
    if not bpmn_xml:
        bpmn_xml = workflow_engine.graph_to_bpmn_xml(
            payload.id, payload.name, state_graph
        )

    wf = WorkflowModel(
        id=payload.id,
        name=payload.name,
        description=payload.description,
        state_graph=state_graph,
        yaml_source=yaml_source,
        bpmn_xml=bpmn_xml,
    )
    session.add(wf)
    await session.commit()
    await session.refresh(wf)
    await workflow_engine._publish_event(
        {
            "event": "workflow.created",
            "workflow_id": wf.id,
            "name": wf.name,
            "source": "api",
        }
    )
    return wf


@app.get("/api/v1/workflows/{workflow_id}", response_model=WorkflowResponse)
async def get_workflow(
    workflow_id: str, session: AsyncSession = Depends(get_db)
) -> WorkflowModel:
    wf = await session.get(WorkflowModel, workflow_id)
    if not wf:
        raise HTTPException(
            status_code=404, detail=f"Workflow '{workflow_id}' not found."
        )
    return wf


@app.put("/api/v1/workflows/{workflow_id}", response_model=WorkflowResponse)
async def update_workflow(
    workflow_id: str,
    payload: WorkflowUpdate,
    session: AsyncSession = Depends(get_db),
) -> WorkflowModel:
    wf = await session.get(WorkflowModel, workflow_id)
    if not wf:
        raise HTTPException(
            status_code=404, detail=f"Workflow '{workflow_id}' not found."
        )

    if payload.name is not None:
        wf.name = payload.name
    if payload.description is not None:
        wf.description = payload.description

    if payload.bpmn_xml is not None:
        wf.bpmn_xml = payload.bpmn_xml
        wf.state_graph = workflow_engine.bpmn_xml_to_graph(payload.bpmn_xml)
        wf.yaml_source = workflow_engine.graph_to_yaml(
            wf.id, wf.name, wf.description, wf.state_graph
        )
    elif payload.yaml_source is not None:
        wf.yaml_source = payload.yaml_source
        parsed = workflow_engine.parse_yaml_to_graph(payload.yaml_source)
        wf.state_graph = workflow_engine.normalize_state_graph(parsed)
        wf.bpmn_xml = workflow_engine.graph_to_bpmn_xml(
            wf.id, wf.name, wf.state_graph
        )
    elif payload.state_graph is not None:
        wf.state_graph = payload.state_graph.model_dump(exclude_unset=True)

    for field in WORKFLOW_CONTRACT_FIELDS:
        if field in payload.model_fields_set:
            wf.state_graph = dict(wf.state_graph or {})
            wf.state_graph[field] = getattr(payload, field)

    if wf.state_graph:
        wf.state_graph = workflow_engine.ensure_lifecycle_events(wf.state_graph)
        wf.yaml_source = workflow_engine.graph_to_yaml(
            wf.id, wf.name, wf.description, wf.state_graph
        )
        wf.bpmn_xml = workflow_engine.graph_to_bpmn_xml(
            wf.id, wf.name, wf.state_graph
        )

    await session.commit()
    await session.refresh(wf)
    await workflow_engine._publish_event(
        {
            "event": "workflow.updated",
            "workflow_id": wf.id,
            "name": wf.name,
            "source": "api",
        }
    )
    return wf


@app.delete("/api/v1/workflows/{workflow_id}")
async def delete_workflow(
    workflow_id: str, session: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    wf = await session.get(WorkflowModel, workflow_id)
    if not wf:
        raise HTTPException(
            status_code=404, detail=f"Workflow '{workflow_id}' not found."
        )
    await session.delete(wf)
    await session.commit()
    return {"status": "deleted", "workflow_id": workflow_id}


@app.post("/api/v1/workflows/convert")
async def convert_workflow_representation(
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Bi-directional converter between YAML/JSON state_graph and BPMN 2.0 XML."""
    wf_id = payload.get("id", "converted_workflow")
    name = payload.get("name", "Converted Workflow")
    description = payload.get("description", "")

    if payload.get("bpmn_xml"):
        graph = workflow_engine.bpmn_xml_to_graph(payload["bpmn_xml"])
        yaml_str = workflow_engine.graph_to_yaml(
            wf_id, name, description, graph
        )
        return {
            "state_graph": graph,
            "yaml_source": yaml_str,
            "bpmn_xml": payload["bpmn_xml"],
        }

    if payload.get("yaml_source"):
        parsed = workflow_engine.parse_yaml_to_graph(payload["yaml_source"])
        graph = workflow_engine.normalize_state_graph(parsed)
        bpmn_xml = workflow_engine.graph_to_bpmn_xml(
            parsed.get("id", wf_id), parsed.get("name", name), graph
        )
        return {
            "state_graph": graph,
            "yaml_source": payload["yaml_source"],
            "bpmn_xml": bpmn_xml,
        }

    graph = payload.get("state_graph") or {"nodes": [], "edges": []}
    return {
        "state_graph": graph,
        "yaml_source": workflow_engine.graph_to_yaml(
            wf_id, name, description, graph
        ),
        "bpmn_xml": workflow_engine.graph_to_bpmn_xml(wf_id, name, graph),
    }


@app.post(
    "/api/v1/workflows/preflight",
    response_model=WorkflowPreflightResponse,
)
async def preflight_workflow(
    payload: WorkflowPreflightRequest,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    return await preflight_check_workflow(
        session,
        payload.workflow_id,
        required_capabilities=payload.required_capabilities,
    )


@app.post(
    "/api/v1/workflows/{workflow_id}/run",
    response_model=WorkflowRunResponse,
    status_code=201,
)
async def trigger_workflow_run(
    workflow_id: str,
    payload: WorkflowTriggerRequest,
    session: AsyncSession = Depends(get_db),
) -> WorkflowRunModel:
    wf = await session.get(WorkflowModel, workflow_id)
    if not wf:
        raise HTTPException(
            status_code=404, detail=f"Workflow '{workflow_id}' not found."
        )
    return await workflow_engine.start_workflow_run(
        session, wf, payload.initial_prompt, payload.context
    )


@app.get(
    "/api/v1/workflows/{workflow_id}/runs",
    response_model=List[WorkflowRunResponse],
)
async def list_workflow_runs(
    workflow_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    session: AsyncSession = Depends(get_db),
) -> List[WorkflowRunModel]:
    stmt = (
        select(WorkflowRunModel)
        .where(WorkflowRunModel.workflow_id == workflow_id)
        .order_by(WorkflowRunModel.created_at.desc())
        .limit(limit)
    )
    res = await session.execute(stmt)
    return list(res.scalars().all())


@app.post(
    "/api/v1/workflows/runs/{run_id}/clarify",
    response_model=WorkflowRunResponse,
)
async def clarify_workflow_run(
    run_id: uuid.UUID,
    payload: WorkflowClarificationRequest,
    session: AsyncSession = Depends(get_db),
) -> WorkflowRunModel:
    run = await session.get(WorkflowRunModel, run_id)
    if run is None:
        raise HTTPException(
            status_code=404,
            detail=f"Workflow run '{run_id}' not found.",
        )
    workflow = await session.get(WorkflowModel, run.workflow_id)
    if workflow is None:
        raise HTTPException(
            status_code=404,
            detail=f"Workflow '{run.workflow_id}' not found.",
        )
    try:
        return await workflow_engine.clarify_workflow_run(
            session,
            workflow,
            run,
            payload.answers,
            reviewer_id=payload.reviewer_id,
        )
    except ClarificationStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post(
    "/api/v1/dispatch",
    response_model=DispatchResponse,
    status_code=201,
)
async def dispatch_goal(
    payload: DispatchRequest,
    session: AsyncSession = Depends(get_db),
) -> DispatchResponse:
    master_wf = await session.get(WorkflowModel, "master_dispatch_pipeline")
    if master_wf is None:
        wf_candidates = [
            WORKFLOWS_DIR / "master_dispatch_pipeline.yaml",
            Path(__file__).resolve().parent.parent.parent
            / "workflows"
            / "master_dispatch_pipeline.yaml",
        ]
        for yaml_path in wf_candidates:
            if not yaml_path.exists():
                continue
            raw_yaml = yaml_path.read_text(encoding="utf-8")
            parsed = workflow_engine.parse_yaml_to_graph(raw_yaml)
            state_graph = workflow_engine.ensure_lifecycle_events(
                workflow_engine.normalize_state_graph(parsed)
            )
            master_wf = WorkflowModel(
                id="master_dispatch_pipeline",
                name=parsed["name"],
                description=parsed.get("description", ""),
                state_graph=state_graph,
                yaml_source=raw_yaml,
                bpmn_xml=workflow_engine.graph_to_bpmn_xml(
                    "master_dispatch_pipeline",
                    parsed["name"],
                    state_graph,
                ),
            )
            session.add(master_wf)
            await session.commit()
            await session.refresh(master_wf)
            break
    if master_wf is None:
        raise HTTPException(
            status_code=503,
            detail="master_dispatch_pipeline is not registered.",
        )

    run_context = dict(payload.context or {})
    run_context["goal"] = payload.goal
    run_context["allow_clarification"] = payload.allow_clarification
    run_context["allow_auto_build"] = payload.allow_auto_build

    run = await workflow_engine.start_workflow_run(
        session,
        master_wf,
        initial_prompt=payload.goal,
        context=run_context,
    )
    ctx = dict(run.context or {})
    return DispatchResponse(
        run_id=run.id,
        workflow_id=master_wf.id,
        status=run.status,
        action_taken=str(ctx.get("action_taken") or run.status),
        target_workflow_id=ctx.get("target_workflow_id"),
        child_run_id=ctx.get("child_run_id"),
        decision=ctx.get("dispatch_decision"),
        preflight=ctx.get("dispatch_preflight"),
        clarification_questions=list(ctx.get("clarification_questions") or []),
    )


@app.get("/api/v1/dispatch/records")
async def list_dispatch_records(
    limit: int = Query(default=50, ge=1, le=200),
    decision_status: Optional[str] = Query(default=None),
    final_outcome: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    """Inspect append-only Master Dispatch ledger records."""
    stmt = (
        select(DispatchRecordModel)
        .order_by(desc(DispatchRecordModel.created_at))
        .limit(limit)
    )
    if decision_status:
        stmt = stmt.where(DispatchRecordModel.decision_status == decision_status)
    if final_outcome:
        stmt = stmt.where(DispatchRecordModel.final_outcome == final_outcome)
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(row.id),
            "run_id": row.run_id,
            "goal": row.goal,
            "decision_status": row.decision_status,
            "decision_provider": row.decision_provider,
            "decision_confidence": row.decision_confidence,
            "decision_latency_ms": row.decision_latency_ms,
            "matched_workflow_id": row.matched_workflow_id,
            "missing_tools": list(row.missing_tools or []),
            "rbac_gaps": list(row.rbac_gaps or []),
            "clarification_qa": list(row.clarification_qa or []),
            "child_build_runs": list(row.child_build_runs or []),
            "target_run_id": row.target_run_id,
            "final_outcome": row.final_outcome,
            "rework_count": int(row.rework_count or 0),
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        }
        for row in rows
    ]


# ==============================================================================
# 5. SHARED BLACKBOARD SYSTEM & HITL GATES (/api/v1/blackboard)
# ==============================================================================
@app.get(
    "/api/v1/blackboard", response_model=List[BlackboardEntryResponse]
)
async def list_blackboard_entries(
    workflow_id: Optional[str] = Query(default=None),
    entry_type: Optional[str] = Query(default=None),
    agent_id: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    session: AsyncSession = Depends(get_db),
) -> List[BlackboardEntryModel]:
    stmt = select(BlackboardEntryModel).order_by(
        BlackboardEntryModel.created_at.desc()
    )
    if workflow_id and workflow_id.lower() not in ("all", "none", "*", ""):
        stmt = stmt.where(BlackboardEntryModel.workflow_id == workflow_id)
    if entry_type:
        stmt = stmt.where(BlackboardEntryModel.entry_type == entry_type)
    if agent_id:
        stmt = stmt.where(BlackboardEntryModel.agent_id == agent_id)
    stmt = stmt.limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


@app.post(
    "/api/v1/blackboard",
    response_model=BlackboardEntryResponse,
    status_code=201,
)
async def create_blackboard_entry(
    payload: BlackboardEntryCreate, session: AsyncSession = Depends(get_db)
) -> BlackboardEntryModel:
    entry = BlackboardEntryModel(
        workflow_id=payload.workflow_id,
        task_id=payload.task_id,
        agent_id=payload.agent_id,
        entry_type=payload.entry_type,
        content=payload.content,
        metadata_=payload.metadata,
    )
    session.add(entry)
    await session.commit()
    await session.refresh(entry)

    # Publish real-time event to Redis Pub/Sub `channel:blackboard:events`
    await workflow_engine._publish_event(
        {
            "event": "blackboard.entry_created",
            "id": str(entry.id),
            "workflow_id": entry.workflow_id,
            "task_id": entry.task_id,
            "agent_id": entry.agent_id,
            "entry_type": entry.entry_type,
            "content": entry.content,
            "metadata": entry.metadata_,
            "created_at": entry.created_at.isoformat(),
        }
    )

    # Also mirror into DAG blackboard_nodes
    try:
        latest_nodes = await session.execute(
            select(BlackboardNodeModel.id)
            .where(BlackboardNodeModel.workflow_id == payload.workflow_id)
            .order_by(BlackboardNodeModel.created_at.desc())
            .limit(1)
        )
        prev_node_id = latest_nodes.scalar_one_or_none()
        relation = (
            "implements"
            if payload.entry_type == "code"
            else (
                "critiques"
                if payload.entry_type == "critique"
                else "steers" if payload.entry_type == "steering" else "implements"
            )
        )
        await graph_engine.create_node(
            session=session,
            workflow_id=payload.workflow_id,
            author_agent_id=payload.agent_id,
            node_type=payload.entry_type,
            payload={"content": payload.content, **payload.metadata},
            task_id=payload.task_id,
            parent_node_id=prev_node_id,
            relation_type=relation,
        )
        await session.commit()
    except Exception as exc:
        logger.warning(f"DAG mirror notice: {exc}")

    # Trigger automated state pruning if debate exceeds threshold
    await workflow_engine.prune_and_summarize_blackboard(
        session, payload.workflow_id
    )
    return entry


@app.post(
    "/api/v1/blackboard/steer",
    response_model=BlackboardEntryResponse,
    status_code=201,
)
async def post_operator_steering(
    payload: SteeringCreate, session: AsyncSession = Depends(get_db)
) -> BlackboardEntryModel:
    """
    Operator Steering Endpoint:
    Writes a `steering` entry onto the Blackboard that running agents consume on their next turn.
    """
    entry = BlackboardEntryModel(
        workflow_id=payload.workflow_id,
        task_id=payload.task_id,
        agent_id=payload.agent_id,
        entry_type="steering",
        content=payload.content,
        metadata_={"target_agent_id": payload.target_agent_id, "active": True},
    )
    session.add(entry)
    await session.commit()
    await session.refresh(entry)

    await workflow_engine._publish_event(
        {
            "event": "blackboard.steering_injected",
            "id": str(entry.id),
            "workflow_id": entry.workflow_id,
            "agent_id": entry.agent_id,
            "target_agent_id": payload.target_agent_id,
            "entry_type": "steering",
            "content": entry.content,
            "created_at": entry.created_at.isoformat(),
        }
    )
    return entry


@app.post("/api/v1/blackboard/prune")
async def prune_blackboard_endpoint(
    workflow_id: str = Query(...),
    threshold: int = Query(default=5, ge=2),
    keep_recent: int = Query(default=2, ge=1),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    summary = await workflow_engine.prune_and_summarize_blackboard(
        session, workflow_id, threshold=threshold, keep_recent=keep_recent
    )
    if not summary:
        return {
            "status": "no_prune_needed",
            "workflow_id": workflow_id,
        }
    return {
        "status": "pruned",
        "workflow_id": workflow_id,
        "summary_entry_id": str(summary.id),
        "summary_content": summary.content,
    }


# --- BLACKBOARD ADJACENCY DAG & TOPOLOGICAL LINEAGE ENDPOINTS ---
@app.post(
    "/api/v1/blackboard/nodes",
    response_model=BlackboardNodeResponse,
    status_code=201,
)
async def create_blackboard_node(
    payload: BlackboardNodeCreate, session: AsyncSession = Depends(get_db)
) -> BlackboardNodeModel:
    try:
        node = await graph_engine.create_node(
            session=session,
            workflow_id=payload.workflow_id,
            author_agent_id=payload.author_agent_id,
            node_type=payload.node_type,
            payload=payload.payload,
            task_id=payload.task_id,
            status=payload.status,
            parent_node_id=payload.parent_node_id,
            relation_type=payload.relation_type,
        )
        await session.commit()
        await session.refresh(node)

        await workflow_engine._publish_event(
            {
                "event": "blackboard.node_created",
                "id": str(node.id),
                "workflow_id": node.workflow_id,
                "node_type": node.node_type,
                "author_agent_id": node.author_agent_id,
                "status": node.status,
            }
        )
        return node
    except GraphCycleException as exc:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


@app.post(
    "/api/v1/blackboard/edges",
    response_model=BlackboardEdgeResponse,
    status_code=201,
)
async def create_blackboard_edge(
    payload: BlackboardEdgeCreate, session: AsyncSession = Depends(get_db)
) -> BlackboardEdgeModel:
    try:
        edge = await graph_engine.add_edge(
            session=session,
            source_id=payload.source_id,
            target_id=payload.target_id,
            relation_type=payload.relation_type,
        )
        await session.commit()
        return edge
    except GraphCycleException as exc:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


@app.get(
    "/api/v1/blackboard/graph/{workflow_id}",
    response_model=BlackboardGraphResponse,
)
async def get_blackboard_graph(
    workflow_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    graph_data = await graph_engine.get_full_graph(session, workflow_id, limit=limit)
    lineage = await graph_engine.get_active_lineage(session, workflow_id)
    return {
        "workflow_id": workflow_id,
        "nodes": graph_data["nodes"],
        "edges": graph_data["edges"],
        "active_lineage": lineage,
    }


@app.get(
    "/api/v1/blackboard/lineage/{node_id}",
    response_model=List[BlackboardNodeResponse],
)
async def get_node_lineage(
    node_id: uuid.UUID, session: AsyncSession = Depends(get_db)
) -> List[BlackboardNodeModel]:
    node = await session.get(BlackboardNodeModel, node_id)
    if not node:
        raise HTTPException(status_code=404, detail="Node not found")
    return await graph_engine.get_active_lineage(
        session, node.workflow_id, leaf_node_id=node.id
    )


@app.get("/api/v1/mcp/tool-chain", response_model=ToolChainResponse)
async def resolve_mcp_tool_chain(
    source_type: str = Query(...),
    target_type: str = Query(...),
) -> Dict[str, Any]:
    chain = mcp_gateway.resolve_tool_chain(source_type, target_type)
    return {
        "source_type": source_type,
        "target_type": target_type,
        "tool_chain": chain,
        "resolved": chain is not None,
    }



@app.post("/api/v1/blackboard/task-complete")
async def notify_task_completed(
    payload: Dict[str, Any], session: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Callback invoked by stateless `agent-worker` instances upon finishing a task,
    advancing the workflow state machine to the next node(s).
    """
    workflow_id = payload.get("workflow_id")
    run_id = payload.get("run_id")
    node_id = payload.get("node_id")
    verdict = payload.get("verdict", "PASS")

    if workflow_id and run_id and node_id:
        wf = await session.get(WorkflowModel, workflow_id)
        try:
            run_uuid = uuid.UUID(str(run_id))
            run = await session.get(WorkflowRunModel, run_uuid)
        except ValueError:
            run = None

        if wf and run:
            ctx = dict(run.context or {})
            ctx["last_verdict"] = verdict
            run.context = ctx
            await workflow_engine.advance_from_node(
                session, wf, run, node_id, branch_outcome=verdict
            )
            return {
                "status": "workflow_advanced",
                "run_id": str(run.id),
                "run_status": run.status,
                "current_nodes": run.current_nodes,
            }

    return {"status": "acknowledged"}


# --- Human-in-the-Loop (HITL) Queue Endpoints ---
@app.get("/api/v1/blackboard/hitl", response_model=List[HITLTicketResponse])
async def list_hitl_tickets(
    status: Optional[str] = Query(default=None),
    workflow_id: Optional[str] = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
    session: AsyncSession = Depends(get_db),
) -> List[HITLTicketModel]:
    stmt = select(HITLTicketModel).order_by(HITLTicketModel.created_at.desc())
    if status:
        stmt = stmt.where(HITLTicketModel.status == status)
    if workflow_id:
        stmt = stmt.where(HITLTicketModel.workflow_id == workflow_id)
    stmt = stmt.limit(limit)
    res = await session.execute(stmt)
    return list(res.scalars().all())


@app.post(
    "/api/v1/blackboard/hitl/{ticket_id}/decide",
    response_model=HITLTicketResponse,
)
async def decide_hitl_ticket(
    ticket_id: uuid.UUID,
    payload: HITLDecisionRequest,
    session: AsyncSession = Depends(get_db),
) -> HITLTicketModel:
    ticket = await session.get(HITLTicketModel, ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="HITL ticket not found.")
    if ticket.status != "PENDING":
        raise HTTPException(
            status_code=400,
            detail=f"Ticket already resolved with status {ticket.status}.",
        )

    ticket.status = payload.decision
    ticket.reviewer_comment = payload.reviewer_comment
    if payload.reviewer_id:
        ticket.reviewer_id = payload.reviewer_id
    ticket.resolved_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(ticket)

    # If approved and this was a tool_approval ticket, execute the tool with bypass_approval=True
    tool_result = None
    if payload.decision == "APPROVED" and ticket.gate_type == "tool_approval":
        if ticket.tool_id:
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
            await session.refresh(ticket)

            # Record approved tool output on the Blackboard
            bb_entry = BlackboardEntryModel(
                workflow_id=ticket.workflow_id,
                task_id=ticket.task_id,
                agent_id=ticket.agent_id,
                entry_type="test_result",
                content=(
                    f"HITL Approved Tool `{ticket.tool_id}` executed.\n"
                    f"Reviewer note: {payload.reviewer_comment or 'Approved'}\n"
                    f"Result: {json.dumps(tool_result)}"
                ),
                metadata_={"hitl_ticket_id": str(ticket.id)},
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
                        source="workflow_activator",
                    )

    # If this was a workflow UserTask gate, advance the workflow run
    if ticket.gate_type == "user_task":
        run_id_str = (ticket.tool_arguments or {}).get("run_id")
        node_id = ticket.tool_id
        wf = await session.get(WorkflowModel, ticket.workflow_id)
        if wf and run_id_str and node_id:
            try:
                run = await session.get(
                    WorkflowRunModel, uuid.UUID(str(run_id_str))
                )
            except ValueError:
                run = None
            if run:
                if payload.decision == "APPROVED":
                    context = dict(run.context or {})
                    approved_nodes = list(
                        context.get("approved_workflow_nodes") or []
                    )
                    if node_id not in approved_nodes:
                        approved_nodes.append(node_id)
                    context["approved_workflow_nodes"] = approved_nodes
                    run.context = context
                    await workflow_engine.advance_from_node(
                        session, wf, run, node_id, branch_outcome="PASS"
                    )
                else:
                    run.status = "FAILED"
                    await session.commit()

    # Automatically create permanent approval policy if requested (Invariant 16)
    if payload.decision == "APPROVED" and payload.auto_approve_policy:
        from app.mcp_gateway import matches_command_pattern

        pol_type = payload.auto_approve_policy
        p_pattern = (payload.pattern or "").strip() or None
        if pol_type == "command_pattern" and not p_pattern and ticket.tool_id == "bash_executor":
            cmd = str((ticket.tool_arguments or {}).get("command", "")).strip()
            words = cmd.split()
            if len(words) == 1:
                p_pattern = words[0]
            elif len(words) > 1:
                p_pattern = f"{words[0]} *"
            else:
                p_pattern = "cmd *"

        pol_tool_id = ticket.tool_id if pol_type in ("tool", "command_pattern") else None
        # "Always Allow Tool" applies globally across authorized agents (RBAC Invariant 4 still enforced)
        pol_agent_id = None
        pol_workflow_id = ticket.workflow_id if pol_type == "workflow_node" else None
        pol_node_id = ticket.tool_id if pol_type == "workflow_node" else None

        existing_stmt = select(ApprovalPolicyModel).where(
            ApprovalPolicyModel.enabled == True,
            ApprovalPolicyModel.policy_type == pol_type,
            ApprovalPolicyModel.tool_id == pol_tool_id,
            ApprovalPolicyModel.agent_id == pol_agent_id,
            ApprovalPolicyModel.workflow_id == pol_workflow_id,
            ApprovalPolicyModel.node_id == pol_node_id,
            ApprovalPolicyModel.pattern == p_pattern,
        )
        existing_pol = (await session.execute(existing_stmt)).scalars().first()
        if existing_pol is not None:
            auto_pol = existing_pol
        else:
            auto_pol = ApprovalPolicyModel(
                policy_type=pol_type,
                tool_id=pol_tool_id,
                agent_id=pol_agent_id,
                workflow_id=pol_workflow_id,
                node_id=pol_node_id,
                pattern=p_pattern,
                enabled=True,
                created_by="operator",
            )
            session.add(auto_pol)
            await session.commit()
            await session.refresh(auto_pol)

        # Retroactively auto-approve any other queued PENDING tickets matching this new policy
        if pol_type in ("tool", "command_pattern") and pol_tool_id:
            pending_stmt = select(HITLTicketModel).where(
                HITLTicketModel.status == "PENDING",
                HITLTicketModel.id != ticket.id,
                HITLTicketModel.tool_id == pol_tool_id,
            )
            other_pending = (await session.execute(pending_stmt)).scalars().all()
            for other in other_pending:
                if pol_type == "command_pattern":
                    other_cmd = str((other.tool_arguments or {}).get("command", "")).strip()
                    if not matches_command_pattern(other_cmd, p_pattern or ""):
                        continue
                other.status = "APPROVED"
                other.reviewer_comment = (
                    f"Auto-approved by newly created {pol_type} policy ({auto_pol.id})"
                )
                other.resolved_at = datetime.now(timezone.utc)
                other_result = None
                if other.tool_id and other.gate_type != "user_task":
                    exec_resp = await mcp_gateway.invoke_tool(
                        session,
                        ToolInvokeRequest(
                            agent_id=other.agent_id,
                            tool_id=other.tool_id,
                            arguments=other.tool_arguments or {},
                            workflow_id=other.workflow_id,
                            task_id=other.task_id,
                            bypass_approval=True,
                        ),
                    )
                    other_result = exec_resp.model_dump(mode="json")
                    other.execution_result = other_result
                await session.commit()
                await workflow_engine._publish_event(
                    {
                        "event": "hitl.ticket_resolved",
                        "ticket_id": str(other.id),
                        "workflow_id": other.workflow_id,
                        "task_id": other.task_id,
                        "agent_id": other.agent_id,
                        "decision": other.status,
                        "reviewer_comment": other.reviewer_comment,
                        "tool_result": other_result,
                    }
                )
                if (other.tool_arguments or {}).get("_continuation"):
                    try:
                        await continuation_engine.handle_ticket_resolved(session, other.id)
                    except Exception:
                        pass

    await workflow_engine._publish_event(
        {
            "event": "hitl.ticket_resolved",
            "ticket_id": str(ticket.id),
            "workflow_id": ticket.workflow_id,
            "task_id": ticket.task_id,
            "agent_id": ticket.agent_id,
            "decision": ticket.status,
            "reviewer_comment": ticket.reviewer_comment,
            "tool_result": tool_result,
        }
    )
    if (ticket.tool_arguments or {}).get("_continuation"):
        try:
            await continuation_engine.handle_ticket_resolved(session, ticket.id)
        except Exception:
            pass
    return ticket


# --- Auto-Approval Policies Endpoints (Invariant 16) ---
@app.get("/api/v1/approvals/policies", response_model=List[ApprovalPolicyResponse])
async def list_approval_policies(
    policy_type: Optional[str] = Query(default=None),
    tool_id: Optional[str] = Query(default=None),
    workflow_id: Optional[str] = Query(default=None),
    enabled: Optional[bool] = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> List[ApprovalPolicyModel]:
    stmt = select(ApprovalPolicyModel).order_by(ApprovalPolicyModel.created_at.desc())
    if policy_type:
        stmt = stmt.where(ApprovalPolicyModel.policy_type == policy_type)
    if tool_id:
        stmt = stmt.where(ApprovalPolicyModel.tool_id == tool_id)
    if workflow_id:
        stmt = stmt.where(ApprovalPolicyModel.workflow_id == workflow_id)
    if enabled is not None:
        stmt = stmt.where(ApprovalPolicyModel.enabled == enabled)
    res = await session.execute(stmt)
    return list(res.scalars().all())


@app.post(
    "/api/v1/approvals/policies",
    response_model=ApprovalPolicyResponse,
    status_code=201,
)
async def create_approval_policy(
    payload: ApprovalPolicyCreate,
    session: AsyncSession = Depends(get_db),
) -> ApprovalPolicyModel:
    policy = ApprovalPolicyModel(
        policy_type=payload.policy_type,
        tool_id=payload.tool_id,
        agent_id=payload.agent_id,
        workflow_id=payload.workflow_id,
        node_id=payload.node_id,
        pattern=payload.pattern,
        enabled=payload.enabled,
        created_by=payload.created_by,
    )
    session.add(policy)
    await session.commit()
    await session.refresh(policy)
    return policy


@app.patch(
    "/api/v1/approvals/policies/{policy_id}",
    response_model=ApprovalPolicyResponse,
)
async def update_approval_policy(
    policy_id: uuid.UUID,
    payload: ApprovalPolicyUpdate,
    session: AsyncSession = Depends(get_db),
) -> ApprovalPolicyModel:
    policy = await session.get(ApprovalPolicyModel, policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Policy not found.")
    if payload.enabled is not None:
        policy.enabled = payload.enabled
    if payload.pattern is not None:
        policy.pattern = payload.pattern
    await session.commit()
    await session.refresh(policy)
    return policy


@app.delete("/api/v1/approvals/policies/{policy_id}")
async def delete_approval_policy(
    policy_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    policy = await session.get(ApprovalPolicyModel, policy_id)
    if not policy:
        raise HTTPException(status_code=404, detail="Policy not found.")
    await session.delete(policy)
    await session.commit()
    return {"status": "deleted", "policy_id": str(policy_id)}



# ==============================================================================
# 6. CONCIERGE ADMIN AGENT (/api/v1/chat) & WEBSOCKET STREAM (/ws/blackboard)
# ==============================================================================
@app.post("/api/v1/chat", response_model=ConciergeChatResponse)
async def chat_with_concierge(
    payload: ConciergeChatRequest, session: AsyncSession = Depends(get_db)
) -> ConciergeChatResponse:
    return await concierge_agent.handle_chat(session, payload)


# ==============================================================================
# 7. MULTI-TIER LLM ROUTER & NVIDIA NIM GATEWAY (/api/v1/llm)
# ==============================================================================
@app.get("/api/v1/llm/status")
async def get_llm_router_status() -> Dict[str, Any]:
    import time as _time

    redis_client = await get_redis()
    env_nim_key = os.getenv("NVIDIA_NIM_API_KEY", "")
    r_nim_key = await redis_client.get("llm:config:nim_api_key")
    effective_key = r_nim_key or env_nim_key

    r_model = await redis_client.get("llm:config:default_nim_model")
    default_nim_model = r_model or os.getenv(
        "NVIDIA_NIM_DEFAULT_MODEL", "poolside/laguna-xs-2.1"
    )
    r_rpm = await redis_client.get("llm:config:nim_max_rpm")
    max_rpm = int(r_rpm) if r_rpm else int(os.getenv("NIM_MAX_RPM", "35"))

    r_pref = await redis_client.get("llm:config:prefer_local")
    prefer_local = (
        True
        if r_pref is None
        else str(r_pref).lower() not in ("false", "0", "no")
    )

    minute_bucket = int(_time.time() // 60)
    curr_rpm_raw = await redis_client.get(f"llm:nim:rpm:{minute_bucket}")
    current_rpm = int(curr_rpm_raw) if curr_rpm_raw else 0

    masked_key = None
    nim_models_list = [
        "poolside/laguna-xs-2.1",
        "minimaxai/minimax-m3.1-flash",
        "google/diffusiongemma-26b-a4b-it",
        "nvidia/nemotron-3.5-lightning-30b-a3b",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "nvidia/riva-translate-4b-instruct-v2",
        "meta/llama-guard-4-12b",
    ]
    if effective_key:
        if len(effective_key) > 10:
            masked_key = f"{effective_key[:6]}...{effective_key[-4:]}"
        else:
            masked_key = "***configured***"
        # Try fetching real-time model list from NVIDIA NIM /v1/models (cached for 1 hour in redis)
        try:
            cached_models_raw = await redis_client.get("llm:nim:models_cache")
            if cached_models_raw:
                nim_models_list = json.loads(cached_models_raw)
            else:
                async with httpx.AsyncClient(timeout=4.0) as client:
                    res = await client.get(
                        f"{os.getenv('NVIDIA_NIM_BASE_URL', 'https://integrate.api.nvidia.com/v1').rstrip('/')}/models",
                        headers={"Authorization": f"Bearer {effective_key}"},
                    )
                    if res.status_code == 200:
                        live_data = res.json().get("data", [])
                        live_ids = [m["id"] for m in live_data if "id" in m]
                        if live_ids:
                            # Prioritize confirmed active models first
                            active_top = [
                                "poolside/laguna-xs-2.1",
                                "minimaxai/minimax-m3.1-flash",
                                "google/diffusiongemma-26b-a4b-it",
                                "nvidia/nemotron-3.5-lightning-30b-a3b",
                                "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
                                "nvidia/riva-translate-4b-instruct-v2",
                                "meta/llama-guard-4-12b",
                            ]
                            combined = active_top + [i for i in live_ids if i not in active_top]
                            nim_models_list = combined
                            await redis_client.setex(
                                "llm:nim:models_cache", 3600, json.dumps(combined)
                            )
        except Exception as exc:
            logger.debug("Failed to pull live NIM models list: %s", exc)

    cooldowns: Dict[str, str] = {}
    stats: Dict[str, Any] = {}
    try:
        if hasattr(redis_client, "keys"):
            cd_keys = await redis_client.keys("llm:cooldown:*")
            for k in cd_keys:
                val = await redis_client.get(k)
                if val:
                    cooldowns[k.replace("llm:cooldown:", "")] = val
            st_keys = await redis_client.keys("llm:stats:*")
            for k in st_keys:
                val = await redis_client.get(k)
                if val:
                    try:
                        stats[k.replace("llm:stats:", "")] = json.loads(val)
                    except Exception:
                        pass
    except Exception:
        pass

    r_dec_en = await redis_client.get("llm:decision:enabled")
    r_legacy_rules = await redis_client.get(LEGACY_RULES_REDIS_KEY)
    legacy_rules_enabled = legacy_rules_enabled_from_value(r_legacy_rules)
    env_dec_en = os.getenv("DECISION_MODEL_ENABLED", "true").lower() not in ("false", "0", "no")
    decision_enabled = (
        env_dec_en
        if r_dec_en is None
        else str(r_dec_en).lower() not in ("false", "0", "no")
    )
    r_dec_prov = await redis_client.get("llm:decision:provider")
    decision_provider = (
        (r_dec_prov or os.getenv("DECISION_MODEL_PROVIDER", "local")).strip().lower()
    )
    if decision_provider not in ("local", "gemini"):
        decision_provider = "local"
    r_gem_key = await redis_client.get("llm:decision:gemini_api_key")
    effective_gem_key = (r_gem_key or os.getenv("GEMINI_API_KEY", "")).strip()
    r_gem_model = await redis_client.get("llm:decision:gemini_model")
    gemini_model = (
        r_gem_model or os.getenv("GEMINI_DECISION_MODEL", "gemini-decision-1")
    ).strip()
    r_ollama_clf = await redis_client.get("llm:decision:ollama_model")
    ollama_classifier_model = (
        r_ollama_clf or os.getenv("OLLAMA_CLASSIFIER_MODEL", "qwen3.5:0.8b")
    ).strip()

    classifier_url = (
        os.getenv("CLASSIFIER_OPENAI_URL")
        or os.getenv("LAN_CT118_LFM_URL")
        or os.getenv("LAN_LAPTOP_LFM_URL")
        or "http://192.168.8.180:8090/v1"
    )
    laptop_lfm_url = os.getenv("LAN_LAPTOP_LFM_URL") or "http://192.168.8.149:8090/v1"
    concierge_url = (
        os.getenv("CONCIERGE_OPENAI_URL")
        or os.getenv("LAN_CT118_QWEN_URL")
        or os.getenv("LAN_LAPTOP_QWEN_URL")
        or "http://192.168.8.180:8081/v1"
    )
    local_decision_endpoints: List[str] = []
    for ep in (classifier_url, laptop_lfm_url, concierge_url):
        if ep and ep not in local_decision_endpoints:
            local_decision_endpoints.append(ep)

    return {
        "strategy": (
            "local_first_with_nim_failover"
            if prefer_local
            else "nim_first_with_local_failover"
        ),
        "prefer_local": prefer_local,
        "decision_model": {
            "enabled": decision_enabled,
            "legacy_rules_enabled": legacy_rules_enabled,
            "provider": decision_provider,
            "gemini_api_key_configured": bool(effective_gem_key),
            "gemini_model": gemini_model,
            "ollama_classifier_model": ollama_classifier_model,
            "ollama_url": os.getenv("LOCAL_OLLAMA_URL", "http://192.168.8.136:11434"),
            "local_endpoints": local_decision_endpoints,
            "telemetry": await decision_engine.get_telemetry(redis_client=redis_client),
        },
        "nvidia_nim": {
            "base_url": os.getenv(
                "NVIDIA_NIM_BASE_URL", "https://integrate.api.nvidia.com/v1"
            ),
            "api_key_configured": bool(effective_key),
            "api_key_masked": masked_key,
            "default_model": default_nim_model,
            "max_rpm": max_rpm,
            "current_minute_rpm": current_rpm,
            "free_tier_models": nim_models_list,
        },
        "local_cluster": {
            "ollama": {
                "url": os.getenv(
                    "LOCAL_OLLAMA_URL", "http://192.168.8.136:11434"
                ),
                "models": [
                    "qwen2.5-coder:0.5b",
                    "qwen2.5-coder:7b",
                    "qwen3:8b",
                    "qwen3:1.7b",
                    "deepseek-coder-v2:16b-lite-instruct-q2_K",
                    "phi4-mini-reasoning:latest",
                    "gemma4:e2b",
                ],
            },
            "ct118": [
                {
                    "url": os.getenv("LAN_CT118_GROOT_URL", "http://192.168.8.180:8080/v1"),
                    "model": "groot-19b",
                    "provider": "openai",
                },
                {
                    "url": os.getenv("LAN_CT118_QWEN_URL", "http://192.168.8.180:8081/v1"),
                    "model": "qwen3-4b",
                    "provider": "openai",
                },
                {
                    "url": os.getenv("LAN_CT118_LFM_URL", "http://192.168.8.180:8090/v1"),
                    "model": "lfm3-1.7b",
                    "provider": "openai",
                },
            ],
            "laptop": [
                {
                    "url": os.getenv("LAN_LAPTOP_MISTRAL_URL", "http://192.168.8.149:8080/v1"),
                    "model": "mistral-24b",
                    "provider": "openai",
                },
                {
                    "url": os.getenv("LAN_LAPTOP_QWEN_URL", "http://192.168.8.149:8081/v1"),
                    "model": "qwen3-4b",
                    "provider": "openai",
                },
                {
                    "url": os.getenv("LAN_LAPTOP_LFM_URL", "http://192.168.8.149:8090/v1"),
                    "model": "lfm3-1.7b",
                    "provider": "openai",
                },
            ],
        },
        "active_cooldowns": cooldowns,
        "endpoint_telemetry": stats,
    }


@app.post("/api/v1/llm/config")
async def update_llm_router_config(
    payload: LLMRouterConfigRequest,
) -> Dict[str, Any]:
    redis_client = await get_redis()
    if payload.nvidia_nim_api_key is not None:
        await redis_client.set(
            "llm:config:nim_api_key", payload.nvidia_nim_api_key.strip()
        )
    if payload.default_nim_model is not None:
        await redis_client.set(
            "llm:config:default_nim_model", payload.default_nim_model.strip()
        )
    if payload.nim_max_rpm is not None:
        await redis_client.set(
            "llm:config:nim_max_rpm", str(payload.nim_max_rpm)
        )
    if payload.prefer_local is not None:
        await redis_client.set(
            "llm:config:prefer_local",
            "true" if payload.prefer_local else "false",
        )
    if payload.decision_model_enabled is not None:
        await redis_client.set(
            "llm:decision:enabled",
            "true" if payload.decision_model_enabled else "false",
        )
    if payload.legacy_rules_enabled is not None:
        await redis_client.set(
            LEGACY_RULES_REDIS_KEY,
            "true" if payload.legacy_rules_enabled else "false",
        )
    if payload.decision_model_provider is not None:
        prov = payload.decision_model_provider.strip().lower()
        if prov not in ("local", "gemini"):
            raise HTTPException(
                status_code=422,
                detail="decision_model_provider must be 'local' or 'gemini'",
            )
        await redis_client.set("llm:decision:provider", prov)
    if payload.gemini_api_key is not None:
        await redis_client.set(
            "llm:decision:gemini_api_key", payload.gemini_api_key.strip()
        )
    if payload.gemini_decision_model is not None:
        await redis_client.set(
            "llm:decision:gemini_model", payload.gemini_decision_model.strip()
        )
    if payload.ollama_classifier_model is not None:
        await redis_client.set(
            "llm:decision:ollama_model", payload.ollama_classifier_model.strip()
        )
    if payload.clear_cooldowns and hasattr(redis_client, "keys"):
        cd_keys = await redis_client.keys("llm:cooldown:*")
        for k in cd_keys:
            await redis_client.delete(k)

    concierge_agent.invalidate_state_cache()
    return await get_llm_router_status()


# ==============================================================================
# 8. EXTERNAL CHAT CHANNELS GATEWAY (Telegram / Discord / Easy Webhook)
# ==============================================================================
from app.channel_gateway import channel_gateway


@app.get("/api/v1/channels/status")
async def get_channels_status() -> Dict[str, Any]:
    return await channel_gateway.get_status()


@app.post("/api/v1/channels/config")
async def update_channels_config(payload: ChannelConfigRequest) -> Dict[str, Any]:
    return await channel_gateway.update_config(payload)


@app.post("/api/v1/channels/test")
async def test_channels_broadcast(
    message: Optional[str] = Query(default="🔔 [Blackboard Test] Discord webhook connectivity verified!")
) -> Dict[str, Any]:
    """Manually send a test broadcast message to all enabled external channels."""
    results = await channel_gateway.notify_text(message)
    return {"message": message, "results": results}


async def _notify_external_channels(text: str) -> None:
    """Publish a notification out to Telegram or Discord if enabled."""
    await channel_gateway.notify_text(text)


@app.post("/api/v1/channels/message")
async def incoming_channel_message(
    payload: ChannelIncomingMessage, session: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Unified inbound message endpoint for Telegram / Discord / Custom webhooks.
    Executes Concierge meta-tools (steering, workflow triggers, pruning, state queries)
    and broadcasts the result back.
    """
    concierge_res = await concierge_agent.handle_chat(
        session,
        ConciergeChatRequest(
            message=payload.message,
            workflow_id=payload.workflow_id or "code_review_pipeline",
        ),
    )

    reply_text = f"**[Blackboard {payload.channel.upper()}]**\n{concierge_res.reply}"
    asyncio.create_task(channel_gateway.notify_text(reply_text))

    return {
        "channel": payload.channel,
        "sender": payload.sender_name or "external_user",
        "reply": concierge_res.reply,
        "tool_calls_executed": concierge_res.tool_calls_executed,
    }


@app.post("/api/v1/channels/telegram/webhook")
async def telegram_webhook_endpoint(
    request_data: Dict[str, Any], session: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """
    Interactive Telegram Bot webhook receiver.
    Handles commands (/status, /cockpit, /approvals, /steer), chat queries,
    and 1-tap inline decision callbacks (callback_query).
    """
    return await channel_gateway.process_telegram_webhook(request_data, session)


# ==============================================================================
# 9. BACKLOG, IDEAS & INTAKE SYSTEM (/api/v1/backlog)
# ==============================================================================
@app.get("/api/v1/backlog", response_model=List[BacklogItemResponse])
async def list_backlog_items(
    status: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    priority: Optional[str] = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> List[BacklogItemResponse]:
    stmt = select(BacklogItemModel).order_by(BacklogItemModel.created_at.desc())
    if status:
        stmt = stmt.where(BacklogItemModel.status == status)
    if category:
        stmt = stmt.where(BacklogItemModel.category == category)
    if priority:
        stmt = stmt.where(BacklogItemModel.priority == priority)
    result = await session.execute(stmt)
    items = result.scalars().all()
    response_items = []
    for item in items:
        meta = dict(item.metadata_ or {})
        run_id = meta.get("intake_run_id")
        if run_id:
            try:
                run_uuid = uuid.UUID(run_id)
                wf_run = await session.get(WorkflowRunModel, run_uuid)
                if wf_run:
                    meta["intake_run_status"] = wf_run.status
                    meta["intake_current_nodes"] = wf_run.current_nodes
                    meta["intake_completed_nodes"] = wf_run.completed_nodes
            except Exception:
                pass

        response_items.append(
            BacklogItemResponse(
                id=item.id,
                key=item.key,
                title=item.title,
                description=item.description,
                category=item.category,
                priority=item.priority,
                status=item.status,
                tags=item.tags,
                metadata=meta,
                created_at=item.created_at,
                updated_at=item.updated_at,
            )
        )
    return response_items


@app.post("/api/v1/backlog", response_model=BacklogItemResponse)
async def create_backlog_item(
    payload: BacklogItemCreate, session: AsyncSession = Depends(get_db)
) -> BacklogItemResponse:
    # Generate sequential IDEA key
    count_res = await session.execute(select(func.count(BacklogItemModel.id)))
    next_num = (count_res.scalar_one() or 0) + 1
    key = f"IDEA-{next_num}"

    item = BacklogItemModel(
        key=key,
        title=payload.title,
        description=payload.description,
        category=payload.category,
        priority=payload.priority,
        status=payload.status,
        tags=payload.tags,
        metadata_=payload.metadata,
    )
    session.add(item)
    await session.commit()
    await session.refresh(item)

    # Publish blackboard notification
    await workflow_engine._publish_event(
        {
            "event": "backlog.created",
            "id": str(item.id),
            "key": item.key,
            "title": item.title,
            "priority": item.priority,
            "status": item.status,
        }
    )

    return BacklogItemResponse(
        id=item.id,
        key=item.key,
        title=item.title,
        description=item.description,
        category=item.category,
        priority=item.priority,
        status=item.status,
        tags=item.tags,
        metadata=item.metadata_,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


@app.get("/api/v1/backlog/{item_id}", response_model=BacklogItemResponse)
async def get_backlog_item(
    item_id: str, session: AsyncSession = Depends(get_db)
) -> BacklogItemResponse:
    stmt = select(BacklogItemModel).where(
        (BacklogItemModel.key == item_id) | (BacklogItemModel.id.cast(String) == item_id)
    )
    res = await session.execute(stmt)
    item = res.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Backlog item not found.")
    return BacklogItemResponse(
        id=item.id,
        key=item.key,
        title=item.title,
        description=item.description,
        category=item.category,
        priority=item.priority,
        status=item.status,
        tags=item.tags,
        metadata=item.metadata_,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


@app.put("/api/v1/backlog/{item_id}", response_model=BacklogItemResponse)
async def update_backlog_item(
    item_id: str,
    payload: BacklogItemUpdate,
    session: AsyncSession = Depends(get_db),
) -> BacklogItemResponse:
    stmt = select(BacklogItemModel).where(
        (BacklogItemModel.key == item_id) | (BacklogItemModel.id.cast(String) == item_id)
    )
    res = await session.execute(stmt)
    item = res.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Backlog item not found.")

    if payload.title is not None:
        item.title = payload.title
    if payload.description is not None:
        item.description = payload.description
    if payload.category is not None:
        item.category = payload.category
    if payload.priority is not None:
        item.priority = payload.priority
    if payload.status is not None:
        item.status = payload.status
    if payload.tags is not None:
        item.tags = payload.tags
    if payload.metadata is not None:
        item.metadata_ = payload.metadata

    await session.commit()
    await session.refresh(item)
    return BacklogItemResponse(
        id=item.id,
        key=item.key,
        title=item.title,
        description=item.description,
        category=item.category,
        priority=item.priority,
        status=item.status,
        tags=item.tags,
        metadata=item.metadata_,
        created_at=item.created_at,
        updated_at=item.updated_at,
    )


@app.delete("/api/v1/backlog/{item_id}")
async def delete_backlog_item(
    item_id: str, session: AsyncSession = Depends(get_db)
) -> Dict[str, str]:
    stmt = select(BacklogItemModel).where(
        (BacklogItemModel.key == item_id) | (BacklogItemModel.id.cast(String) == item_id)
    )
    res = await session.execute(stmt)
    item = res.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Backlog item not found.")
    await session.delete(item)
    await session.commit()
    return {"status": "deleted", "item_id": item_id}


@app.post("/api/v1/backlog/{item_id}/intake")
async def trigger_backlog_intake(
    item_id: str, session: AsyncSession = Depends(get_db)
) -> Dict[str, Any]:
    """Trigger the Intake & Triage pipeline workflow for this backlog item."""
    stmt = select(BacklogItemModel).where(
        (BacklogItemModel.key == item_id) | (BacklogItemModel.id.cast(String) == item_id)
    )
    res = await session.execute(stmt)
    item = res.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Backlog item not found.")

    intake_wf = await session.get(WorkflowModel, "intake_pipeline")
    if not intake_wf:
        intake_wf = await session.get(WorkflowModel, "meta_workflow_architect")
    if not intake_wf:
        raise HTTPException(status_code=404, detail="No intake workflow registered.")

    prompt = (
        f"INTAKE REVIEW FOR [{item.key}] {item.title}\n"
        f"Category: {item.category} | Priority: {item.priority}\n\n"
        f"Description:\n{item.description}\n\n"
        f"Tags: {', '.join(item.tags)}\n"
        f"Evaluate architectural feasibility, tool requirements, and security risks."
    )
    run = await workflow_engine.start_workflow_run(
        session, intake_wf, initial_prompt=prompt, context={"backlog_key": item.key}
    )

    item.metadata_ = {
        **(item.metadata_ or {}),
        "intake_run_id": str(run.id),
        "intake_workflow_id": intake_wf.id,
    }
    item.status = "triaged"
    await session.commit()

    return {
        "status": "intake_started",
        "backlog_key": item.key,
        "workflow_id": intake_wf.id,
        "run_id": str(run.id),
    }


@app.get("/api/v1/backlog/{item_id}/artifacts")
async def get_backlog_artifacts(
    item_id: str, session: AsyncSession = Depends(get_db)
) -> List[Dict[str, Any]]:
    """Return all Blackboard artifacts generated during the intake pipeline for this backlog item."""
    stmt = select(BacklogItemModel).where(
        (BacklogItemModel.key == item_id) | (BacklogItemModel.id.cast(String) == item_id)
    )
    res = await session.execute(stmt)
    item = res.scalars().first()
    if not item:
        raise HTTPException(status_code=404, detail="Backlog item not found.")

    run_id = (item.metadata_ or {}).get("intake_run_id")
    bb_stmt = select(BlackboardEntryModel).where(
        (BlackboardEntryModel.workflow_id == "intake_pipeline")
        | (BlackboardEntryModel.workflow_id == "meta_workflow_architect")
    ).order_by(BlackboardEntryModel.created_at.asc())

    bb_res = await session.execute(bb_stmt)
    entries = bb_res.scalars().all()

    filtered = []
    for e in entries:
        e_meta = e.metadata_ or {}
        if (
            e_meta.get("backlog_key") == item.key
            or (run_id and e_meta.get("run_id") == run_id)
            or (item.key in e.content)
            or (run_id and run_id in e.task_id)
        ):
            filtered.append(
                {
                    "id": str(e.id),
                    "task_id": e.task_id,
                    "agent_id": e.agent_id,
                    "entry_type": e.entry_type,
                    "content": e.content,
                    "created_at": e.created_at.isoformat(),
                }
            )
    return filtered


# ============================================================================
# Autonomous Optimizer (BAO) Endpoints (Falsifier 13)
# ============================================================================

@app.post(
    "/api/v1/optimizer/evaluate-candidate",
    response_model=OptimizerEvaluateResponse,
)
async def evaluate_optimizer_candidate(
    req: OptimizerEvaluateRequest,
    session: AsyncSession = Depends(get_db),
) -> OptimizerEvaluateResponse:
    """
    Evaluates candidate persona in shadow sandbox. Rejects regression or
    atomically snapshots prior state and promotes candidate with Redis cache invalidation.
    """
    redis_client = get_redis()
    try:
        result = await autonomous_optimizer.evaluate_and_step(
            agent_id=req.agent_id,
            candidate=req.candidate,
            session=session,
            redis_client=redis_client,
        )
        return OptimizerEvaluateResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("Optimizer evaluation failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.post(
    "/api/v1/optimizer/rollback-guard/{agent_id}",
    response_model=OptimizerRollbackResponse,
)
async def evaluate_rollback_guard(
    agent_id: str,
    req: OptimizerRollbackRequest,
    session: AsyncSession = Depends(get_db),
) -> OptimizerRollbackResponse:
    """
    Autonomous Rollback Guard (Falsifier 13.3). Checks live telemetry; if regression
    is detected, autonomously rolls back to previous snapshot in agent_revisions.
    """
    redis_client = get_redis()
    try:
        result = await autonomous_optimizer.evaluate_live_guard_and_rollback(
            agent_id=agent_id,
            session=session,
            redis_client=redis_client,
            regression_threshold=req.regression_threshold,
            force=req.force,
        )
        return OptimizerRollbackResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.exception("Rollback guard evaluation failed: %s", e)
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/v1/optimizer/metrics/{agent_id}")
async def get_agent_optimizer_metrics(
    agent_id: str,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Returns telemetry metrics and composite fitness score for an agent."""
    collector = BlackboardTelemetryCollector(session=session)
    return await collector.collect_agent_metrics(agent_id=agent_id)


@app.get(
    "/api/v1/optimizer/revisions/{agent_id}",
    response_model=List[AgentRevisionResponse],
)
async def list_agent_revisions(
    agent_id: str,
    session: AsyncSession = Depends(get_db),
) -> List[AgentRevisionResponse]:
    """Returns historical revision snapshots for rollback tracking."""
    stmt = (
        select(AgentRevisionModel)
        .where(AgentRevisionModel.agent_id == agent_id)
        .order_by(desc(AgentRevisionModel.revision_number))
    )
    res = await session.execute(stmt)
    return list(res.scalars().all())


@app.get(
    "/api/v1/optimizer/runs",
    response_model=List[OptimizationRunResponse],
)
async def list_optimization_runs(
    agent_id: Optional[str] = None,
    limit: int = 50,
    session: AsyncSession = Depends(get_db),
) -> List[OptimizationRunResponse]:
    """Lists recent optimization runs with hypotheses and promotion/rejection status."""
    stmt = select(OptimizationRunModel).order_by(desc(OptimizationRunModel.created_at))
    if agent_id:
        stmt = stmt.where(OptimizationRunModel.agent_id == agent_id)
    stmt = stmt.limit(limit)
    res = await session.execute(stmt)
    return list(res.scalars().all())


# ==============================================================================
# 10. OFFLINE MEMORY DREAMING & QUARANTINE API (Issues #20 & #21)
# ==============================================================================
@app.post("/api/v1/memory/dream")
async def run_memory_dream_pass(
    request: Request,
    agent_id: Optional[str] = Query(default=None),
    dry_run: bool = Query(default=False),
    include_dispatch_analysis: bool = Query(default=True),
    since_hours: int = Query(default=24, ge=1, le=720),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Trigger an offline copy-on-write Memory Dreaming consolidation & dispatch-analysis pass."""
    from app.dreaming import memory_dreaming_worker

    body: Dict[str, Any] = {}
    try:
        raw_body = await request.body()
        if raw_body:
            body = json.loads(raw_body)
    except Exception:
        body = {}

    effective_agent_id = body.get("agent_id", agent_id)
    effective_dry_run = bool(body.get("dry_run", dry_run))
    effective_dispatch = bool(
        body.get("include_dispatch_analysis", include_dispatch_analysis)
    )
    effective_hours = int(body.get("since_hours", since_hours))
    return await memory_dreaming_worker.run_dream_pass(
        session,
        agent_id=effective_agent_id,
        dry_run=effective_dry_run,
        include_dispatch_analysis=effective_dispatch,
        since_hours=effective_hours,
    )


@app.get("/api/v1/memory/dream/proposals")
async def list_dream_proposals(
    limit: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    """List copy-on-write overnight Dream improvement proposals."""
    stmt = (
        select(BlackboardEntryModel)
        .where(BlackboardEntryModel.entry_type == "dream_proposal")
        .order_by(desc(BlackboardEntryModel.created_at))
        .limit(limit)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(row.id),
            "workflow_id": row.workflow_id,
            "content": row.content,
            "metadata": row.metadata_ or {},
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@app.get("/api/v1/memory/index/{agent_id}")
async def get_memory_index(
    agent_id: str,
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Return an agent's curated compact Memory Index and state counts."""
    from app.dreaming import get_agent_memory_index

    return await get_agent_memory_index(session, agent_id)


@app.get("/api/v1/memory/quarantine")
async def list_quarantined_memories(
    agent_id: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_db),
) -> List[Dict[str, Any]]:
    """List quarantined web-extracted memories awaiting Dreaming or operator review."""
    stmt = (
        select(AgentMemoryModel)
        .where(AgentMemoryModel.memory_type == "quarantined_web")
        .order_by(desc(AgentMemoryModel.created_at))
        .limit(limit)
    )
    if agent_id:
        stmt = stmt.where(AgentMemoryModel.agent_id == agent_id)
    rows = (await session.execute(stmt)).scalars().all()
    return [
        {
            "id": str(row.id),
            "agent_id": row.agent_id,
            "memory_type": row.memory_type,
            "content": row.content,
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


@app.post("/api/v1/memory/quarantine/{memory_id}/promote")
async def promote_or_dismiss_quarantined_memory(
    memory_id: uuid.UUID,
    request: Request,
    action: str = Query(default="promote"),
    session: AsyncSession = Depends(get_db),
) -> Dict[str, Any]:
    """Promote a quarantined memory to active 'semantic' memory or dismiss as 'rejected_injection'."""
    body: Dict[str, Any] = {}
    try:
        raw_body = await request.body()
        if raw_body:
            body = json.loads(raw_body)
    except Exception:
        body = {}

    effective_action = str(body.get("action", action) or "promote").strip().lower()
    if effective_action not in ("promote", "dismiss"):
        raise HTTPException(
            status_code=400, detail="action must be 'promote' or 'dismiss'"
        )

    mem = await session.get(AgentMemoryModel, memory_id)
    if not mem:
        raise HTTPException(status_code=404, detail="Quarantined memory not found.")

    mem.memory_type = "semantic" if effective_action == "promote" else "rejected_injection"
    await session.commit()
    await session.refresh(mem)
    return {
        "id": str(mem.id),
        "agent_id": mem.agent_id,
        "memory_type": mem.memory_type,
        "content": mem.content,
        "action": effective_action,
    }


@app.websocket("/ws/blackboard")
async def websocket_blackboard_endpoint(websocket: WebSocket) -> None:
    await ws_manager.connect(websocket)
    try:
        await websocket.send_text(
            json.dumps(
                {
                    "event": "ws.connected",
                    "channel": REDIS_EVENTS_CHANNEL,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
        )
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text(
                    json.dumps({"event": "ws.pong"})
                )
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
    except Exception:
        ws_manager.disconnect(websocket)
