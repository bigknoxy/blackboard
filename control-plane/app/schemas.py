import uuid
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional, Union
from pydantic import BaseModel, ConfigDict, Field


# --- Agent Schemas ---
class InferenceConfig(BaseModel):
    provider: Literal["ollama", "nvidia_nim", "openai"] = "ollama"
    model_name: str = "qwen2.5-coder:14b"
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    timeout_seconds: Optional[float] = None
    slow_threshold_seconds: Optional[float] = None
    nim_model_name: Optional[str] = None
    fallback_endpoints: List[Dict[str, Any]] = Field(default_factory=list)


class AgentCreate(BaseModel):
    id: str = Field(..., min_length=1, max_length=128)
    name: str
    role: str
    system_prompt: str
    inference_config: InferenceConfig = Field(default_factory=InferenceConfig)
    allowed_tools: List[str] = Field(default_factory=list)
    subscribed_events: List[str] = Field(default_factory=list)


class AgentUpdate(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    system_prompt: Optional[str] = None
    inference_config: Optional[InferenceConfig] = None
    allowed_tools: Optional[List[str]] = None
    subscribed_events: Optional[List[str]] = None


class AgentResponse(AgentCreate):
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Agent Memory Schemas ---
class MemoryCreate(BaseModel):
    memory_type: Literal["episodic", "semantic", "reflection"] = "episodic"
    content: str
    embedding: Optional[List[float]] = None


class MemorySearchRequest(BaseModel):
    query: str
    top_k: int = Field(default=3, ge=1, le=20)
    memory_type: Optional[Literal["episodic", "semantic", "reflection"]] = None


class MemoryResponse(BaseModel):
    id: uuid.UUID
    agent_id: str
    memory_type: str
    content: str
    similarity: Optional[float] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- MCP Tool Schemas ---
class MCPToolCreate(BaseModel):
    id: str
    name: str
    description: str
    server_name: str = "builtin"
    transport: Literal["stdio", "sse", "http", "builtin"] = "builtin"
    endpoint_config: Dict[str, Any] = Field(default_factory=dict)
    input_schema: Dict[str, Any] = Field(default_factory=dict)
    consumes_type: Optional[str] = None
    produces_type: Optional[str] = None
    requires_approval: bool = False


class MCPToolUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    server_name: Optional[str] = None
    transport: Optional[Literal["stdio", "sse", "http", "builtin"]] = None
    endpoint_config: Optional[Dict[str, Any]] = None
    input_schema: Optional[Dict[str, Any]] = None
    consumes_type: Optional[str] = None
    produces_type: Optional[str] = None
    requires_approval: Optional[bool] = None


class MCPToolResponse(MCPToolCreate):
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ToolInvokeRequest(BaseModel):
    agent_id: str
    workflow_id: str
    task_id: str
    tool_id: str
    arguments: Dict[str, Any] = Field(default_factory=dict)
    bypass_approval: bool = False


class ToolInvokeResponse(BaseModel):
    status: Literal["EXECUTED", "AWAITING_APPROVAL", "DENIED", "ERROR"]
    result: Optional[Any] = None
    hitl_ticket_id: Optional[uuid.UUID] = None
    message: Optional[str] = None


# --- Blackboard Schemas ---
EntryTypeLiteral = Literal[
    "hypothesis",
    "critique",
    "spec",
    "code",
    "test_result",
    "steering",
    "summary",
    "research",
]


class BlackboardEntryCreate(BaseModel):
    workflow_id: str
    task_id: str
    agent_id: str
    entry_type: EntryTypeLiteral
    content: str
    metadata: Dict[str, Any] = Field(default_factory=dict)


class BlackboardEntryResponse(BaseModel):
    id: uuid.UUID
    workflow_id: str
    task_id: str
    agent_id: str
    entry_type: str
    content: str
    metadata: Dict[str, Any] = Field(default_factory=dict, alias="metadata_")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class SteeringCreate(BaseModel):
    workflow_id: str
    task_id: str = "operator-steering"
    agent_id: str = "operator"
    content: str
    target_agent_id: Optional[str] = None


# --- Blackboard DAG & Lineage Schemas ---
NodeStatusLiteral = Literal["active", "superseded", "falsified"]
EdgeRelationLiteral = Literal[
    "implements", "critiques", "revises", "verifies", "steers", "summarizes"
]


class BlackboardNodeCreate(BaseModel):
    workflow_id: str
    task_id: Optional[str] = None
    author_agent_id: str
    node_type: EntryTypeLiteral
    status: NodeStatusLiteral = "active"
    payload: Dict[str, Any] = Field(default_factory=dict)
    parent_node_id: Optional[uuid.UUID] = None
    relation_type: EdgeRelationLiteral = "implements"


class BlackboardEdgeCreate(BaseModel):
    source_id: uuid.UUID
    target_id: uuid.UUID
    relation_type: EdgeRelationLiteral = "implements"


class BlackboardNodeResponse(BaseModel):
    id: uuid.UUID
    workflow_id: str
    task_id: Optional[str] = None
    author_agent_id: str
    node_type: str
    status: str
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class BlackboardEdgeResponse(BaseModel):
    source_id: uuid.UUID
    target_id: uuid.UUID
    relation_type: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True, populate_by_name=True)


