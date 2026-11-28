import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from defusedxml import ElementTree as DefusedET
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
import yaml

from app.database import get_redis
from app.mcp_gateway import mcp_gateway
from app.web_grounding import sanitize_and_ground_links, verify_deliverable_links
from app.models import (
    AgentModel,
    BlackboardEntryModel,
    HITLTicketModel,
    MCPToolModel,
    WorkflowModel,
    WorkflowRunModel,
)

logger = logging.getLogger("blackboard.workflow_engine")

REDIS_TASK_STREAM = os.getenv("REDIS_TASK_STREAM", "stream:tasks")
REDIS_EVENTS_CHANNEL = os.getenv(
    "REDIS_EVENTS_CHANNEL", "channel:blackboard:events"
)
BLACKBOARD_PRUNE_THRESHOLD = int(
    os.getenv("BLACKBOARD_PRUNE_THRESHOLD", "15")
)
BLACKBOARD_SUMMARY_KEEP_RECENT = int(
    os.getenv("BLACKBOARD_SUMMARY_KEEP_RECENT", "5")
)

BPMN_NS = "http://www.omg.org/spec/BPMN/20100524/MODEL"
BPMNDI_NS = "http://www.omg.org/spec/BPMN/20100524/DI"
DC_NS = "http://www.omg.org/spec/DD/20100524/DC"
DI_NS = "http://www.omg.org/spec/DD/20100524/DI"
BB_NS = "http://blackboard.local/schema/bpmn"

WORKFLOW_CONTRACT_FIELDS = (
    "capability_tags",
    "required_tools",
    "input_contract",
    "output_contract",
)

MAX_WORKFLOW_DISPATCH_DEPTH = 1
MAX_CLARIFICATION_QUESTIONS = 3
MAX_CLARIFICATION_ROUNDS = 1


class WorkflowDispatchError(RuntimeError):
    """Base error for deterministic workflow dispatch failures."""

    code = "WORKFLOW_DISPATCH_ERROR"


class WorkflowDispatchDepthExceeded(WorkflowDispatchError):
    """Raised when a workflow attempts to dispatch beyond the hard depth limit."""

    code = "WORKFLOW_DISPATCH_DEPTH_EXCEEDED"

    def __init__(
        self,
        attempted_depth: int,
        max_depth: int = MAX_WORKFLOW_DISPATCH_DEPTH,
    ) -> None:
        self.attempted_depth = attempted_depth
        self.max_depth = max_depth
        super().__init__(
            f"Workflow dispatch depth {attempted_depth} exceeds the hard limit "
            f"of {max_depth}."
        )


RecursionGuardViolation = WorkflowDispatchDepthExceeded


class ClarificationStateError(RuntimeError):
    """Raised when a clarification request violates its bounded state contract."""


class ToolRegistrationError(RuntimeError):
    """Raised when deterministic tool registration input is invalid."""


