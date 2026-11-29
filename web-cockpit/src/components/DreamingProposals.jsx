import React, { useEffect, useState } from "react";
import { api } from "../api";
import { SurfaceCard, StatusBadge, SectionHeader } from "./ui/Primitives";

export default function DreamingProposals() {
  const [proposals, setProposals] = useState([]);
  const [running, setRunning] = useState(false);

  async function load() {
    try {
      const list = await api.listDreamProposals();
      setProposals(list || []);
    } catch {
      setProposals([]);
    }
  }

  useEffect(() => {
    load();
  }, []);

  async function runDream() {
    setRunning(true);
    try {
      await api.triggerDreamPass({});
      await load();
    } finally {
      setRunning(false);
    }
  }

  return (
    <SurfaceCard className="space-y-4">
      <SectionHeader
        title="Dreaming Proposals"
        action={
          <button
            type="button"
            onClick={runDream}
            disabled={running}
            className="min-h-[44px] px-4 py-2 rounded-lg bg-indigo-600 text-white text-sm font-semibold"
          >
            {running ? "Running..." : "Run Dream Analysis"}
          </button>
        }
      />
      <div className="flex items-center gap-2">
        <StatusBadge tone="slate">{proposals.length} proposals</StatusBadge>
      </div>
      <ul className="space-y-2">
        {proposals.map((p, i) => (
          <li key={p.id || i} className="rounded-lg border border-slate-800 bg-slate-950 p-3 text-sm text-slate-300">
            {p.summary || p.content || JSON.stringify(p)}
          </li>
        ))}
        {proposals.length === 0 && (
          <li className="text-slate-500 text-sm">No proposals yet.</li>
        )}
      </ul>
    </SurfaceCard>
  );
}