class BlackboardGraphResponse(BaseModel):
    workflow_id: str
    nodes: List[BlackboardNodeResponse]
    edges: List[BlackboardEdgeResponse]
    active_lineage: List[BlackboardNodeResponse] = Field(default_factory=list)


class ToolChainResponse(BaseModel):
    source_type: str
    target_type: str
    tool_chain: Optional[List[str]] = None
    resolved: bool



# --- Workflow & BPMN Schemas ---
class WorkflowNode(BaseModel):
    id: str
    name: str
    type: Literal[
        "StartEvent",
        "EndEvent",
        "ServiceTask",
        "VerificationTask",
        "CallActivity",
        "ClarificationTask",
        "ToolRegistrationTask",
        "DecisionTask",
        "PreflightTask",
        "ParallelGateway",
        "ExclusiveGateway",
        "UserTask",
    ]
    agent_id: Optional[str] = None
    entry_type: Optional[EntryTypeLiteral] = "spec"
    prompt_template: Optional[str] = None
    condition_expression: Optional[str] = None
    verify_command: Optional[str] = None
    verify_mode: Optional[str] = None
    max_iterations: Optional[int] = 3
    workflow_id: Optional[str] = None
    questions: List[Union[str, Dict[str, str]]] = Field(default_factory=list)
    input_mapping: Dict[str, str] = Field(default_factory=dict)
    output_mapping: Dict[str, str] = Field(default_factory=dict)
    approval_node_id: Optional[str] = None
    capability_tags: List[str] = Field(default_factory=list)
    required_tools: List[str] = Field(default_factory=list)
    input_contract: Dict[str, Any] = Field(default_factory=dict)
    output_contract: Dict[str, Any] = Field(default_factory=dict)


class WorkflowEdge(BaseModel):
    id: str
    source: str
    target: str
    condition: Optional[str] = None


class WorkflowStateGraph(BaseModel):
    nodes: List[WorkflowNode] = Field(default_factory=list)
    edges: List[WorkflowEdge] = Field(default_factory=list)
    capability_tags: List[str] = Field(default_factory=list)
    required_tools: List[str] = Field(default_factory=list)
    input_contract: Dict[str, Any] = Field(default_factory=dict)
    output_contract: Dict[str, Any] = Field(default_factory=dict)


class WorkflowCreate(BaseModel):
    id: str
    name: str
    description: str = ""
    state_graph: Optional[WorkflowStateGraph] = None
    yaml_source: Optional[str] = None
    bpmn_xml: Optional[str] = None
    capability_tags: List[str] = Field(default_factory=list)
    required_tools: List[str] = Field(default_factory=list)
    input_contract: Dict[str, Any] = Field(default_factory=dict)
    output_contract: Dict[str, Any] = Field(default_factory=dict)


class WorkflowUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    state_graph: Optional[WorkflowStateGraph] = None
    yaml_source: Optional[str] = None
    bpmn_xml: Optional[str] = None
    capability_tags: Optional[List[str]] = None
    required_tools: Optional[List[str]] = None
    input_contract: Optional[Dict[str, Any]] = None
    output_contract: Optional[Dict[str, Any]] = None


class WorkflowResponse(BaseModel):
    id: str
    name: str
    description: str
    state_graph: Dict[str, Any]
    yaml_source: Optional[str] = None
    bpmn_xml: Optional[str] = None
    capability_tags: List[str] = Field(default_factory=list)
    required_tools: List[str] = Field(default_factory=list)
    input_contract: Dict[str, Any] = Field(default_factory=dict)
    output_contract: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WorkflowPreflightRequest(BaseModel):
    workflow_id: str = Field(..., min_length=1, max_length=128)
    required_capabilities: List[str] = Field(default_factory=list)


class PreflightResult(BaseModel):
    workflow_id: str
    workflow_exists: bool
    ready: bool
    missing_tools: List[str] = Field(default_factory=list)
    rbac_gaps: List[Dict[str, Any]] = Field(default_factory=list)
    missing_agents: List[str] = Field(default_factory=list)
    tool_chain_valid: bool
    missing_capabilities: List[str] = Field(default_factory=list)
    tool_chain: Optional[List[str]] = None


WorkflowPreflightResponse = PreflightResult


class WorkflowTriggerRequest(BaseModel):
    initial_prompt: str
    context: Dict[str, Any] = Field(default_factory=dict)


class WorkflowRunResponse(BaseModel):
    id: uuid.UUID
    workflow_id: str
    status: str
    current_nodes: List[str]
    completed_nodes: List[str]
    context: Dict[str, Any]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WorkflowClarificationRequest(BaseModel):
    answers: Union[Dict[str, str], List[str]]
    reviewer_id: Optional[str] = None


class DispatchRequest(BaseModel):
    goal: str = Field(..., min_length=1)
    context: Dict[str, Any] = Field(default_factory=dict)
    allow_clarification: bool = True
    allow_auto_build: bool = True


class DispatchResponse(BaseModel):
    run_id: uuid.UUID
    workflow_id: str = "master_dispatch_pipeline"
    status: str
    action_taken: str
    target_workflow_id: Optional[str] = None
    child_run_id: Optional[str] = None
    decision: Optional[Dict[str, Any]] = None
    preflight: Optional[Dict[str, Any]] = None
    clarification_questions: List[Dict[str, str]] = Field(default_factory=list)


# --- HITL Ticket Schemas ---
class HITLDecisionRequest(BaseModel):
    decision: Literal["APPROVED", "REJECTED"]
    reviewer_comment: Optional[str] = None
    reviewer_id: Optional[str] = None
    auto_approve_policy: Optional[Literal["tool", "command_pattern", "workflow_node"]] = None
    pattern: Optional[str] = None


class ApprovalPolicyCreate(BaseModel):
    policy_type: Literal["tool", "command_pattern", "workflow_node"]
    tool_id: Optional[str] = None
    agent_id: Optional[str] = None
    workflow_id: Optional[str] = None
    node_id: Optional[str] = None
    pattern: Optional[str] = None
    enabled: bool = True
    created_by: str = "operator"


class ApprovalPolicyUpdate(BaseModel):
    enabled: Optional[bool] = None
    pattern: Optional[str] = None


class ApprovalPolicyResponse(BaseModel):
    id: uuid.UUID
    policy_type: str
    tool_id: Optional[str] = None
    agent_id: Optional[str] = None
    workflow_id: Optional[str] = None
    node_id: Optional[str] = None
    pattern: Optional[str] = None
    enabled: bool
    created_by: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)



class HITLTicketResponse(BaseModel):
    id: uuid.UUID
    workflow_id: str
    task_id: str
    agent_id: str
    gate_type: str
    tool_id: Optional[str] = None
    tool_arguments: Dict[str, Any]
    status: str
    reviewer_comment: Optional[str] = None
    reviewer_id: Optional[str] = None
    execution_result: Optional[Dict[str, Any]] = None
    created_at: datetime
    resolved_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


