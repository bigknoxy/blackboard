import React from "react";
import BpmnEditor from "./BpmnEditor";
import { SurfaceCard, StatusBadge, SectionHeader } from "./ui/Primitives";

export default function WorkflowsPanel({
  workflows = [],
  selectedWorkflowId,
  onSelectWorkflow,
  currentWorkflow,
  onWorkflowUpdated,
  onWorkflowTriggered,
  onNewWorkflow,
  preflightReady = true,
}) {
  return (
    <div className="space-y-4 w-full max-w-full min-w-0">
      <SurfaceCard className="min-w-0">
        <div className="flex flex-col gap-3 min-w-0 w-full">
          <div className="min-w-0 w-full">
            <select
              aria-label="Select Workflow"
              data-testid="workflow-tab-selector"
              value={selectedWorkflowId}
              onChange={(e) => onSelectWorkflow && onSelectWorkflow(e.target.value)}
              className="min-h-[44px] w-full max-w-full min-w-0 truncate bg-slate-800 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-slate-200"
            >
              {workflows.map((w) => (
                <option key={w.id} value={w.id}>
                  {w.name} ({w.id})
                </option>
              ))}
            </select>
          </div>
          <div className="flex flex-wrap items-center gap-2 min-w-0">
            <StatusBadge tone="indigo">
              {currentWorkflow?.state_graph?.nodes?.length || 0} nodes
            </StatusBadge>
            <StatusBadge tone={preflightReady ? "emerald" : "amber"}>
              Preflight: {preflightReady ? "Ready" : "Needs Attention"}
            </StatusBadge>
            <button
              type="button"
              onClick={onNewWorkflow}
              className="min-h-[44px] px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-800 text-slate-200 text-xs font-semibold"
            >
              + New Workflow
            </button>
          </div>
        </div>
      </SurfaceCard>
      <BpmnEditor
        workflow={currentWorkflow}
        onWorkflowUpdated={onWorkflowUpdated}
        onWorkflowTriggered={onWorkflowTriggered}
      />
    </div>
  );
}