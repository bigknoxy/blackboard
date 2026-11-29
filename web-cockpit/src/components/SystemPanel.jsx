import React from "react";
import AgentManager from "./AgentManager";
import ToolsRegistry from "./ToolsRegistry";
import DreamingProposals from "./DreamingProposals";
import UserGuide from "./UserGuide";
import { SurfaceCard, SegmentedControl } from "./ui/Primitives";

const SUBTAB_OPTIONS = [
  { value: "agents", label: "Agents", dataTestId: "system-subtab-agents" },
  { value: "tools", label: "Tools", dataTestId: "system-subtab-tools" },
  { value: "dreaming", label: "Dreaming", dataTestId: "system-subtab-dreaming" },
  { value: "guide", label: "Guide", dataTestId: "system-subtab-guide" },
];

export default function SystemPanel({
  systemSubtab = "agents",
  onSubtabChange,
  agents = [],
  tools = [],
  onAgentUpdated,
  onToolUpdated,
}) {
  return (
    <div className="space-y-4 w-full max-w-full min-w-0">
      <SegmentedControl
        ariaLabel="System sub-views"
        options={SUBTAB_OPTIONS}
        value={systemSubtab}
        onChange={(v) => onSubtabChange && onSubtabChange(v)}
      />
      {systemSubtab === "agents" && (
        <AgentManager agents={agents} tools={tools} onAgentUpdated={onAgentUpdated} />
      )}
      {systemSubtab === "tools" && (
        <ToolsRegistry tools={tools} agents={agents} onToolUpdated={onToolUpdated} />
      )}
      {systemSubtab === "dreaming" && <DreamingProposals />}
      {systemSubtab === "guide" && <UserGuide />}
    </div>
  );
}