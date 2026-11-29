import React from "react";
import { SurfaceCard, StatusBadge } from "./ui/Primitives";

export default function LiveActivityDrawer({ open, onClose, liveEvents = [] }) {
  if (!open) return null;
  return (
    <div className="fixed inset-0 z-50 flex justify-end">
      <div className="bg-slate-950/70 flex-1" onClick={onClose} />
      <div className="w-full max-w-md bg-slate-900 border-l border-slate-800 p-4 overflow-y-auto">
        <div className="flex items-center justify-between mb-3">
          <div className="flex items-center gap-2">
            <h3 className="font-bold text-white">Live Activity</h3>
            <StatusBadge tone="emerald">{liveEvents.length}</StatusBadge>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="min-h-[44px] min-w-[44px] px-2 py-1.5 rounded-lg text-slate-300 hover:text-white"
          >
            ✕
          </button>
        </div>
        <SurfaceCard padding="p-3">
          <ul className="space-y-2 text-xs text-slate-300">
            {liveEvents.map((e, i) => (
              <li key={i} className="font-mono min-w-0 truncate">
                {e.event} {e.agent_id ? `@${e.agent_id}` : ""}
              </li>
            ))}
            {liveEvents.length === 0 && (
              <li className="text-slate-500">No live events yet.</li>
            )}
          </ul>
        </SurfaceCard>
      </div>
    </div>
  );
}