# --- Concierge Chat Schemas ---
class ConciergeChatRequest(BaseModel):
    message: str
    workflow_id: Optional[str] = None
    history: List[Dict[str, str]] = Field(default_factory=list)
    origin_channel: Optional[str] = "cockpit"
    origin_chat_id: Optional[str] = None


class ConciergeChatResponse(BaseModel):
    reply: str
    tool_calls_executed: List[Dict[str, Any]] = Field(default_factory=list)
    state_snapshot: Dict[str, Any] = Field(default_factory=dict)


# --- Multi-Tier LLM Router & NVIDIA NIM Config Schemas ---
class LLMRouterConfigRequest(BaseModel):
    nvidia_nim_api_key: Optional[str] = None
    default_nim_model: Optional[str] = None
    nim_max_rpm: Optional[int] = Field(default=None, ge=1, le=600)
    prefer_local: Optional[bool] = None
    clear_cooldowns: bool = False
    decision_model_enabled: Optional[bool] = None
    legacy_rules_enabled: Optional[bool] = None
    decision_model_provider: Optional[str] = None
    gemini_api_key: Optional[str] = None
    gemini_decision_model: Optional[str] = None
    ollama_classifier_model: Optional[str] = None


# --- External Chat Bridge Schemas (Telegram / Discord / Webhook) ---
class ChannelConfigRequest(BaseModel):
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    telegram_enabled: Optional[bool] = None
    discord_webhook_url: Optional[str] = None
    discord_enabled: Optional[bool] = None
    cockpit_url: Optional[str] = None


class ChannelIncomingMessage(BaseModel):
    channel: Literal["telegram", "discord", "webhook", "easy_chat"]
    user_id: Optional[str] = None
    sender_name: Optional[str] = None
    message: str
    workflow_id: Optional[str] = None


# --- Backlog & Ideas Schemas ---
class BacklogItemCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=255)
    description: str = Field(default="")
    category: Literal[
        "feature", "workflow", "agent", "tool", "improvement", "bug", "research"
    ] = "feature"
    priority: Literal["P0", "P1", "P2", "P3"] = "P1"
    status: Literal[
        "idea", "triaged", "ready", "in_progress", "completed", "tabled"
    ] = "idea"
    tags: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class BacklogItemUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    category: Optional[
        Literal["feature", "workflow", "agent", "tool", "improvement", "bug", "research"]
    ] = None
    priority: Optional[Literal["P0", "P1", "P2", "P3"]] = None
    status: Optional[
        Literal["idea", "triaged", "ready", "in_progress", "completed", "tabled"]
    ] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None


class BacklogItemResponse(BaseModel):
    id: uuid.UUID
    key: str
    title: str
    description: str
    category: str
    priority: str
    status: str
    tags: List[str]
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


# --- Autonomous Optimizer Schemas ---
class OptimizerEvaluateRequest(BaseModel):
    agent_id: str
    candidate: Dict[str, Any]


class OptimizerEvaluateResponse(BaseModel):
    agent_id: str
    status: str
    promoted: bool
    baseline_fitness: float
    candidate_fitness: float
    hypothesis: str
    metrics: Dict[str, Any]


class OptimizerRollbackRequest(BaseModel):
    force: bool = False
    regression_threshold: float = 0.05


class OptimizerRollbackResponse(BaseModel):
    agent_id: str
    action_taken: str  # ROLLED_BACK | NO_ACTION_REQUIRED
    restored_revision_number: Optional[int] = None
    system_prompt: Optional[str] = None
    reason: str


class AgentRevisionResponse(BaseModel):
    id: uuid.UUID
    agent_id: str
    revision_number: int
    system_prompt: str
    allowed_tools: List[str]
    inference_config: Dict[str, Any]
    fitness_score: Optional[float] = None
    mutation_reason: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class OptimizationRunResponse(BaseModel):
    id: uuid.UUID
    agent_id: str
    status: str
    baseline_fitness: float
    candidate_fitness: Optional[float] = None
    hypothesis: str
    candidate_prompt: Optional[str] = None
    candidate_tools: List[str]
    metrics_telemetry: Dict[str, Any]
    created_at: datetime
    completed_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