class WorkflowEngine:
    """
    Bi-directional YAML/JSON <-> BPMN 2.0 XML State Machine & Orchestrator.
    Supports:
    - ServiceTask (Autonomous Agent Task)
    - VerificationTask (Deterministic Validation Gate)
    - CallActivity (Bounded Child Workflow Dispatch)
    - ClarificationTask (Single-Round Operator Clarification)
    - ToolRegistrationTask (Post-HITL Tool Registry Write)
    - ParallelGateway (Concurrent Fan-out / Fan-in)
    - ExclusiveGateway (Conditional Branching)
    - UserTask (Human-in-the-Loop Gate)
    - Automated Blackboard Debate Pruning / Bounded Context Builder (Falsifier 3)
    - Zombie Task Lease Recovery (Falsifier 5)
    """

    @staticmethod
    def parse_yaml_to_graph(yaml_text: str) -> Dict[str, Any]:
        data = yaml.safe_load(yaml_text) or {}
        nodes = data.get("nodes", [])
        edges = data.get("edges", [])
        return {
            "id": data.get("id", "custom_workflow"),
            "name": data.get("name", "Custom Workflow"),
            "description": data.get("description", ""),
            "nodes": nodes,
            "edges": edges,
            "capability_tags": list(data.get("capability_tags") or []),
            "required_tools": list(data.get("required_tools") or []),
            "input_contract": dict(data.get("input_contract") or {}),
            "output_contract": dict(data.get("output_contract") or {}),
        }

    @staticmethod
    def normalize_state_graph(source: Dict[str, Any]) -> Dict[str, Any]:
        normalized = {
            "nodes": list(source.get("nodes") or []),
            "edges": list(source.get("edges") or []),
        }
        for field in WORKFLOW_CONTRACT_FIELDS:
            if field in source:
                normalized[field] = source[field]
        return normalized

    @staticmethod
    def graph_to_yaml(
        workflow_id: str,
        name: str,
        description: str,
        state_graph: Dict[str, Any],
    ) -> str:
        payload = {
            "id": workflow_id,
            "name": name,
            "description": description,
            "nodes": state_graph.get("nodes", []),
            "edges": state_graph.get("edges", []),
        }
        for field in WORKFLOW_CONTRACT_FIELDS:
            if field in state_graph:
                payload[field] = state_graph[field]
        return yaml.safe_dump(payload, sort_keys=False)

    @staticmethod
    def ensure_lifecycle_events(state_graph: Dict[str, Any]) -> Dict[str, Any]:
        """
        Guarantee every non-empty workflow graph has StartEvent and EndEvent
        nodes and no dangling terminal nodes, so WorkflowEngine always emits
        Blackboard summaries and channel-agnostic `workflow.completed` pings.
        """
        normalized = WorkflowEngine.normalize_state_graph(state_graph)
        nodes = [dict(n) for n in normalized["nodes"]]
        edges = [dict(e) for e in normalized["edges"]]
        if not nodes:
            normalized["nodes"] = nodes
            normalized["edges"] = edges
            return normalized

        incoming = {n["id"]: 0 for n in nodes if "id" in n}
        outgoing = {n["id"]: 0 for n in nodes if "id" in n}
        for idx, e in enumerate(edges):
            src, tgt = e.get("source"), e.get("target")
            if not e.get("id"):
                e["id"] = f"flow_{src}_{tgt}_{idx}"
            if src in outgoing:
                outgoing[src] += 1
            if tgt in incoming:
                incoming[tgt] += 1

        start_nodes = [n for n in nodes if n.get("type") == "StartEvent"]
        if not start_nodes:
            start_id = "start_event"
            nodes.insert(0, {"id": start_id, "type": "StartEvent", "name": "Start"})
            entry_targets = [nid for nid, deg in incoming.items() if deg == 0]
            if not entry_targets and len(nodes) > 1:
                entry_targets = [nodes[1]["id"]]
            for tgt in entry_targets:
                edges.append({"id": f"flow_{start_id}_{tgt}", "source": start_id, "target": tgt})
                outgoing[start_id] = outgoing.get(start_id, 0) + 1
                incoming[tgt] = incoming.get(tgt, 0) + 1

        end_nodes = [n for n in nodes if n.get("type") == "EndEvent"]
        if not end_nodes:
            end_id = "end_event"
            nodes.append({"id": end_id, "type": "EndEvent", "name": "End"})
        else:
            end_id = end_nodes[0]["id"]

        # Wire any dangling non-EndEvent terminal nodes to EndEvent
        for n in nodes:
            nid = n.get("id")
            if not nid or n.get("type") == "EndEvent":
                continue
            if outgoing.get(nid, 0) == 0:
                edges.append({"id": f"flow_{nid}_{end_id}", "source": nid, "target": end_id})
                outgoing[nid] = 1

        normalized["nodes"] = nodes
        normalized["edges"] = edges
        return normalized

    async def upsert_workflow_from_yaml(
        self,
        session: AsyncSession,
        workflow_id: str,
        name: str,
        description: str,
        yaml_content: str,
        source: str = "workflow_activator",
    ) -> WorkflowModel:
        """
        Normalize lifecycle events, regenerate BPMN/YAML, persist WorkflowModel,
        and publish a `workflow.created` / `workflow.updated` Blackboard event.
        """
        parsed_g = self.parse_yaml_to_graph(yaml_content)
        normalized_g = self.ensure_lifecycle_events(parsed_g)
        canonical_yaml = self.graph_to_yaml(workflow_id, name, description, normalized_g)
        bpmn_x = self.graph_to_bpmn_xml(workflow_id, name, normalized_g)

        existing_wf = await session.get(WorkflowModel, workflow_id)
        is_update = existing_wf is not None
        if existing_wf:
            existing_wf.name = name or existing_wf.name
            existing_wf.description = description or existing_wf.description
            existing_wf.state_graph = normalized_g
            existing_wf.yaml_source = canonical_yaml
            existing_wf.bpmn_xml = bpmn_x
            wf = existing_wf
        else:
            wf = WorkflowModel(
                id=workflow_id,
                name=name or workflow_id,
                description=description or "Architect-generated workflow",
                state_graph=normalized_g,
                yaml_source=canonical_yaml,
                bpmn_xml=bpmn_x,
            )
            session.add(wf)

        await session.commit()
        await session.refresh(wf)
        await self._publish_event(
            {
                "event": "workflow.updated" if is_update else "workflow.created",
                "workflow_id": wf.id,
                "name": wf.name,
                "source": source,
            }
        )
        return wf

    async def preflight_check_workflow(
        self,
        session: AsyncSession,
        workflow_id: str,
        required_capabilities: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Validate a workflow's registry contracts without invoking an LLM."""
        workflow = await session.get(WorkflowModel, workflow_id)
        if workflow is None:
            return {
                "workflow_id": workflow_id,
                "workflow_exists": False,
                "ready": False,
                "missing_tools": [],
                "rbac_gaps": [],
                "missing_agents": [],
                "tool_chain_valid": False,
                "missing_capabilities": list(required_capabilities or []),
                "tool_chain": None,
            }

        state_graph = workflow.state_graph or {}
        nodes = state_graph.get("nodes") or []

        def string_list(value: Any) -> List[str]:
            if not isinstance(value, list):
                return []
            return [str(item).strip() for item in value if str(item).strip()]

        workflow_required_tools = string_list(state_graph.get("required_tools"))
        node_requirements: List[Tuple[str, str, List[str]]] = []
        required_tool_ids = set(workflow_required_tools)
        agent_ids = set()
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if node.get("type") not in ("ServiceTask", "VerificationTask"):
                continue
            node_id = str(node.get("id") or "").strip()
            agent_id = str(node.get("agent_id") or "").strip() or "<unspecified>"
            node_tools = string_list(node.get("required_tools"))
            required_tool_ids.update(node_tools)
            agent_ids.add(agent_id)
            node_requirements.append((node_id, agent_id, node_tools))

        tool_ids = sorted(required_tool_ids)
        tool_result = await session.execute(select(MCPToolModel))
        tools = list(tool_result.scalars().all())
        existing_tool_ids = {tool.id for tool in tools}
        missing_tools = sorted(set(tool_ids) - existing_tool_ids)

        agents = []
        if agent_ids:
            agent_result = await session.execute(
                select(AgentModel).where(AgentModel.id.in_(sorted(agent_ids)))
            )
            agents = list(agent_result.scalars().all())
        agents_by_id = {agent.id: agent for agent in agents}
        missing_agents = sorted(agent_ids - set(agents_by_id))

        rbac_gaps: List[Dict[str, Any]] = []
        for node_id, agent_id, node_tools in node_requirements:
            agent = agents_by_id.get(agent_id)
            if agent is None:
                continue
            allowed_tools = set(agent.allowed_tools or [])
            for tool_id in node_tools:
                if tool_id not in allowed_tools:
                    rbac_gaps.append(
                        {
                            "agent_id": agent_id,
                            "node_id": node_id,
                            "tool_id": tool_id,
                        }
                    )

        workflow_capabilities = {
            capability.casefold()
            for capability in string_list(state_graph.get("capability_tags"))
        }
        missing_capabilities = [
            capability
            for capability in (required_capabilities or [])
            if capability.strip().casefold() not in workflow_capabilities
        ]

        def contract_type(
            contract: Dict[str, Any],
            keys: Tuple[str, ...],
        ) -> Optional[str]:
            for key in keys:
                value = contract.get(key)
                if value:
                    return str(value).strip()
            return None

        input_contract = state_graph.get("input_contract") or {}
        output_contract = state_graph.get("output_contract") or {}
        source_type = (
            contract_type(input_contract, ("source_type",))
            if isinstance(input_contract, dict)
            else None
        )
        target_type = (
            contract_type(output_contract, ("target_type",))
            if isinstance(output_contract, dict)
            else None
        )
        tool_chain: Optional[List[str]] = None
        if source_type and target_type:
            catalog = [
                {
                    "id": tool.id,
                    "consumes_type": tool.consumes_type,
                    "produces_type": tool.produces_type,
                }
                for tool in sorted(tools, key=lambda item: item.id)
            ]
            tool_chain = mcp_gateway.resolve_tool_chain(
                source_type,
                target_type,
                catalog,
            )
            tool_chain_valid = tool_chain is not None
        else:
            tool_chain_valid = not (source_type or target_type)

        ready = (
            not missing_tools
            and not rbac_gaps
            and not missing_agents
            and not missing_capabilities
            and tool_chain_valid
        )
        return {
            "workflow_id": workflow_id,
            "workflow_exists": True,
            "ready": ready,
            "missing_tools": missing_tools,
            "rbac_gaps": rbac_gaps,
            "missing_agents": missing_agents,
            "tool_chain_valid": tool_chain_valid,
            "missing_capabilities": missing_capabilities,
            "tool_chain": tool_chain,
        }

    @staticmethod
    def graph_to_bpmn_xml(
        workflow_id: str, name: str, state_graph: Dict[str, Any]
    ) -> str:
        """
        Convert a JSON state graph into standard BPMN 2.0 XML with full
        BPMNDI diagram coordinates so `bpmn-js` renders it cleanly.
        """
        nodes = state_graph.get("nodes", [])
        edges = state_graph.get("edges", [])
        contract_attrs = ""
        for xml_name, field in (
            ("capabilityTags", "capability_tags"),
            ("requiredTools", "required_tools"),
            ("inputContract", "input_contract"),
            ("outputContract", "output_contract"),
        ):
            value = state_graph.get(field)
            if value:
                contract_attrs += (
                    f' bb:{xml_name}="{_xml_escape(json.dumps(value, sort_keys=True))}"'
                )

        tag_map = {
            "StartEvent": "bpmn:startEvent",
            "EndEvent": "bpmn:endEvent",
            "ServiceTask": "bpmn:serviceTask",
            "VerificationTask": "bpmn:serviceTask",
            "CallActivity": "bpmn:callActivity",
            "ClarificationTask": "bpmn:userTask",
            "ToolRegistrationTask": "bpmn:serviceTask",
            "DecisionTask": "bpmn:serviceTask",
            "PreflightTask": "bpmn:serviceTask",
            "UserTask": "bpmn:userTask",
            "ParallelGateway": "bpmn:parallelGateway",
            "ExclusiveGateway": "bpmn:exclusiveGateway",
        }

        lines = [
            '<?xml version="1.0" encoding="UTF-8"?>',
            f'<bpmn:definitions xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"',
            f'  xmlns:bpmn="{BPMN_NS}"',
            f'  xmlns:bpmndi="{BPMNDI_NS}"',
            f'  xmlns:dc="{DC_NS}"',
            f'  xmlns:di="{DI_NS}"',
            f'  xmlns:bb="{BB_NS}"',
            f'  id="Definitions_{workflow_id}"',
            f'  targetNamespace="http://blackboard.local/bpmn">',
            f'  <bpmn:process id="Process_{workflow_id}" name="{_xml_escape(name)}" isExecutable="true"{contract_attrs}>',
        ]

        for node in nodes:
            nid = node["id"]
            nname = _xml_escape(node.get("name", nid))
            ntype = node.get("type", "ServiceTask")
            bpmn_tag = tag_map.get(ntype, "bpmn:serviceTask")
            agent_attr = (
                f' bb:agentId="{_xml_escape(node["agent_id"])}"'
                if node.get("agent_id")
                else ""
            )
            entry_attr = (
                f' bb:entryType="{_xml_escape(node["entry_type"])}"'
                if node.get("entry_type")
                else ""
            )
            prompt_attr = (
                f' bb:promptTemplate="{_xml_escape(node["prompt_template"])}"'
                if node.get("prompt_template")
                else ""
            )
            node_type_attr = ""
            if ntype in (
                "VerificationTask",
                "ClarificationTask",
                "ToolRegistrationTask",
                "DecisionTask",
                "PreflightTask",
            ):
                node_type_attr = f' bb:nodeType="{ntype}"'
            call_attr = ""
            if ntype == "CallActivity":
                called_workflow_id = str(
                    node.get("workflow_id")
                    or node.get("called_workflow_id")
                    or node.get("target_workflow_id")
                    or ""
                ).strip()
                if called_workflow_id:
                    call_attr = (
                        f' calledElement="{_xml_escape(called_workflow_id)}"'
                        f' bb:workflowId="{_xml_escape(called_workflow_id)}"'
                    )
            node_contract_attrs = ""
            for xml_name, field in (
                ("capabilityTags", "capability_tags"),
                ("requiredTools", "required_tools"),
                ("inputContract", "input_contract"),
                ("outputContract", "output_contract"),
            ):
                value = node.get(field)
                if value:
                    node_contract_attrs += (
                        f' bb:{xml_name}="{_xml_escape(json.dumps(value, sort_keys=True))}"'
                    )

            for xml_name, field in (
                ("questions", "questions"),
                ("inputMapping", "input_mapping"),
                ("outputMapping", "output_mapping"),
            ):
                value = node.get(field)
                if value:
                    node_contract_attrs += (
                        f' bb:{xml_name}="'
                        f'{_xml_escape(json.dumps(value, sort_keys=True))}"'
                    )

            incoming = [e["id"] for e in edges if e.get("target") == nid]
            outgoing = [e["id"] for e in edges if e.get("source") == nid]

            lines.append(
                f'    <{bpmn_tag} id="{nid}" name="{nname}"{node_type_attr}'
                f'{call_attr}{agent_attr}{entry_attr}{prompt_attr}'
                f'{node_contract_attrs}>'
            )
            for inc in incoming:
                lines.append(f"      <bpmn:incoming>{inc}</bpmn:incoming>")
            for out in outgoing:
                lines.append(f"      <bpmn:outgoing>{out}</bpmn:outgoing>")
            lines.append(f"    </{bpmn_tag}>")

        for edge in edges:
            eid = edge["id"]
            src = edge["source"]
            tgt = edge["target"]
            cond = edge.get("condition")
            if cond:
                lines.append(
                    f'    <bpmn:sequenceFlow id="{eid}" name="{_xml_escape(cond)}" sourceRef="{src}" targetRef="{tgt}">'
                )
                lines.append(
                    f'      <bpmn:conditionExpression xsi:type="bpmn:tFormalExpression">{_xml_escape(cond)}</bpmn:conditionExpression>'
                )
                lines.append("    </bpmn:sequenceFlow>")
            else:
                lines.append(
                    f'    <bpmn:sequenceFlow id="{eid}" sourceRef="{src}" targetRef="{tgt}" />'
                )

        lines.append("  </bpmn:process>")

        # Generate visual diagram coordinates for bpmn-js
        lines.append(f'  <bpmndi:BPMNDiagram id="BPMNDiagram_{workflow_id}">')
        lines.append(
            f'    <bpmndi:BPMNPlane id="BPMNPlane_{workflow_id}" bpmnElement="Process_{workflow_id}">'
        )

        coords: Dict[str, Tuple[int, int, int, int]] = {}
        x_cursor = 140
        y_center = 200
        for node in nodes:
            nid = node["id"]
            ntype = node.get("type", "ServiceTask")
            if ntype in ("StartEvent", "EndEvent"):
                w, h = 36, 36
                y = y_center + 22
            elif ntype in ("ParallelGateway", "ExclusiveGateway"):
                w, h = 50, 50
                y = y_center + 15
            else:
                w, h = 130, 80
                y = y_center
            coords[nid] = (x_cursor, y, w, h)
            lines.append(
                f'      <bpmndi:BPMNShape id="{nid}_di" bpmnElement="{nid}">'
            )
            lines.append(
                f'        <dc:Bounds x="{x_cursor}" y="{y}" width="{w}" height="{h}" />'
            )
            lines.append("      </bpmndi:BPMNShape>")
            x_cursor += w + 90

        for edge in edges:
            eid = edge["id"]
            src_box = coords.get(edge["source"], (140, 200, 100, 80))
            tgt_box = coords.get(edge["target"], (300, 200, 100, 80))
            sx = src_box[0] + src_box[2]
            sy = src_box[1] + src_box[3] // 2
            tx = tgt_box[0]
            ty = tgt_box[1] + tgt_box[3] // 2
            lines.append(
                f'      <bpmndi:BPMNEdge id="{eid}_di" bpmnElement="{eid}">'
            )
            lines.append(f'        <di:waypoint x="{sx}" y="{sy}" />')
            lines.append(f'        <di:waypoint x="{tx}" y="{ty}" />')
            lines.append("      </bpmndi:BPMNEdge>")

        lines.append("    </bpmndi:BPMNPlane>")
        lines.append("  </bpmndi:BPMNDiagram>")
        lines.append("</bpmn:definitions>")
        return "\n".join(lines)

    @staticmethod
    def bpmn_xml_to_graph(bpmn_xml: str) -> Dict[str, Any]:
        """
        Parse BPMN 2.0 XML back into a canonical state_graph JSON structure.
        Preserves custom `bb:agentId`, `bb:entryType`, and `bb:promptTemplate` attributes.
        """
        root = DefusedET.fromstring(bpmn_xml)
        nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []
        process = root.find(f"{{{BPMN_NS}}}process")
        contracts: Dict[str, Any] = {
            "capability_tags": [],
            "required_tools": [],
            "input_contract": {},
            "output_contract": {},
        }
        if process is not None:
            for xml_name, field, default in (
                ("capabilityTags", "capability_tags", []),
                ("requiredTools", "required_tools", []),
                ("inputContract", "input_contract", {}),
                ("outputContract", "output_contract", {}),
            ):
                raw = process.attrib.get(f"{{{BB_NS}}}{xml_name}")
                if raw is None:
                    continue
                try:
                    value = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if isinstance(value, type(default)):
                    contracts[field] = value

        tag_lookup = {
            f"{{{BPMN_NS}}}startEvent": "StartEvent",
            f"{{{BPMN_NS}}}endEvent": "EndEvent",
            f"{{{BPMN_NS}}}serviceTask": "ServiceTask",
            f"{{{BPMN_NS}}}task": "ServiceTask",
            f"{{{BPMN_NS}}}callActivity": "CallActivity",
            f"{{{BPMN_NS}}}userTask": "UserTask",
            f"{{{BPMN_NS}}}parallelGateway": "ParallelGateway",
            f"{{{BPMN_NS}}}exclusiveGateway": "ExclusiveGateway",
        }
        explicit_node_types = {
            "VerificationTask",
            "ClarificationTask",
            "ToolRegistrationTask",
            "DecisionTask",
            "PreflightTask",
        }

        for elem in root.iter():
            if elem.tag in tag_lookup:
                ntype = tag_lookup[elem.tag]
                explicit_ntype = elem.attrib.get(f"{{{BB_NS}}}nodeType")
                if explicit_ntype in explicit_node_types:
                    ntype = explicit_ntype
                nid = elem.attrib.get("id", f"node_{len(nodes) + 1}")
                nname = elem.attrib.get("name", nid)
                agent_id = elem.attrib.get(
                    f"{{{BB_NS}}}agentId"
                ) or elem.attrib.get("bb:agentId")
                entry_type = (
                    elem.attrib.get(f"{{{BB_NS}}}entryType")
                    or elem.attrib.get("bb:entryType")
                    or "spec"
                )
                prompt_template = elem.attrib.get(
                    f"{{{BB_NS}}}promptTemplate"
                ) or elem.attrib.get("bb:promptTemplate")

                if ntype in ("ServiceTask", "VerificationTask") and not agent_id:
                    agent_id = _infer_agent_from_name(nname)

                node_obj: Dict[str, Any] = {
                    "id": nid,
                    "name": nname,
                    "type": ntype,
                }
                for xml_name, field, default in (
                    ("capabilityTags", "capability_tags", []),
                    ("requiredTools", "required_tools", []),
                    ("inputContract", "input_contract", {}),
                    ("outputContract", "output_contract", {}),
                ):
                    raw = elem.attrib.get(f"{{{BB_NS}}}{xml_name}")
                    if raw is None:
                        continue
                    try:
                        value = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(value, type(default)):
                        node_obj[field] = value
                if agent_id:
                    node_obj["agent_id"] = agent_id
                if ntype in ("ServiceTask", "VerificationTask"):
                    node_obj["entry_type"] = entry_type
                if prompt_template:
                    node_obj["prompt_template"] = prompt_template
                if ntype == "CallActivity":
                    called_workflow_id = (
                        elem.attrib.get(f"{{{BB_NS}}}workflowId")
                        or elem.attrib.get("calledElement")
                        or ""
                    ).strip()
                    if called_workflow_id:
                        node_obj["workflow_id"] = called_workflow_id
                for xml_name, field in (
                    ("questions", "questions"),
                    ("inputMapping", "input_mapping"),
                    ("outputMapping", "output_mapping"),
                ):
                    raw = elem.attrib.get(f"{{{BB_NS}}}{xml_name}")
                    if raw is None:
                        continue
                    try:
                        value = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(value, (list, dict)):
                        node_obj[field] = value
                nodes.append(node_obj)

            elif elem.tag == f"{{{BPMN_NS}}}sequenceFlow":
                eid = elem.attrib.get("id", f"flow_{len(edges) + 1}")
                src = elem.attrib.get("sourceRef", "")
                tgt = elem.attrib.get("targetRef", "")
                cond_text = elem.attrib.get("name")
                for child in elem:
                    if child.tag == f"{{{BPMN_NS}}}conditionExpression" and (
                        child.text
                    ):
                        cond_text = child.text.strip()
                edge_obj: Dict[str, Any] = {
                    "id": eid,
                    "source": src,
                    "target": tgt,
                }
                if cond_text:
                    edge_obj["condition"] = cond_text
                edges.append(edge_obj)

        return {"nodes": nodes, "edges": edges, **contracts}

    @staticmethod
    def build_bounded_context(
        entries: List[Dict[str, Any]], max_token_budget: int = 4000
    ) -> Dict[str, Any]:
        """
        Falsifier 3 Janitor Routine:
        Guarantees multi-turn agent debates never exceed `max_token_budget` tokens.
        Preserves:
        1. The original problem statement (initial `spec` / `StartEvent` entry)
        2. A condensed digest of intermediate debate turns
        3. The latest `critique` and recent steering entries
        """
        if not entries:
            return {"pruned": False, "token_count": 0, "context_text": ""}

        raw_blocks = [
            f"[{e.get('entry_type', 'artifact').upper()}] ({e.get('agent_id')}): {e.get('content', '')}"
            for e in entries
        ]
        raw_text = "\n\n".join(raw_blocks)
        raw_tokens = len(raw_text.split())
        if raw_tokens < max_token_budget:
            return {
                "pruned": False,
                "token_count": raw_tokens,
                "context_text": raw_text,
            }

        # 1. Preserve original problem statement (first entry / StartEvent spec)
        origin_entry = entries[0]
        origin_words = origin_entry.get("content", "").split()[:350]
        origin_block = (
            f"### Original Problem Statement (`{origin_entry.get('entry_type', 'spec')}`)\n"
            + " ".join(origin_words)
        )

        # 2. Preserve latest critique (and very last entry)
        critiques = [e for e in entries if e.get("entry_type") == "critique"]
        latest_critique = critiques[-1] if critiques else entries[-1]
        latest_words = latest_critique.get("content", "").split()[:600]
        latest_block = (
            f"### Latest Critique / Active Turn (`{latest_critique.get('id')}` by `{latest_critique.get('agent_id')}`)\n"
            + " ".join(latest_words)
        )

        # 3. Summarize intermediate turns within remaining token budget
        middle_entries = entries[1:-1]
        summary_lines = [
            f"### Janitor Pruned Debate Digest ({len(middle_entries)} intermediate turns condensed)"
        ]
        remaining_budget = max(
            200,
            max_token_budget
            - len(origin_block.split())
            - len(latest_block.split())
            - 100,
        )
        per_entry_words = max(8, min(25, remaining_budget // max(1, len(middle_entries))))

        used_summary_words = 0
        for item in middle_entries:
            snippet_words = item.get("content", "").split()[:per_entry_words]
            line = f"- [{item.get('entry_type')}] @{item.get('agent_id')}: {' '.join(snippet_words)}..."
            line_len = len(line.split())
            if used_summary_words + line_len > remaining_budget:
                break
            summary_lines.append(line)
            used_summary_words += line_len

        final_context = "\n\n".join(
            [origin_block, "\n".join(summary_lines), latest_block]
        )
        final_tokens = len(final_context.split())
        return {
            "pruned": True,
            "token_count": final_tokens,
            "context_text": final_context,
            "condensed_entries_count": len(middle_entries),
        }

    async def recover_abandoned_task(
        self,
        task_payload: Dict[str, Any],
        redis_client: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Falsifier 5 Zombie Lock Recovery:
        Inspects `task:{task_id}:lease`. If the worker crashed and the TTL expired,
        transitions the task to `RETRY_QUEUED` and re-queues it onto `stream:tasks`.
        """
        r = redis_client or get_redis()
        task_id = task_payload["task_id"]
        lease_owner = await r.get(f"task:{task_id}:lease")
        if lease_owner is not None:
            return {
                "status": "LEASE_ACTIVE",
                "task_id": task_id,
                "owner": lease_owner,
            }

        retry_payload = dict(task_payload)
        retry_payload["status"] = "RETRY_QUEUED"
        retry_payload["retry_count"] = int(task_payload.get("retry_count", 0)) + 1

        await r.xadd(
            REDIS_TASK_STREAM,
            {"payload": json.dumps(retry_payload)},
        )
        await r.publish(
            REDIS_EVENTS_CHANNEL,
            json.dumps(
                {
                    "event": "task.retry_queued",
                    "task_id": task_id,
                    "workflow_id": task_payload.get("workflow_id"),
                    "status": "RETRY_QUEUED",
                    "retry_count": retry_payload["retry_count"],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ),
        )
        return {
            "status": "RETRY_QUEUED",
            "task_id": task_id,
            "retry_count": retry_payload["retry_count"],
        }

    async def start_workflow_run(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        initial_prompt: str,
        context: Optional[Dict[str, Any]] = None,
        initial_context: Optional[Dict[str, Any]] = None,
    ) -> WorkflowRunModel:
        """
        Create a WorkflowRun, post the initial specification/request to the Blackboard,
        and advance from StartEvent into the first executable node(s).
        """
        run_context = dict(context or {})
        if initial_context:
            run_context.update(initial_context)
        run_context["initial_prompt"] = initial_prompt
        try:
            dispatch_depth = int(run_context.get("dispatch_depth", 0))
        except (TypeError, ValueError) as exc:
            raise ValueError("dispatch_depth must be a non-negative integer.") from exc
        if dispatch_depth < 0:
            raise ValueError("dispatch_depth must be a non-negative integer.")
        run_context["dispatch_depth"] = dispatch_depth
        if run_context.get("parent_run_id"):
            run_context["parent_run_id"] = str(run_context["parent_run_id"])

        run = WorkflowRunModel(
            workflow_id=workflow.id,
            status="RUNNING",
            current_nodes=[],
            completed_nodes=[],
            context=run_context,
        )
        session.add(run)
        await session.flush()

        # Seed initial user problem statement on the Blackboard
        seed_entry = BlackboardEntryModel(
            workflow_id=workflow.id,
            task_id=f"run-{run.id}-init",
            agent_id="operator",
            entry_type="spec",
            content=initial_prompt,
            metadata_={"run_id": str(run.id), "stage": "StartEvent"},
        )
        session.add(seed_entry)
        await session.commit()
        await session.refresh(run)

        nodes = workflow.state_graph.get("nodes", [])
        start_nodes = [n for n in nodes if n.get("type") == "StartEvent"]
        if not start_nodes and nodes:
            start_nodes = [nodes[0]]

        for snode in start_nodes:
            await self.advance_from_node(
                session, workflow, run, snode["id"], branch_outcome="PASS"
            )

        await session.refresh(run)
        return run

    async def advance_from_node(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        completed_node_id: str,
        branch_outcome: str = "PASS",
    ) -> None:
        """
        Transition state machine out of `completed_node_id` across outgoing edges.
        Handles `ServiceTask`, `ParallelGateway`, `ExclusiveGateway`, `UserTask`, and `EndEvent`.
        """
        graph = workflow.state_graph or {}
        nodes_by_id = {n["id"]: n for n in graph.get("nodes", [])}
        edges = graph.get("edges", [])

        completed = list(run.completed_nodes or [])
        if completed_node_id not in completed:
            completed.append(completed_node_id)
        current = [
            nid for nid in (run.current_nodes or []) if nid != completed_node_id
        ]
        run.completed_nodes = completed
        run.current_nodes = current

        source_node = nodes_by_id.get(completed_node_id, {})
        outgoing = [e for e in edges if e.get("source") == completed_node_id]

        if source_node.get("type") == "ExclusiveGateway" and len(outgoing) > 1:
            matched = [
                e
                for e in outgoing
                if (e.get("condition") or "").upper() == branch_outcome.upper()
            ]
            outgoing = matched if matched else [outgoing[0]]

        for edge in outgoing:
            target_id = edge.get("target")
            target_node = nodes_by_id.get(target_id)
            if not target_node:
                continue

            await self._activate_node(session, workflow, run, target_node)

        await session.commit()

    async def _fail_workflow_run(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        *,
        code: str,
        message: str,
        node_id: Optional[str] = None,
    ) -> None:
        error = {"code": code, "message": message, "node_id": node_id}
        context = dict(run.context or {})
        context["last_error"] = error
        run.context = context
        run.status = "FAILED"
        run.current_nodes = []
        await self._sync_dispatch_record(
            session, run, final_outcome="FAILED", completed=True
        )
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=f"run-{run.id}-{node_id or 'failure'}",
                agent_id="workflow-engine",
                entry_type="critique",
                content=f"Workflow failure [{code}]: {message}",
                metadata_={"run_id": str(run.id), **error},
            )
        )
        await session.commit()
        try:
            await self._publish_event(
                {
                    "event": "workflow.failed",
                    "workflow_id": workflow.id,
                    "run_id": str(run.id),
                    "node_id": node_id,
                    "status": "FAILED",
                    "error_code": code,
                    "summary": message,
                }
            )
        except Exception as exc:
            logger.warning("Failed to publish workflow failure event: %s", exc)

    async def _dispatch_call_activity(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        node_id = str(node.get("id") or "")
        context = dict(run.context or {})
        try:
            current_depth = int(context.get("dispatch_depth", 0))
        except (TypeError, ValueError) as exc:
            message = "dispatch_depth must be a non-negative integer."
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="INVALID_DISPATCH_DEPTH",
                message=message,
                node_id=node_id,
            )
            raise WorkflowDispatchError(message) from exc

        child_depth = current_depth + 1
        if child_depth > MAX_WORKFLOW_DISPATCH_DEPTH:
            error = WorkflowDispatchDepthExceeded(child_depth)
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code=error.code,
                message=str(error),
                node_id=node_id,
            )
            raise error

        called_workflow_id = str(
            node.get("workflow_id")
            or node.get("called_workflow_id")
            or node.get("target_workflow_id")
            or ""
        ).strip()
        if called_workflow_id.startswith("{{") and called_workflow_id.endswith("}}"):
            ctx_key = called_workflow_id[2:-2].strip()
            called_workflow_id = str(context.get(ctx_key) or "").strip()
        elif not called_workflow_id and context.get("target_workflow_id"):
            called_workflow_id = str(context.get("target_workflow_id") or "").strip()
        if not called_workflow_id:
            message = f"CallActivity '{node_id}' does not declare a workflow_id."
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="CALL_ACTIVITY_TARGET_MISSING",
                message=message,
                node_id=node_id,
            )
            raise WorkflowDispatchError(message)

        called_workflow = await session.get(WorkflowModel, called_workflow_id)
        if called_workflow is None:
            message = f"CallActivity target workflow '{called_workflow_id}' was not found."
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="CALL_ACTIVITY_TARGET_NOT_FOUND",
                message=message,
                node_id=node_id,
            )
            raise WorkflowDispatchError(message)

        context["dispatch_depth"] = current_depth
        context["pending_call_activity"] = {
            "node_id": node_id,
            "workflow_id": called_workflow_id,
            "dispatch_depth": child_depth,
        }
        run.context = context
        run.status = "WAITING_CHILD"
        run.current_nodes = [node_id]
        await session.commit()

        child_context: Dict[str, Any] = {
            "parent_run_id": str(run.id),
            "dispatch_depth": child_depth,
            "call_activity_node_id": node_id,
            "call_activity_parent_workflow_id": workflow.id,
            "call_activity_output_mapping": dict(
                node.get("output_mapping") or {}
            ),
        }
        input_mapping = node.get("input_mapping") or {}
        if isinstance(input_mapping, dict):
            for source_key, target_key in input_mapping.items():
                if source_key in context:
                    child_context[str(target_key)] = context[source_key]
                elif target_key in context:
                    child_context[str(source_key)] = context[target_key]

        for _forward_key in ("goal", "clarification_answers", "initial_prompt"):
            if _forward_key in context and _forward_key not in child_context:
                child_context[_forward_key] = context[_forward_key]

        parent_goal = str(
            context.get("goal") or context.get("initial_prompt") or ""
        ).strip()
        initial_prompt = str(
            (parent_goal if parent_goal else None)
            or node.get("prompt_template")
            or context.get("initial_prompt")
            or f"Execute child workflow '{called_workflow_id}'."
        )
        try:
            child_run = await self.start_workflow_run(
                session,
                called_workflow,
                initial_prompt,
                context=child_context,
            )
        except Exception as exc:
            code = getattr(exc, "code", "CHILD_WORKFLOW_START_FAILED")
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code=code,
                message=str(exc),
                node_id=node_id,
            )
            raise

        parent_context = dict(run.context or {})
        parent_context["child_run_id"] = str(child_run.id)
        parent_context["child_workflow_id"] = called_workflow_id
        parent_context["last_call_activity"] = {
            "node_id": node_id,
            "run_id": str(child_run.id),
            "workflow_id": called_workflow_id,
            "dispatch_depth": child_depth,
        }
        run.context = parent_context
        await session.commit()
        await self._sync_dispatch_record(session, run)
        try:
            await self._publish_event(
                {
                    "event": "workflow.call_activity_started",
                    "workflow_id": workflow.id,
                    "run_id": str(run.id),
                    "node_id": node_id,
                    "child_run_id": str(child_run.id),
                    "child_workflow_id": called_workflow_id,
                    "dispatch_depth": child_depth,
                    "status": "WAITING_CHILD",
                }
            )
        except Exception as exc:
            logger.warning("Failed to publish CallActivity event: %s", exc)

    async def _resume_parent_from_child(
        self,
        session: AsyncSession,
        child_workflow: WorkflowModel,
        child_run: WorkflowRunModel,
        summary: str,
    ) -> None:
        child_context = dict(child_run.context or {})
        parent_run_id = child_context.get("parent_run_id")
        if not parent_run_id:
            return
        try:
            parent_uuid = uuid.UUID(str(parent_run_id))
        except (TypeError, ValueError):
            logger.warning(
                "Child run %s has invalid parent_run_id %r",
                child_run.id,
                parent_run_id,
            )
            return

        parent_run = await session.get(WorkflowRunModel, parent_uuid)
        if parent_run is None:
            logger.warning(
                "Parent run %s for completed child %s was not found",
                parent_run_id,
                child_run.id,
            )
            return
        if parent_run.status != "WAITING_CHILD":
            return
        parent_workflow = await session.get(
            WorkflowModel, parent_run.workflow_id
        )
        if parent_workflow is None:
            return

        outputs = dict(child_context.get("outputs") or {})
        outputs.setdefault("summary", summary)
        outputs.setdefault("workflow_id", child_workflow.id)
        outputs.setdefault("run_id", str(child_run.id))
        outputs.setdefault("status", child_run.status)

        parent_context = dict(parent_run.context or {})
        direct_outputs = dict(parent_context.get("child_outputs") or {})
        direct_outputs.update(outputs)
        parent_context["child_outputs"] = direct_outputs
        parent_context["child_outputs_by_workflow"] = {
            **dict(parent_context.get("child_outputs_by_workflow") or {}),
            child_workflow.id: outputs,
        }
        call_activity_outputs = dict(
            parent_context.get("call_activity_outputs") or {}
        )
        node_id = str(child_context.get("call_activity_node_id") or "")
        if node_id:
            call_activity_outputs[node_id] = outputs
            parent_context["call_activity_outputs"] = call_activity_outputs

        output_mapping = child_context.get("call_activity_output_mapping") or {}
        if isinstance(output_mapping, dict):
            for output_key, source_key in output_mapping.items():
                if source_key in outputs:
                    parent_context[str(output_key)] = outputs[source_key]
                elif output_key in outputs:
                    parent_context[str(output_key)] = outputs[output_key]

        parent_context["last_output"] = summary
        parent_context["last_child_run_id"] = str(child_run.id)
        parent_context["last_child_workflow_id"] = child_workflow.id
        parent_run.context = parent_context
        parent_run.status = "RUNNING"
        await session.commit()

        try:
            await self._publish_event(
                {
                    "event": "workflow.parent_resumed",
                    "workflow_id": parent_workflow.id,
                    "run_id": str(parent_run.id),
                    "node_id": node_id,
                    "child_run_id": str(child_run.id),
                    "child_workflow_id": child_workflow.id,
                    "status": "RUNNING",
                }
            )
        except Exception as exc:
            logger.warning("Failed to publish parent resume event: %s", exc)

        if not node_id:
            raise WorkflowDispatchError(
                "Completed child run is missing its CallActivity node id."
            )
        await self.advance_from_node(
            session,
            parent_workflow,
            parent_run,
            node_id,
            branch_outcome="PASS",
        )

    @staticmethod
    def _normalize_clarification_questions(
        node: Dict[str, Any],
    ) -> List[Dict[str, str]]:
        raw_questions = node.get("questions") or []
        if not isinstance(raw_questions, list):
            raw_questions = []
        questions: List[Dict[str, str]] = []
        used_ids = set()
        for index, raw_question in enumerate(raw_questions, start=1):
            if isinstance(raw_question, dict):
                question_id = str(
                    raw_question.get("id") or f"question_{index}"
                ).strip()
                question_text = str(
                    raw_question.get("question")
                    or raw_question.get("text")
                    or raw_question.get("prompt")
                    or ""
                ).strip()
            else:
                question_id = f"question_{index}"
                question_text = str(raw_question).strip()
            if not question_text:
                continue
            if question_id in used_ids:
                question_id = f"{question_id}_{index}"
            used_ids.add(question_id)
            questions.append({"id": question_id, "question": question_text})
            if len(questions) == MAX_CLARIFICATION_QUESTIONS:
                break
        if not questions:
            fallback = str(node.get("prompt_template") or "").strip()
            if fallback:
                questions.append(
                    {"id": "question_1", "question": fallback}
                )
        return questions

    async def _activate_clarification_task(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        node_id = str(node.get("id") or "")
        context = dict(run.context or {})
        try:
            clarification_round = int(context.get("clarification_round", 0))
        except (TypeError, ValueError):
            clarification_round = 0
        if clarification_round >= MAX_CLARIFICATION_ROUNDS:
            message = (
                "Clarification round limit reached: this run permits at most "
                f"{MAX_CLARIFICATION_ROUNDS} round."
            )
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="CLARIFICATION_ROUND_LIMIT_EXCEEDED",
                message=message,
                node_id=node_id,
            )
            raise ClarificationStateError(message)

        questions = self._normalize_clarification_questions(node)
        if not questions:
            message = f"ClarificationTask '{node_id}' does not declare any questions."
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="CLARIFICATION_QUESTIONS_MISSING",
                message=message,
                node_id=node_id,
            )
            raise ClarificationStateError(message)

        context["clarification_round"] = clarification_round + 1
        context["clarification_questions"] = questions
        context["clarification_node_id"] = node_id
        context["clarification_answered"] = False
        context["clarification_requested_at"] = datetime.now(
            timezone.utc
        ).isoformat()
        run.context = context
        run.current_nodes = [node_id]
        run.status = "AWAITING_CLARIFICATION"

        question_lines = "\n".join(
            f"{index}. {item['question']}"
            for index, item in enumerate(questions, start=1)
        )
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=f"run-{run.id}-{node_id}",
                agent_id="workflow-engine",
                entry_type="clarification_request",
                content=(
                    "Workflow clarification requested:\n"
                    f"{question_lines}"
                ),
                metadata_={
                    "run_id": str(run.id),
                    "node_id": node_id,
                    "round": clarification_round + 1,
                    "questions": questions,
                },
            )
        )
        await session.flush()
        await self._publish_event(
            {
                "event": "workflow.awaiting_clarification",
                "workflow_id": workflow.id,
                "run_id": str(run.id),
                "node_id": node_id,
                "status": "AWAITING_CLARIFICATION",
                "round": clarification_round + 1,
                "questions": questions,
            }
        )
        try:
            from app.channel_gateway import channel_gateway
            import asyncio

            asyncio.create_task(
                channel_gateway.notify_text(
                    "❓ Workflow clarification required\n"
                    f"Workflow: {workflow.id}\n"
                    f"Run: {run.id}\n"
                    f"{question_lines}\n"
                    "Answer with POST "
                    f"/api/v1/workflows/runs/{run.id}/clarify"
                )
            )
        except Exception:
            pass

    async def clarify_workflow_run(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        answers: Any,
        reviewer_id: Optional[str] = None,
    ) -> WorkflowRunModel:
        if run.status != "AWAITING_CLARIFICATION":
            raise ClarificationStateError(
                f"Workflow run is {run.status}, not AWAITING_CLARIFICATION."
            )
        context = dict(run.context or {})
        if context.get("clarification_answered"):
            raise ClarificationStateError(
                "This workflow run has already consumed its clarification round."
            )

        questions = context.get("clarification_questions") or []
        question_ids = [
            str(item.get("id"))
            for item in questions
            if isinstance(item, dict) and item.get("id")
        ]
        normalized_answers: Dict[str, str] = {}
        if isinstance(answers, dict):
            for key, value in list(answers.items())[:MAX_CLARIFICATION_QUESTIONS]:
                question_id = str(key)
                if question_ids and question_id not in question_ids:
                    continue
                normalized_answers[question_id] = str(value)
        elif isinstance(answers, list):
            for index, value in enumerate(answers[:MAX_CLARIFICATION_QUESTIONS]):
                question_id = (
                    question_ids[index]
                    if index < len(question_ids)
                    else f"question_{index + 1}"
                )
                normalized_answers[question_id] = str(value)
        else:
            raise ClarificationStateError(
                "Clarification answers must be a list or question-id mapping."
            )
        if not normalized_answers:
            raise ClarificationStateError(
                "At least one clarification answer is required."
            )

        history = list(context.get("clarification_history") or [])
        history.append(
            {
                "round": int(context.get("clarification_round", 1)),
                "answers": normalized_answers,
                "reviewer_id": reviewer_id,
                "answered_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        context["clarification_answers"] = normalized_answers
        context["clarification_history"] = history
        context["clarification_answered"] = True
        run.context = context
        run.status = "RUNNING"

        answer_lines = "\n".join(
            f"{question_id}: {answer}"
            for question_id, answer in normalized_answers.items()
        )
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=f"run-{run.id}-clarification-answer",
                agent_id=reviewer_id or "operator",
                entry_type="clarification_answer",
                content=(
                    "Workflow clarification answered:\n"
                    f"{answer_lines}"
                ),
                metadata_={
                    "run_id": str(run.id),
                    "node_id": context.get("clarification_node_id"),
                    "round": int(context.get("clarification_round", 1)),
                    "answers": normalized_answers,
                },
            )
        )
        await session.flush()
        await self._publish_event(
            {
                "event": "workflow.clarified",
                "workflow_id": workflow.id,
                "run_id": str(run.id),
                "node_id": context.get("clarification_node_id"),
                "status": "RUNNING",
                "answers": normalized_answers,
            }
        )
        await self.advance_from_node(
            session,
            workflow,
            run,
            str(context.get("clarification_node_id") or ""),
            branch_outcome="PASS",
        )
        return run

    async def _activate_decision_task(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        """Deterministic-first Workflow Registry matcher backed by DecisionEngine."""
        from app.decision_engine import decision_engine
        from app.models import MCPToolModel

        node_id = str(node.get("id") or "")
        context = dict(run.context or {})
        base_goal = str(context.get("goal") or context.get("initial_prompt") or "").strip()
        clarification_answers = context.get("clarification_answers")
        if isinstance(clarification_answers, dict) and clarification_answers:
            answers_text = "; ".join(
                f"{k}={v}" for k, v in clarification_answers.items() if str(v).strip()
            )
            effective_goal = f"{base_goal} (clarification: {answers_text})".strip()
        else:
            effective_goal = base_goal

        excluded_meta = {
            "master_dispatch_pipeline",
            "tool_builder_pipeline",
            "meta_workflow_architect",
            workflow.id,
        }
        wf_rows = (await session.execute(select(WorkflowModel))).scalars().all()
        candidate_workflows = [
            wf for wf in wf_rows if wf.id not in excluded_meta
        ]
        tool_rows = (await session.execute(select(MCPToolModel))).scalars().all()

        match_result = await decision_engine.match_workflow_or_gap(
            goal=effective_goal,
            workflows=candidate_workflows,
            tools=tool_rows,
        )
        status = str(match_result.get("status") or "NO_MATCH").upper()
        matched_wf_id = match_result.get("workflow_id")
        allow_clarification = bool(context.get("allow_clarification", True))
        allow_auto_build = bool(context.get("allow_auto_build", True))
        already_clarified = bool(context.get("clarification_answered", False))

        context["dispatch_decision"] = match_result
        if matched_wf_id:
            context["target_workflow_id"] = str(matched_wf_id)

        if status == "NEEDS_CLARIFICATION" and allow_clarification and not already_clarified:
            verdict = "NEEDS_CLARIFICATION"
            context["action_taken"] = "AWAITING_CLARIFICATION"
        elif status == "MATCH" and matched_wf_id:
            verdict = "MATCH"
            context["action_taken"] = "MATCHED_WORKFLOW"
        elif status == "NO_MATCH" and allow_auto_build:
            verdict = "BUILD_WORKFLOW"
            context["action_taken"] = "BUILD_MISSING_WORKFLOW"
        else:
            verdict = "COMPLETE"
            context["action_taken"] = (
                "NO_MATCH_AUTO_BUILD_DISABLED"
                if status == "NO_MATCH"
                else "CLARIFICATION_DISABLED_OR_EXHAUSTED"
            )

        context["last_verdict"] = verdict
        run.context = context
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=f"run-{run.id}-{node_id}",
                agent_id="decision-engine",
                entry_type="test_result",
                content=(
                    f"🧭 Master Dispatch Decision: status={status}, "
                    f"workflow_id={matched_wf_id}, verdict={verdict}, "
                    f"provider={match_result.get('provider', 'deterministic')}"
                ),
                metadata_={
                    "run_id": str(run.id),
                    "node_id": node_id,
                    "decision": match_result,
                    "verdict": verdict,
                },
            )
        )
        await session.flush()
        await self._sync_dispatch_record(session, run)
        await self.advance_from_node(
            session, workflow, run, node_id, branch_outcome=verdict
        )

    async def _activate_preflight_task(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        """Zero-LLM deterministic Tools Registry & Agent RBAC preflight check."""
        node_id = str(node.get("id") or "")
        context = dict(run.context or {})
        target_wf_id = str(
            context.get("target_workflow_id")
            or (context.get("dispatch_decision") or {}).get("workflow_id")
            or ""
        ).strip()
        required_caps = context.get("required_capabilities")
        if not isinstance(required_caps, list):
            required_caps = None

        preflight = await self.preflight_check_workflow(
            session,
            target_wf_id,
            required_capabilities=required_caps,
        )
        context["dispatch_preflight"] = preflight
        allow_auto_build = bool(context.get("allow_auto_build", True))
        missing_tools = list(preflight.get("missing_tools") or [])

        if missing_tools and allow_auto_build:
            verdict = "BUILD_TOOLS"
            context["action_taken"] = "BUILD_MISSING_TOOLS"
            context["missing_tools"] = missing_tools
        elif preflight.get("ready") or (
            preflight.get("workflow_exists") and not missing_tools
        ):
            verdict = "READY"
            context["action_taken"] = "DISPATCHED_WORKFLOW"
        else:
            verdict = "COMPLETE"
            context["action_taken"] = "PREFLIGHT_BLOCKED"

        context["last_verdict"] = verdict
        run.context = context
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=f"run-{run.id}-{node_id}",
                agent_id="workflow-engine",
                entry_type="test_result" if verdict == "READY" else "critique",
                content=(
                    f"🛡️ Deterministic Preflight for '{target_wf_id}': "
                    f"ready={preflight.get('ready')}, missing_tools={missing_tools}, "
                    f"verdict={verdict}"
                ),
                metadata_={
                    "run_id": str(run.id),
                    "node_id": node_id,
                    "preflight": preflight,
                    "verdict": verdict,
                },
            )
        )
        await session.flush()
        await self._sync_dispatch_record(session, run)
        await self.advance_from_node(
            session, workflow, run, node_id, branch_outcome=verdict
        )

    async def _sync_dispatch_record(
        self,
        session: AsyncSession,
        run: WorkflowRunModel,
        *,
        final_outcome: Optional[str] = None,
        completed: bool = False,
        increment_rework: bool = False,
    ) -> None:
        """Persist or update the append-only DispatchRecordModel for Master Dispatch runs."""
        from app.models import DispatchRecordModel

        ctx = dict(run.context or {})
        is_master = run.workflow_id == "master_dispatch_pipeline"
        parent_run_id = ctx.get("parent_run_id")
        target_lookup_run_id = str(run.id) if is_master else (str(parent_run_id) if parent_run_id else None)
        if not target_lookup_run_id:
            return

        try:
            stmt = (
                select(DispatchRecordModel)
                .where(DispatchRecordModel.run_id == target_lookup_run_id)
                .order_by(DispatchRecordModel.created_at.desc())
                .limit(1)
            )
            record = (await session.execute(stmt)).scalars().first()
            if record is None:
                if not is_master:
                    return
                record = DispatchRecordModel(
                    run_id=str(run.id),
                    goal=str(ctx.get("goal") or ctx.get("initial_prompt") or ""),
                )
                session.add(record)

            if is_master:
                decision = ctx.get("dispatch_decision") or {}
                if decision:
                    record.decision_status = str(decision.get("status") or record.decision_status)
                    record.decision_provider = decision.get("provider") or record.decision_provider
                    if decision.get("confidence") is not None:
                        record.decision_confidence = float(decision["confidence"])
                    if decision.get("latency_ms") is not None:
                        record.decision_latency_ms = float(decision["latency_ms"])
                    if decision.get("workflow_id"):
                        record.matched_workflow_id = str(decision["workflow_id"])
                if ctx.get("target_workflow_id"):
                    record.matched_workflow_id = str(ctx["target_workflow_id"])
                preflight = ctx.get("dispatch_preflight") or {}
                if preflight:
                    record.missing_tools = list(preflight.get("missing_tools") or [])
                    record.rbac_gaps = list(preflight.get("rbac_gaps") or [])
                if ctx.get("clarification_history"):
                    record.clarification_qa = list(ctx["clarification_history"])
                if ctx.get("child_run_id"):
                    child_wf = str(ctx.get("child_workflow_id") or "")
                    child_rid = str(ctx["child_run_id"])
                    if child_wf in ("tool_builder_pipeline", "meta_workflow_architect"):
                        builds = list(record.child_build_runs or [])
                        if not any(b.get("run_id") == child_rid for b in builds):
                            builds.append({"workflow_id": child_wf, "run_id": child_rid})
                            record.child_build_runs = builds
                    else:
                        record.target_run_id = child_rid

            if increment_rework:
                record.rework_count = int(record.rework_count or 0) + 1

            if final_outcome:
                if final_outcome == "COMPLETED" and int(record.rework_count or 0) >= 2:
                    record.final_outcome = "REWORK_HEAVY"
                else:
                    record.final_outcome = final_outcome
            if completed:
                record.completed_at = datetime.now(timezone.utc)

            await session.flush()
        except Exception as exc:
            logger.warning("Failed to sync dispatch record for run %s: %s", run.id, exc)

    async def _activate_tool_registration(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        node_id = str(node.get("id") or "")
        context = dict(run.context or {})
        approval_node_id = str(
            node.get("approval_node_id")
            or context.get("tool_registration_hitl_node_id")
            or ""
        ).strip()
        approved_nodes = {
            str(item) for item in (context.get("approved_workflow_nodes") or [])
        }
        if not approval_node_id or approval_node_id not in approved_nodes:
            message = (
                "Tool registration requires an approved HITL node "
                f"'{approval_node_id or '<unspecified>'}'."
            )
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="TOOL_REGISTRATION_REQUIRES_APPROVAL",
                message=message,
                node_id=node_id,
            )
            raise ToolRegistrationError(message)

        registration = context.get("tool_registration")
        if not isinstance(registration, dict):
            message = (
                "Tool registration requires structured context "
                "'tool_registration'."
            )
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="TOOL_REGISTRATION_SPEC_MISSING",
                message=message,
                node_id=node_id,
            )
            raise ToolRegistrationError(message)

        required_fields = (
            "tool_id",
            "description",
            "consumes_type",
            "produces_type",
            "command",
        )
        missing = [
            field
            for field in required_fields
            if not str(registration.get(field) or "").strip()
        ]
        if missing:
            message = (
                "Tool registration specification is missing required fields: "
                f"{', '.join(missing)}."
            )
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="TOOL_REGISTRATION_SPEC_INVALID",
                message=message,
                node_id=node_id,
            )
            raise ToolRegistrationError(message)

        tool_id = str(registration["tool_id"]).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", tool_id):
            message = f"Tool registration id '{tool_id}' is invalid."
            await self._fail_workflow_run(
                session,
                workflow,
                run,
                code="TOOL_REGISTRATION_SPEC_INVALID",
                message=message,
                node_id=node_id,
            )
            raise ToolRegistrationError(message)

        input_schema = registration.get("input_schema")
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}}
        tool_name = str(registration.get("name") or tool_id).strip()
        tool_description = str(registration["description"]).strip()
        consumes_type = str(registration["consumes_type"]).strip()
        produces_type = str(registration["produces_type"]).strip()
        command = str(registration["command"]).strip()

        tool = await session.get(MCPToolModel, tool_id)
        if tool is None:
            tool = MCPToolModel(
                id=tool_id,
                name=tool_name,
                description=tool_description,
                server_name="tool-builder-mcp",
                transport="builtin",
                endpoint_config={"bash_command": command},
                input_schema=input_schema,
                consumes_type=consumes_type,
                produces_type=produces_type,
                requires_approval=True,
            )
            session.add(tool)
        else:
            tool.name = tool_name
            tool.description = tool_description
            tool.server_name = "tool-builder-mcp"
            tool.transport = "builtin"
            tool.endpoint_config = {"bash_command": command}
            tool.input_schema = input_schema
            tool.consumes_type = consumes_type
            tool.produces_type = produces_type
            tool.requires_approval = True
        await session.flush()

        registered_tool = {
            "tool_id": tool_id,
            "name": tool_name,
            "description": tool_description,
            "consumes_type": consumes_type,
            "produces_type": produces_type,
            "requires_approval": True,
        }
        context["registered_tool"] = registered_tool
        run.context = context
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=f"run-{run.id}-{node_id}",
                agent_id="workflow-engine",
                entry_type="test_result",
                content=(
                    f"Tool '{tool_id}' registered after HITL approval with "
                    "execution approval enabled."
                ),
                metadata_={
                    "run_id": str(run.id),
                    "node_id": node_id,
                    "approval_node_id": approval_node_id,
                    "tool": registered_tool,
                },
            )
        )
        await session.flush()
        await self._publish_event(
            {
                "event": "tool.registered",
                "workflow_id": workflow.id,
                "run_id": str(run.id),
                "node_id": node_id,
                "approval_node_id": approval_node_id,
                "tool": registered_tool,
            }
        )
        await self.advance_from_node(
            session,
            workflow,
            run,
            node_id,
            branch_outcome="PASS",
        )

    async def _activate_node(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        nid = node["id"]
        ntype = node.get("type", "ServiceTask")
        graph = workflow.state_graph or {}
        edges = graph.get("edges", [])

        # ParallelGateway join check: ensure all incoming branches have completed
        if ntype == "ParallelGateway":
            incoming_sources = [
                e["source"] for e in edges if e.get("target") == nid
            ]
            if len(incoming_sources) > 1:
                completed_set = set(run.completed_nodes or [])
                if not all(src in completed_set for src in incoming_sources):
                    return
            await self.advance_from_node(session, workflow, run, nid)
            return

        if ntype == "ExclusiveGateway":
            verdict = run.context.get("last_verdict", "PASS")
            if node.get("semantic_gate") or node.get("criteria"):
                from app.decision_engine import decision_engine

                latest_stmt = (
                    select(BlackboardEntryModel)
                    .where(BlackboardEntryModel.workflow_id == workflow.id)
                    .order_by(BlackboardEntryModel.created_at.desc())
                    .limit(1)
                )
                latest_res = await session.execute(latest_stmt)
                latest_entry = latest_res.scalar_one_or_none()
                artifact_text = (
                    latest_entry.content
                    if latest_entry is not None
                    else str(run.context.get("last_output") or "")
                )
                gate_res = await decision_engine.evaluate_gateway_verdict(
                    criteria=str(
                        node.get("criteria")
                        or f"Verify deliverable for gateway '{node.get('name', nid)}'."
                    ),
                    artifact=artifact_text,
                    fallback_verdict=str(verdict),
                    gate_name=f"workflow_gateway:{nid}",
                )
                verdict = gate_res.get("verdict") or verdict
                ctx = dict(run.context or {})
                ctx["last_verdict"] = verdict
                ctx["last_gateway_decision"] = gate_res
                run.context = ctx
                session.add(
                    BlackboardEntryModel(
                        workflow_id=workflow.id,
                        task_id=f"run-{run.id}-{nid}",
                        agent_id="decision-engine",
                        entry_type="test_result" if verdict == "PASS" else "critique",
                        content=(
                            f"⚖️ Semantic Gateway '{node.get('name', nid)}' verdict: "
                            f"**{verdict}** (conf={gate_res.get('confidence', 0.0):.2f}, "
                            f"provider={gate_res.get('provider', 'fallback')})"
                        ),
                        metadata_={
                            "gateway_node_id": nid,
                            "verdict": verdict,
                            "decision": gate_res,
                        },
                    )
                )
                await session.flush()

                if verdict == "ESCALATE_HITL":
                    current = list(run.current_nodes or [])
                    if nid not in current:
                        current.append(nid)
                    run.current_nodes = current
                    run.status = "AWAITING_APPROVAL"
                    ticket = HITLTicketModel(
                        workflow_id=workflow.id,
                        task_id=f"run-{run.id}-{nid}",
                        agent_id="decision-engine",
                        gate_type="workflow_gateway_escalation",
                        tool_id=nid,
                        tool_arguments={"verdict": verdict, "decision": gate_res},
                        status="PENDING",
                    )
                    session.add(ticket)
                    await session.commit()
                    return

            if verdict.upper() == "REWORK":
                await self._sync_dispatch_record(session, run, increment_rework=True)
            await self.advance_from_node(
                session,
                workflow,
                run,
                nid,
                branch_outcome=verdict,
            )
            return

        if ntype == "EndEvent":
            await self._complete_workflow_run(session, workflow, run, nid)
            return

        if ntype == "CallActivity":
            await self._dispatch_call_activity(session, workflow, run, node)
            return

        if ntype == "ClarificationTask":
            await self._activate_clarification_task(
                session, workflow, run, node
            )
            return

        if ntype == "ToolRegistrationTask":
            await self._activate_tool_registration(
                session, workflow, run, node
            )
            return

        if ntype == "DecisionTask":
            await self._activate_decision_task(session, workflow, run, node)
            return

        if ntype == "PreflightTask":
            await self._activate_preflight_task(session, workflow, run, node)
            return

        if ntype == "UserTask":
            # Check active workflow node auto-approval policy (Invariant 16)
            from app.models import ApprovalPolicyModel
            pol_stmt = select(ApprovalPolicyModel).where(
                ApprovalPolicyModel.enabled == True,
                ApprovalPolicyModel.policy_type == "workflow_node",
                ApprovalPolicyModel.workflow_id == workflow.id,
                ApprovalPolicyModel.node_id == nid,
            )
            pol_res = await session.execute(pol_stmt)
            node_policy = pol_res.scalar_one_or_none()

            if node_policy:
                context = dict(run.context or {})
                approved_nodes = list(
                    context.get("approved_workflow_nodes") or []
                )
                if nid not in approved_nodes:
                    approved_nodes.append(nid)
                context["approved_workflow_nodes"] = approved_nodes
                run.context = context
                auto_entry = BlackboardEntryModel(
                    workflow_id=workflow.id,
                    task_id=f"run-{run.id}-{nid}",
                    agent_id="workflow-engine",
                    entry_type="test_result",
                    content=(
                        f"🛡️ Auto-Approved Workflow Step: Step '{node.get('name', nid)}' (`{nid}`) "
                        f"automatically approved via active policy (ID: {node_policy.id})."
                    ),
                    metadata_={
                        "auto_approved": True,
                        "policy_id": str(node_policy.id),
                        "node_id": nid,
                    },
                )
                session.add(auto_entry)
                await session.flush()
                await self.advance_from_node(
                    session, workflow, run, nid, branch_outcome="PASS"
                )
                return

            current = list(run.current_nodes or [])
            if nid not in current:
                current.append(nid)
            run.current_nodes = current
            run.status = "AWAITING_APPROVAL"
            task_id = f"run-{run.id}-{nid}"

            ticket = HITLTicketModel(
                workflow_id=workflow.id,
                task_id=task_id,
                agent_id=node.get("agent_id") or "human-operator",
                gate_type="user_task",
                tool_id=nid,
                tool_arguments={
                    "node_name": node.get("name", nid),
                    "run_id": str(run.id),
                    "instructions": node.get(
                        "prompt_template",
                        "Review blackboard artifacts and approve or reject.",
                    ),
                },
                status="PENDING",
            )
            session.add(ticket)
            await session.flush()

            await self._publish_event(
                {
                    "event": "hitl.user_task_created",
                    "ticket_id": str(ticket.id),
                    "workflow_id": workflow.id,
                    "run_id": str(run.id),
                    "task_id": task_id,
                    "node_id": nid,
                    "node_name": node.get("name", nid),
                    "status": "AWAITING_APPROVAL",
                }
            )
            # Notify external channels (Discord/Telegram) of pending HITL gate
            try:
                from app.channel_gateway import channel_gateway
                import asyncio
                asyncio.create_task(channel_gateway.notify_hitl_ticket(ticket))
            except Exception:
                pass
            return

        if ntype == "VerificationTask" or (ntype == "ServiceTask" and node.get("verify_command")):
            await self._run_deterministic_verification(session, workflow, run, node)
            return

        # Default: ServiceTask -> Enqueue task to Redis Stream `stream:tasks`
        current = list(run.current_nodes or [])
        if nid not in current:
            current.append(nid)
        run.current_nodes = current
        run.status = "RUNNING"

        task_id = f"task-{uuid.uuid4().hex[:10]}"
        agent_id = node.get("agent_id") or "coder"
        entry_type = node.get("entry_type") or "spec"
        prompt_template = node.get("prompt_template") or (
            f"Execute workflow stage '{node.get('name', nid)}' for goal: "
            f"{run.context.get('initial_prompt', '')}"
        )

        task_payload = {
            "task_id": task_id,
            "workflow_id": workflow.id,
            "run_id": str(run.id),
            "node_id": nid,
            "node_name": node.get("name", nid),
            "agent_id": agent_id,
            "entry_type": entry_type,
            "prompt": prompt_template,
            "initial_prompt": str(run.context.get("initial_prompt", "")),
            "enqueued_at": datetime.now(timezone.utc).isoformat(),
        }

        redis_client = get_redis()
        await redis_client.xadd(
            REDIS_TASK_STREAM,
            {"payload": json.dumps(task_payload)},
        )
        await self._publish_event(
            {
                "event": "task.enqueued",
                **task_payload,
            }
        )

    async def _complete_workflow_run(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        nid: str,
    ) -> None:
        """Finalize run state, synthesize Blackboard summary, emit events, and notify channels."""
        import asyncio
        from sqlalchemy import desc

        completed = list(run.completed_nodes or [])
        if nid not in completed:
            completed.append(nid)
        run.completed_nodes = completed
        run.current_nodes = []
        run.status = "COMPLETED"
        await self._sync_dispatch_record(
            session, run, final_outcome="COMPLETED", completed=True
        )

        ctx = run.context or {}
        origin_channel = ctx.get("origin_channel")
        origin_chat_id = ctx.get("origin_chat_id")

        # Collect verified_urls from run context and entry metadata
        verified_urls: List[str] = list(ctx.get("verified_urls") or [])
        # Also pull verified_urls from blackboard entries' metadata
        try:
            from sqlalchemy import select as sa_select
            from app.models import BlackboardEntryModel

            stmt = sa_select(BlackboardEntryModel).where(
                BlackboardEntryModel.workflow_id == workflow.id,
                BlackboardEntryModel.entry_type != "summary",
            )
            entry_res = await session.execute(stmt)
            for ent in entry_res.scalars().all():
                emeta = ent.metadata_ or {}
                entry_verified = emeta.get("verified_urls", []) or []
                verified_urls.extend(entry_verified)
        except Exception:
            pass

        def _clean_artifact(raw: str) -> str:
            cleaned = re.sub(r"<tool_call>.*?</tool_call>", "", raw or "", flags=re.DOTALL)
            cleaned = re.sub(r"<tool_name>.*?</tool_name>", "", cleaned, flags=re.DOTALL)
            cleaned = re.sub(r"<arg_key>.*?</arg_key>", "", cleaned, flags=re.DOTALL)
            cleaned = re.sub(r"<arg_value>.*?</arg_value>", "", cleaned, flags=re.DOTALL)
            cleaned = re.sub(r"corund[a-zA-Z]*>", "", cleaned)
            cleaned = re.sub(r"<[^>]+>", "", cleaned)
            cleaned = re.sub(r"\n?---\n?\*\*MCP Tool Invoked.*?```json.*?```", "", cleaned, flags=re.DOTALL)
            cleaned = re.sub(r"\*\*MCP Tool Invoked.*?```json.*?```", "", cleaned, flags=re.DOTALL)
            return cleaned.strip()

        summary_lines: List[str] = []
        primary_deliverable: Optional[str] = None
        research_links_section: Optional[str] = None
        fallback_entries: List[Tuple[str, str, str]] = []

        try:
            filters = [
                BlackboardEntryModel.workflow_id == workflow.id,
                BlackboardEntryModel.entry_type != "summary",
            ]
            if getattr(run, "created_at", None) is not None:
                filters.append(BlackboardEntryModel.created_at >= run.created_at)
            entry_stmt = (
                select(BlackboardEntryModel)
                .where(*filters)
                .order_by(desc(BlackboardEntryModel.created_at), desc(BlackboardEntryModel.id))
                .limit(10)
            )
            entry_res = await session.execute(entry_stmt)
            fetched = list(reversed(entry_res.scalars().all()))
            for ent in fetched:
                clean = _clean_artifact(ent.content or "")
                if not clean:
                    continue
                if ent.agent_id == "operator":
                    continue
                if ent.agent_id == "architect" or (ent.entry_type == "spec" and ent.agent_id != "operator"):
                    primary_deliverable = clean
                elif ent.agent_id == "researcher" or ent.entry_type in ("research", "researcher"):
                    if "http://" in clean or "https://" in clean or "**Web Search Results:**" in clean:
                        research_links_section = clean
                    if not primary_deliverable:
                        primary_deliverable = clean
                fallback_entries.append((ent.agent_id, ent.entry_type, clean))
        except Exception as exc:
            logger.debug("Failed to fetch deliverable entries: %s", exc)

        problem = (ctx.get("initial_prompt") or "").strip()
        if primary_deliverable:
            summary_lines.append(primary_deliverable)
            if research_links_section and research_links_section != primary_deliverable:
                if "http://" not in primary_deliverable and "https://" not in primary_deliverable:
                    summary_lines.append(f"\n**Research & Links:**\n{research_links_section}")
        else:
            if problem:
                summary_lines.append(f"**Goal:** {problem[:280]}")
            for agent_id, entry_type, clean in fallback_entries[-3:]:
                summary_lines.append(f"**{agent_id}** ({entry_type}):\n{clean}")

        if not summary_lines:
            summary_lines.append(f"Completed workflow `{workflow.id}`.")

        summary_text = "\n\n".join(summary_lines)
        completed_context = dict(run.context or {})
        completed_outputs = dict(completed_context.get("outputs") or {})
        completed_outputs.setdefault("summary", summary_text)
        completed_outputs.setdefault("workflow_id", workflow.id)
        completed_outputs.setdefault("run_id", str(run.id))
        completed_outputs.setdefault("status", "COMPLETED")
        completed_context["outputs"] = completed_outputs
        run.context = completed_context

        # Sanitize and ground links in summary text to prevent hallucinated URLs leaking
        sanitized_text, grounding_report = sanitize_and_ground_links(
            summary_text, verified_urls=verified_urls
        )

        try:
            session.add(
                BlackboardEntryModel(
                    workflow_id=workflow.id,
                    task_id=str(run.id),
                    agent_id="workflow-engine",
                    entry_type="summary",
                    content=sanitized_text,
                    metadata_={
                        "run_id": str(run.id),
                        "status": "COMPLETED",
                        "origin_channel": origin_channel,
                        "verified_urls": verified_urls,
                        "grounding_report": grounding_report,
                    },
                )
            )
        except Exception as exc:
            logger.debug("Failed to persist EndEvent summary entry: %s", exc)

        await self._publish_event(
            {
                "event": "workflow.completed",
                "workflow_id": workflow.id,
                "run_id": str(run.id),
                "node_id": nid,
                "status": "COMPLETED",
                "summary": sanitized_text,
                "origin_channel": origin_channel,
            }
        )
        try:
            from app.channel_gateway import channel_gateway

            meta = {"node_id": nid}
            if origin_chat_id:
                meta["chat_id"] = origin_chat_id
            asyncio.create_task(
                channel_gateway.notify_workflow_completed(
                    workflow_id=workflow.id,
                    run_id=str(run.id),
                    summary=sanitized_text,
                    status="COMPLETED",
                    origin_channel=origin_channel,
                    metadata=meta,
                )
            )
        except Exception:
            pass

        await self._resume_parent_from_child(
            session, workflow, run, sanitized_text
        )

    async def _run_deterministic_verification(
        self,
        session: AsyncSession,
        workflow: WorkflowModel,
        run: WorkflowRunModel,
        node: Dict[str, Any],
    ) -> None:
        """
        Execute a deterministic VerificationTask / verify_command without an LLM turn,
        feeding failures back to the Blackboard as `critique` with `last_verdict = 'REWORK'`
        and enforcing `max_iterations` to prevent infinite loops (Archon harness pattern).
        """
        import asyncio
        from app.mcp_gateway import mcp_gateway
        from app.schemas import ToolInvokeRequest
        from app.web_grounding import verify_deliverable_links

        nid = node["id"]
        verify_mode = node.get("verify_mode", "") or ""

        # Built-in deterministic web-link verification mode
        if verify_mode == "web_links":
            ctx = dict(run.context or {})
            initial_prompt = ctx.get("initial_prompt", "") or ""

            # Collect deliverable text from blackboard entries
            # The primary deliverable is typically the first non-operator entry
            primary_deliverable = ""
            research_section = ""

            try:
                stmt = select(BlackboardEntryModel).where(
                    BlackboardEntryModel.workflow_id == workflow.id,
                    BlackboardEntryModel.entry_type != "summary",
                    BlackboardEntryModel.agent_id != "operator",
                ).order_by(
                    BlackboardEntryModel.created_at.asc(),
                )
                entry_res = await session.execute(stmt)
                entries = list(entry_res.scalars().all())

                for ent in entries:
                    clean = (ent.content or "").strip()
                    if not clean:
                        continue
                    if "http://" in clean or "https://" in clean or "**Web Search Results:**" in clean:
                        research_section = clean
                    if not primary_deliverable:
                        primary_deliverable = clean
            except Exception as exc:
                logger.debug("Failed to fetch entries for web_links verification: %s", exc)

            # If we have a primary deliverable, verify its links
            if primary_deliverable:
                # Pull verified_urls from context
                verified_urls = ctx.get("verified_urls") or []
                # Also check metadata from entries for verified_urls
                try:
                    stmt2 = select(BlackboardEntryModel).where(
                        BlackboardEntryModel.workflow_id == workflow.id,
                        BlackboardEntryModel.entry_type != "summary",
                    )
                    entry_res2 = await session.execute(stmt2)
                    for ent in entry_res2.scalars().all():
                        emeta = ent.metadata_ or {}
                        entry_verified = emeta.get("verified_urls", []) or []
                        verified_urls.extend(entry_verified)
                except Exception:
                    pass

                result = verify_deliverable_links(
                    primary_deliverable, verified_urls=verified_urls, require_links=False
                )

                # Persist the outcome to the Blackboard
                session.add(
                    BlackboardEntryModel(
                        workflow_id=workflow.id,
                        task_id=str(run.id),
                        agent_id=node.get("agent_id") or "qa-tester",
                        entry_type="test_result" if result["passed"] else "critique",
                        content=(
                            f"Web link verification (verify_mode='web_links') "
                            f"{'PASSED' if result['passed'] else 'FAILED'}:\n"
                            f"Issues: {', '.join(result['issues']) if result['issues'] else 'none'}\n"
                            f"Report: {result['report']}"
                        ),
                        metadata_={"node_id": nid, "verify_mode": "web_links", "result": str(result["passed"])},
                    )
                )

                if result["passed"]:
                    ctx["last_verdict"] = "PASS"
                    run.context = ctx
                    await self.advance_from_node(session, workflow, run, nid, branch_outcome="PASS")
                    return
                else:
                    ctx["last_verdict"] = "FAIL"
                    run.context = ctx
                    run.status = "FAILED"
                    run.current_nodes = []
                    fail_summary = (
                        f"**Goal:** {initial_prompt}\n"
                        f"**Failed Gate:** `{nid}` (web_links verification) after 1 attempt.\n"
                        f"Issues: {'; '.join(result['issues'])}"
                    )
                    # Persist failure summary
                    session.add(
                        BlackboardEntryModel(
                            workflow_id=workflow.id,
                            task_id=str(run.id),
                            agent_id="workflow-engine",
                            entry_type="summary",
                            content=fail_summary,
                            metadata_={"run_id": str(run.id), "stage": "VerificationFailure"},
                        )
                    )
                    await self._publish_event(
                        {
                            "event": "workflow.verification_failed",
                            "workflow_id": workflow.id,
                            "run_id": str(run.id),
                            "node_id": nid,
                            "verification_mode": "web_links",
                            "issues": result["issues"],
                        }
                    )
                    return
            else:
                # No deliverable text found, treat as PASS (no links to verify)
                ctx["last_verdict"] = "PASS"
                run.context = ctx
                await self.advance_from_node(session, workflow, run, nid, branch_outcome="PASS")
                return

        # Original: bash_executor-based verification
        cmd = (node.get("verify_command") or node.get("command") or "").strip()
        if not cmd:
            await self.advance_from_node(session, workflow, run, nid, branch_outcome="PASS")
            return

        ctx = dict(run.context or {})
        retry_counts = dict(ctx.get("retry_counts") or {})
        attempt = int(retry_counts.get(nid, 0)) + 1
        max_iter = max(1, int(node.get("max_iterations") or 3))
        agent_id = node.get("agent_id") or "qa-tester"

        invoke_res = await mcp_gateway.invoke_tool(
            session,
            ToolInvokeRequest(
                agent_id=agent_id,
                workflow_id=workflow.id,
                task_id=str(run.id),
                tool_id="bash_executor",
                arguments={"command": cmd, "timeout": min(int(node.get("timeout") or 60), 60)},
                bypass_approval=bool(node.get("trusted_command", False)),
            ),
        )

        if invoke_res.status == "PENDING_APPROVAL":
            run.status = "AWAITING_APPROVAL"
            run.current_nodes = [nid]
            await self._publish_event(
                {
                    "event": "workflow.awaiting_approval",
                    "workflow_id": workflow.id,
                    "run_id": str(run.id),
                    "node_id": nid,
                    "ticket_id": invoke_res.ticket_id,
                }
            )
            return

        res_dict = invoke_res.result if isinstance(invoke_res.result, dict) else {}
        exit_code = int(res_dict.get("exit_code", 0 if invoke_res.status == "EXECUTED" else 1))
        output_text = (
            res_dict.get("stdout")
            or res_dict.get("stderr")
            or res_dict.get("output")
            or res_dict.get("error")
            or getattr(invoke_res, "error", None)
            or f"Tool status: {invoke_res.status}"
        ).strip()
        passed = exit_code == 0 and invoke_res.status == "EXECUTED"

        # Persist deterministic check outcome to the Blackboard for downstream context
        session.add(
            BlackboardEntryModel(
                workflow_id=workflow.id,
                task_id=str(run.id),
                agent_id=agent_id,
                entry_type="test_result" if passed else "critique",
                content=(
                    f"Deterministic check `{cmd}` (attempt {attempt}/{max_iter}) "
                    f"{'PASSED' if passed else f'FAILED (exit {exit_code})'}:\n{output_text[:1200]}"
                ),
                metadata_={"node_id": nid, "exit_code": exit_code, "attempt": attempt},
            )
        )

        if passed:
            retry_counts[nid] = 0
            ctx["retry_counts"] = retry_counts
            ctx["last_verdict"] = "PASS"
            run.context = ctx
            await self.advance_from_node(session, workflow, run, nid, branch_outcome="PASS")
            return

        retry_counts[nid] = attempt
        ctx["retry_counts"] = retry_counts

        if invoke_res.status == "BLOCKED_RBAC" or attempt >= max_iter:
            ctx["last_verdict"] = "FAIL_LIMIT"
            run.context = ctx
            run.status = "FAILED"
            run.current_nodes = []
            fail_summary = (
                f"**Goal:** {ctx.get('initial_prompt', workflow.id)}\n"
                f"**Failed Gate:** `{nid}` (`{cmd}`) after {attempt}/{max_iter} attempts.\n"
                f"**Last Error:** {output_text[:400]}"
            )
            await self._publish_event(
                {
                    "event": "workflow.failed",
                    "workflow_id": workflow.id,
                    "run_id": str(run.id),
                    "node_id": nid,
                    "status": "FAILED",
                    "summary": fail_summary,
                }
            )
            try:
                from app.channel_gateway import channel_gateway

                asyncio.create_task(
                    channel_gateway.notify_workflow_completed(
                        workflow_id=workflow.id,
                        run_id=str(run.id),
                        summary=fail_summary,
                        status="FAILED",
                        origin_channel=ctx.get("origin_channel"),
                        metadata={"node_id": nid},
                    )
                )
            except Exception:
                pass
            return

        ctx["last_verdict"] = "REWORK"
        run.context = ctx
        await self.advance_from_node(session, workflow, run, nid, branch_outcome="REWORK")

    async def prune_and_summarize_blackboard(
        self,
        session: AsyncSession,
        workflow_id: str,
        threshold: int = BLACKBOARD_PRUNE_THRESHOLD,
        keep_recent: int = BLACKBOARD_SUMMARY_KEEP_RECENT,
    ) -> Optional[BlackboardEntryModel]:
        """
        State Pruning Utility:
        Condenses older blackboard entries into a single `summary` entry when a workflow's
        debate thread exceeds `threshold`, preventing context window overflow.
        """
        stmt = (
            select(BlackboardEntryModel)
            .where(
                BlackboardEntryModel.workflow_id == workflow_id,
                BlackboardEntryModel.entry_type != "steering",
            )
            .order_by(BlackboardEntryModel.created_at.asc())
        )
        result = await session.execute(stmt)
        entries = list(result.scalars().all())

        if len(entries) <= threshold:
            return None

        to_prune = entries[:-keep_recent]
        digest_lines = [
            f"### Condensed Blackboard Digest ({len(to_prune)} prior artifacts)"
        ]
        for item in to_prune:
            snippet = item.content.strip().replace("\n", " ")[:240]
            digest_lines.append(
                f"- **[{item.entry_type.upper()}]** by `{item.agent_id}` (task `{item.task_id}`): {snippet}"
            )

        summary_entry = BlackboardEntryModel(
            workflow_id=workflow_id,
            task_id=f"prune-{uuid.uuid4().hex[:8]}",
            agent_id="state-pruner",
            entry_type="summary",
            content="\n".join(digest_lines),
            metadata_={
                "pruned_count": len(to_prune),
                "pruned_entry_ids": [str(e.id) for e in to_prune],
            },
        )
        session.add(summary_entry)

        prune_ids = [e.id for e in to_prune]
        await session.execute(
            delete(BlackboardEntryModel).where(
                BlackboardEntryModel.id.in_(prune_ids)
            )
        )
        await session.commit()
        await session.refresh(summary_entry)

        await self._publish_event(
            {
                "event": "blackboard.pruned",
                "workflow_id": workflow_id,
                "pruned_count": len(to_prune),
                "summary_entry_id": str(summary_entry.id),
            }
        )
        return summary_entry

    async def _publish_event(self, payload: Dict[str, Any]) -> None:
        payload.setdefault(
            "timestamp", datetime.now(timezone.utc).isoformat()
        )
        redis_client = get_redis()
        await redis_client.publish(REDIS_EVENTS_CHANNEL, json.dumps(payload))


def _xml_escape(val: str) -> str:
    return (
        str(val)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _infer_agent_from_name(name: str) -> str:
    lowered = name.lower()
    if "research" in lowered or "arch" in lowered or "spec" in lowered:
        return "architect"
    if "sec" in lowered or "audit" in lowered or "review" in lowered:
        return "sec-auditor"
    if "test" in lowered or "qa" in lowered:
        return "qa-tester"
    return "coder"


workflow_engine = WorkflowEngine()


async def preflight_check_workflow(
    session: AsyncSession,
    workflow_id: str,
    required_capabilities: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return await workflow_engine.preflight_check_workflow(
        session,
        workflow_id,
        required_capabilities=required_capabilities,
    )
