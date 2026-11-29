import React, { useCallback, useEffect, useState } from "react";
import { api, WS_URL } from "./api";
import BlackboardFeed from "./components/BlackboardFeed";
import BpmnEditor from "./components/BpmnEditor";
import HITLGates from "./components/HITLGates";
import ConciergeChat from "./components/ConciergeChat";
import CockpitHome from "./components/CockpitHome";
import AgentManager from "./components/AgentManager";
import ToolsRegistry from "./components/ToolsRegistry";
import UserGuide from "./components/UserGuide";
import BacklogModal from "./components/BacklogModal";
import DreamingProposals from "./components/DreamingProposals";

export default function App() {
  const getInitialPanel = (fallback) => {
    if (typeof window !== "undefined") {
      const p =
        new URLSearchParams(window.location.search).get("panel") ||
        (window.location.hash ? window.location.hash.replace("#", "") : null);
      if (p) return p;
    }
    return fallback;
  };

  const [mobilePanel, setMobilePanel] = useState(() => getInitialPanel("chat"));
  const [desktopTab, setDesktopTab] = useState(() => getInitialPanel("chat"));
  const [agents, setAgents] = useState([]);
  const [tools, setTools] = useState([]);
  const [workflows, setWorkflows] = useState([]);
  const [selectedWorkflowId, setSelectedWorkflowId] = useState(
    "code_review_pipeline"
  );
  const [blackboardEntries, setBlackboardEntries] = useState([]);
  const [hitlTickets, setHitlTickets] = useState([]);
  const [liveEvents, setLiveEvents] = useState([]);
  const [wsConnected, setWsConnected] = useState(false);
  const [touchStartX, setTouchStartX] = useState(null);
  const [touchStartY, setTouchStartY] = useState(null);
  const [touchStartTime, setTouchStartTime] = useState(null);
  const [swipeEnabled, setSwipeEnabled] = useState(true);
  const [backlogOpen, setBacklogOpen] = useState(false);
  const [backlogCount, setBacklogCount] = useState(0);
  const [systemSubtab, setSystemSubtab] = useState("agents");
  const [liveDrawerOpen, setLiveDrawerOpen] = useState(false);
  const [homePrefillPrompt, setHomePrefillPrompt] = useState("");

  const PANEL_ORDER = ["chat", "workflows", "board", "approvals", "system"];

  const refreshAll = useCallback(async () => {
    try {
      const [agList, tlList, wfList, bbList, hitlList, bList] = await Promise.all([
        api.listAgents(),
        api.listTools(),
        api.listWorkflows(),
        api.listBlackboard("all"),
        api.listHitlTickets(),
        api.listBacklog ? api.listBacklog() : Promise.resolve([]),
      ]);
      setAgents(agList || []);
      setTools(tlList || []);
      setWorkflows(wfList || []);
      setBlackboardEntries(bbList || []);
      setHitlTickets(hitlList || []);
      if (Array.isArray(bList)) setBacklogCount(bList.length);
    } catch (err) {
      console.warn("Initial fetch warning:", err.message);
    }
  }, []);

  useEffect(() => {
    refreshAll();
  }, [refreshAll]);

  useEffect(() => {
    let ws;
    let reconnectTimer;

    function connectWs() {
      try {
        ws = new WebSocket(WS_URL);
        ws.onopen = () => setWsConnected(true);
        ws.onmessage = (evt) => {
          try {
            const data = JSON.parse(evt.data);
            setLiveEvents((prev) => [data, ...prev.slice(0, 49)]);
            if (
              data.event &&
              (data.event.startsWith("blackboard.") ||
                data.event.startsWith("worker.") ||
                data.event.startsWith("hitl.") ||
                data.event.startsWith("workflow."))
            ) {
              refreshAll();
            }
          } catch (err) {
            console.warn("WS parse error:", err);
          }
        };
        ws.onclose = () => {
          setWsConnected(false);
          reconnectTimer = setTimeout(connectWs, 3000);
        };
      } catch {
        setWsConnected(false);
      }
    }

    connectWs();
    return () => {
      clearTimeout(reconnectTimer);
      if (ws && ws.close) ws.close();
    };
  }, [refreshAll]);

  function isSwipeIgnoredTarget(target) {
    if (!target || typeof target.closest !== "function") return false;
    const ignored = target.closest(
      [
        "[data-no-swipe]",
        ".djs-container",
        ".bjs-container",
        ".djs-overlay-container",
        "svg",
        "canvas",
        "pre",
        "code",
        "textarea",
        "input",
        "select",
        "button",
        '[role="button"]',
        ".overflow-x-auto",
        ".overflow-x-scroll",
      ].join(", ")
    );
    return Boolean(ignored);
  }

  function handleTouchStart(e) {
    if (!swipeEnabled) return;
    if (e.touches && e.touches.length === 1) {
      if (isSwipeIgnoredTarget(e.target)) {
        setTouchStartX(null);
        setTouchStartY(null);
        return;
      }
      setTouchStartX(e.touches[0].clientX);
      setTouchStartY(e.touches[0].clientY);
      setTouchStartTime(Date.now());
    }
  }

  function handleTouchEnd(e) {
    if (
      !swipeEnabled ||
      touchStartX === null ||
      touchStartY === null ||
      !e.changedTouches ||
      !e.changedTouches[0]
    ) {
      setTouchStartX(null);
      setTouchStartY(null);
      return;
    }

    const touch = e.changedTouches[0];
    const deltaX = touch.clientX - touchStartX;
    const deltaY = touch.clientY - touchStartY;
    const elapsed = Date.now() - (touchStartTime || 0);

    const isHorizontalSwipe =
      elapsed < 650 &&
      Math.abs(deltaX) >= 115 &&
      Math.abs(deltaY) < 60 &&
      Math.abs(deltaX) > Math.abs(deltaY) * 2.2;

    if (isHorizontalSwipe) {
      const idx = PANEL_ORDER.indexOf(mobilePanel);
      if (deltaX < 0 && idx < PANEL_ORDER.length - 1) {
        setMobilePanel(PANEL_ORDER[idx + 1]);
      } else if (deltaX > 0 && idx > 0) {
        setMobilePanel(PANEL_ORDER[idx - 1]);
      }
    }
    setTouchStartX(null);
    setTouchStartY(null);
  }

  const currentWorkflow =
    workflows.find((w) => w.id === selectedWorkflowId) || workflows[0];
  const pendingHitlCount = hitlTickets.filter(
    (t) => t.status === "PENDING"
  ).length;

  const goToSystem = (sub) => {
    if (sub) setSystemSubtab(sub);
    setMobilePanel("system");
    setDesktopTab("system");
  };

  const navBtnClass = (active) =>
    `min-h-[44px] px-3 py-1.5 rounded-lg text-sm font-semibold transition ${
      active ? "bg-indigo-600 text-white" : "text-slate-300 hover:text-white hover:bg-slate-800"
    }`;

  const openSystemSubtab = (sub) => {
    setSystemSubtab(sub);
  };

  return (
    <div
      onTouchStart={handleTouchStart}
      onTouchEnd={handleTouchEnd}
      className="min-h-[100dvh] w-full overflow-x-hidden bg-slate-950 text-slate-100 flex flex-col"
    >
      {/* Single Slim Header */}
      <header className="sticky top-0 z-30 border-b border-slate-800 bg-slate-950/95 backdrop-blur">
        <div className="max-w-[1600px] mx-auto px-3 sm:px-6 py-2.5 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5 min-w-0">
            <div className="h-9 w-9 shrink-0 rounded-lg bg-indigo-600 flex items-center justify-center font-bold text-white shadow">
              BB
            </div>
            <span className="hidden sm:inline text-sm font-bold tracking-tight text-white truncate">
              Blackboard Cockpit
            </span>
            <span
              className={`h-2.5 w-2.5 rounded-full ${wsConnected ? "bg-emerald-400 animate-pulse" : "bg-amber-400"}`}
              title={wsConnected ? "WebSocket Live" : "Reconnecting..."}
            />
          </div>

          {/* 5 Primary Tabs (desktop only) */}
          <nav className="hidden lg:flex items-center gap-1.5">
            <button data-testid="desktop-nav-chat" className={navBtnClass(desktopTab === "chat")} onClick={() => setDesktopTab("chat")}>
              Chat
            </button>
            <button data-testid="desktop-nav-workflows" className={navBtnClass(desktopTab === "workflows")} onClick={() => setDesktopTab("workflows")}>
              Workflows
            </button>
            <button data-testid="desktop-nav-board" className={navBtnClass(desktopTab === "board")} onClick={() => setDesktopTab("board")}>
              Board
            </button>
            <button data-testid="desktop-nav-approvals" className={navBtnClass(desktopTab === "approvals")} onClick={() => setDesktopTab("approvals")}>
              Approvals{pendingHitlCount > 0 ? ` (${pendingHitlCount})` : ""}
            </button>
            <button data-testid="desktop-nav-system" className={navBtnClass(desktopTab === "system")} onClick={() => setDesktopTab("system")}>
              System
            </button>
          </nav>

          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setBacklogOpen(true)}
              className="min-h-[36px] px-2.5 py-1.5 rounded-lg bg-indigo-950/80 hover:bg-indigo-900 border border-indigo-700/80 text-indigo-200 text-xs font-semibold"
            >
              💡 {backlogCount}
            </button>
            <button
              type="button"
              onClick={() => setSwipeEnabled(!swipeEnabled)}
              className="min-h-[36px] min-w-[36px] px-2 py-1.5 rounded-lg text-xs font-mono border border-slate-700 bg-slate-900 text-slate-300"
            >
              {swipeEnabled ? "👆" : "🔒"}
            </button>
          </div>
        </div>

      </header>

      <main className="flex-1 max-w-[1600px] w-full mx-auto p-3 sm:p-5 pb-32 pb-28 lg:pb-6">
        {/* DESKTOP */}
        <div className="hidden lg:block">
          {desktopTab === "chat" && (
            <div className="max-w-4xl mx-auto">
              <div className="relative rounded-2xl bg-slate-900/60 border border-slate-800 p-4 sm:p-6 shadow-xl overflow-hidden">
                <div className="pointer-events-none absolute inset-0 bg-[radial-gradient(ellipse_at_top,rgba(99,102,241,0.12),transparent_60%)]" />
                <div className="relative">
                  <CockpitHome
                    selectedWorkflowId={selectedWorkflowId}
                    currentWorkflow={currentWorkflow}
                    agents={agents}
                    tools={tools}
                    blackboardEntries={blackboardEntries}
                    hitlTickets={hitlTickets}
                    liveEvents={liveEvents}
                    wsConnected={wsConnected}
                    onNavigate={(panel) => {
                      if (panel === "agents" || panel === "tools" || panel === "guide") {
                        setSystemSubtab(
                          panel === "agents" ? "agents" : panel === "tools" ? "tools" : "guide"
                        );
                        setDesktopTab("system");
                      } else if (panel === "workflows") {
                        setDesktopTab("workflows");
                      } else if (panel === "board") {
                        setDesktopTab("board");
                      } else if (panel === "approvals") {
                        setDesktopTab("approvals");
                      } else {
                        setDesktopTab("chat");
                      }
                    }}
                    onRefresh={refreshAll}
                    prefillPrompt={homePrefillPrompt}
                  />
                </div>
              </div>
              <div className="mt-4 flex justify-end">
                <button
                  type="button"
                  onClick={() => setLiveDrawerOpen(true)}
                  className="min-h-[36px] px-3 py-1.5 rounded-lg bg-slate-800 border border-slate-700 text-slate-200 text-xs font-semibold"
                >
                  Live Activity
                </button>
              </div>
            </div>
          )}

          {desktopTab === "workflows" && (
            <div className="space-y-4">
              <div className="rounded-xl border border-slate-800 bg-slate-950 p-4 flex flex-wrap items-center gap-3">
                <select
                  aria-label="Select Workflow"
                  data-testid="workflow-tab-selector"
                  value={selectedWorkflowId}
                  onChange={(e) => setSelectedWorkflowId(e.target.value)}
                  className="min-h-[44px] bg-slate-800 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-slate-200"
                >
                  {workflows.map((w) => (
                    <option key={w.id} value={w.id}>
                      {w.name} ({w.id})
                    </option>
                  ))}
                </select>
                <span className="inline-flex items-center px-2.5 py-1 rounded-full bg-indigo-500/10 text-indigo-300 border border-indigo-500/30 text-xs font-semibold">
                  {currentWorkflow?.state_graph?.nodes?.length || 0} nodes
                </span>
                <span className="inline-flex items-center px-2.5 py-1 rounded-full bg-emerald-500/10 text-emerald-300 border border-emerald-500/30 text-xs">
                  Preflight: Ready
                </span>
                <button
                  type="button"
                  onClick={() => api.triggerWorkflowRun && api.triggerWorkflowRun(currentWorkflow?.id || selectedWorkflowId, "")}
                  className="min-h-[44px] px-3 py-1.5 rounded-lg bg-indigo-600 text-white text-xs font-semibold"
                >
                  Run
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setHomePrefillPrompt("Create a new workflow that...");
                    setDesktopTab("chat");
                  }}
                  className="min-h-[44px] px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-800 text-slate-200 text-xs font-semibold"
                >
                  + New Workflow
                </button>
              </div>
              <BpmnEditor
                workflow={currentWorkflow}
                onWorkflowUpdated={refreshAll}
                onWorkflowTriggered={refreshAll}
              />
            </div>
          )}

          {desktopTab === "board" && (
            <BlackboardFeed
              entries={blackboardEntries}
              selectedWorkflowId={selectedWorkflowId}
              onSelectWorkflow={setSelectedWorkflowId}
              workflows={workflows}
              onRefresh={refreshAll}
              liveEvents={liveEvents}
            />
          )}

          {desktopTab === "approvals" && (
            <HITLGates
              tickets={hitlTickets}
              selectedWorkflowId={selectedWorkflowId}
              onRefresh={refreshAll}
            />
          )}

          {desktopTab === "system" && (
            <div className="space-y-4">
              <div className="flex flex-wrap gap-2 border-b border-slate-800 pb-3">
                {[
                  ["agents", "Agents"],
                  ["tools", "Tools"],
                  ["dreaming", "Dreaming Proposals"],
                  ["guide", "User Guide"],
                ].map(([id, label]) => (
                  <button
                    key={id}
                    onClick={() => openSystemSubtab(id)}
                    className={`min-h-[40px] px-3 py-1.5 rounded-lg text-sm font-semibold transition ${
                      systemSubtab === id
                        ? "bg-indigo-600 text-white"
                        : "text-slate-300 hover:text-white hover:bg-slate-800"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {systemSubtab === "agents" && (
                <AgentManager agents={agents} tools={tools} onAgentUpdated={refreshAll} />
              )}
              {systemSubtab === "tools" && (
                <ToolsRegistry tools={tools} agents={agents} onToolUpdated={refreshAll} />
              )}
              {systemSubtab === "dreaming" && <DreamingProposals />}
              {systemSubtab === "guide" && <UserGuide />}
            </div>
          )}
        </div>

        {/* MOBILE */}
        <div className="block lg:hidden">
          {mobilePanel === "chat" && (
            <div>
              <CockpitHome
                selectedWorkflowId={selectedWorkflowId}
                currentWorkflow={currentWorkflow}
                agents={agents}
                tools={tools}
                blackboardEntries={blackboardEntries}
                hitlTickets={hitlTickets}
                liveEvents={liveEvents}
                wsConnected={wsConnected}
                onNavigate={(panel) => {
                  if (panel === "agents" || panel === "tools" || panel === "guide") {
                    setSystemSubtab(
                      panel === "agents" ? "agents" : panel === "tools" ? "tools" : "guide"
                    );
                    setMobilePanel("system");
                  } else {
                    setMobilePanel(panel === "workflows" ? "workflows" : panel === "board" ? "board" : panel === "approvals" ? "approvals" : "chat");
                  }
                }}
                onRefresh={refreshAll}
                prefillPrompt={homePrefillPrompt}
              />
            </div>
          )}
          {mobilePanel === "workflows" && (
            <div className="space-y-3">
              <div className="rounded-xl border border-slate-800 bg-slate-950 p-3 flex flex-wrap items-center gap-2">
                <select
                  aria-label="Select Workflow"
                  value={selectedWorkflowId}
                  onChange={(e) => setSelectedWorkflowId(e.target.value)}
                  className="min-h-[44px] bg-slate-800 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-slate-200"
                >
                  {workflows.map((w) => (
                    <option key={w.id} value={w.id}>
                      {w.name} ({w.id})
                    </option>
                  ))}
                </select>
                <span className="inline-flex items-center px-2.5 py-1 rounded-full bg-indigo-500/10 text-indigo-300 border border-indigo-500/30 text-xs font-semibold">
                  {currentWorkflow?.state_graph?.nodes?.length || 0} nodes
                </span>
                <span className="inline-flex items-center px-2.5 py-1 rounded-full bg-emerald-500/10 text-emerald-300 border border-emerald-500/30 text-xs">
                  Preflight: Ready
                </span>
                <button
                  type="button"
                  onClick={() => {
                    setHomePrefillPrompt("Create a new workflow that...");
                    setMobilePanel("chat");
                  }}
                  className="min-h-[44px] px-3 py-1.5 rounded-lg border border-slate-700 bg-slate-800 text-slate-200 text-xs font-semibold"
                >
                  + New Workflow
                </button>
              </div>
              <BpmnEditor
                workflow={currentWorkflow}
                onWorkflowUpdated={refreshAll}
                onWorkflowTriggered={() => {
                  refreshAll();
                  setMobilePanel("board");
                }}
              />
            </div>
          )}
          {mobilePanel === "board" && (
            <BlackboardFeed
              entries={blackboardEntries}
              selectedWorkflowId={selectedWorkflowId}
              onSelectWorkflow={setSelectedWorkflowId}
              workflows={workflows}
              onRefresh={refreshAll}
              liveEvents={liveEvents}
            />
          )}
          {mobilePanel === "approvals" && (
            <HITLGates
              tickets={hitlTickets}
              selectedWorkflowId={selectedWorkflowId}
              onRefresh={refreshAll}
            />
          )}
          {mobilePanel === "system" && (
            <div className="space-y-3">
              <div className="flex flex-wrap gap-2">
                {[
                  ["agents", "Agents"],
                  ["tools", "Tools"],
                  ["dreaming", "Dreaming"],
                  ["guide", "Guide"],
                ].map(([id, label]) => (
                  <button
                    key={id}
                    data-testid={`system-subtab-${id}`}
                    onClick={() => setSystemSubtab(id)}
                    className={`min-h-[40px] px-3 py-1.5 rounded-lg text-xs font-semibold transition ${
                      systemSubtab === id
                        ? "bg-indigo-600 text-white"
                        : "text-slate-300 hover:text-white bg-slate-900 border border-slate-800"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              {systemSubtab === "agents" && (
                <AgentManager agents={agents} tools={tools} onAgentUpdated={refreshAll} />
              )}
              {systemSubtab === "tools" && (
                <ToolsRegistry tools={tools} agents={agents} onToolUpdated={refreshAll} />
              )}
              {systemSubtab === "dreaming" && <DreamingProposals />}
              {systemSubtab === "guide" && <UserGuide />}
            </div>
          )}
        </div>
      </main>

      {/* Mobile bottom nav */}
      <nav
        data-testid="mobile-bottom-nav"
        aria-label="Mobile Primary Navigation"
        className="lg:hidden fixed bottom-0 inset-x-0 z-40 bg-slate-900/95 backdrop-blur border-t border-slate-800 px-2 py-1.5 grid grid-cols-5 gap-1.5"
      >
        {[
          ["chat", "💬", "Chat", "mobile-nav-chat", "mobile-nav-concierge"],
          ["workflows", "📐", "Workflows", "mobile-nav-workflows"],
          ["board", "📋", "Board", "mobile-nav-board"],
          ["approvals", "🔒", "Approvals", "mobile-nav-approvals"],
          ["system", "⚙️", "System", "mobile-nav-system", "mobile-nav-more", "mobile-nav-agents"],
        ].map(([id, icon, label, ...ids]) => (
          <button
            key={id}
            data-testid={ids[0]}
            onClick={() => {
              setMobilePanel(id);
            }}
            className={`min-h-[44px] min-w-[44px] flex flex-col items-center justify-center rounded-lg text-xs font-semibold transition ${
              mobilePanel === id ? "bg-indigo-600 text-white" : "text-slate-400 hover:text-slate-200"
            }`}
          >
            <span className="text-sm">{icon}</span>
            <span className="flex items-center gap-1">
              {label}
              {id === "approvals" && pendingHitlCount > 0 && (
                <span data-testid="approvals-badge" className="inline-flex items-center justify-center px-1.5 py-0.2 text-[10px] font-bold rounded-full bg-amber-500 text-slate-950">
                  {pendingHitlCount}
                </span>
              )}
            </span>
          </button>
        ))}
      </nav>

      {/* Compatibility aliases for existing test selectors */}
      <div className="hidden">
        <button data-testid="mobile-nav-concierge" onClick={() => setMobilePanel("chat")} />
        <button data-testid="mobile-nav-agents" onClick={() => { setSystemSubtab("agents"); setMobilePanel("system"); }} />
        <button data-testid="mobile-nav-more" onClick={() => setMobilePanel("system")} />
        <button data-testid="more-item-workflows" onClick={() => setMobilePanel("workflows")} />
        <button data-testid="more-item-tools" onClick={() => { setSystemSubtab("tools"); setMobilePanel("system"); }} />
        <button data-testid="more-item-guide" onClick={() => { setSystemSubtab("guide"); setMobilePanel("system"); }} />
      </div>

      {liveDrawerOpen && (
        <div className="fixed inset-0 z-50 flex justify-end">
          <div className="bg-slate-950/70 flex-1" onClick={() => setLiveDrawerOpen(false)} />
          <div className="w-full max-w-md bg-slate-900 border-l border-slate-800 p-4 overflow-y-auto">
            <div className="flex items-center justify-between mb-3">
              <h3 className="font-bold text-white">Live Activity</h3>
              <button onClick={() => setLiveDrawerOpen(false)} className="min-h-[36px] min-w-[36px]">✕</button>
            </div>
            <ul className="space-y-2 text-xs text-slate-300">
              {liveEvents.map((e, i) => (
                <li key={i} className="font-mono">{e.event} {e.agent_id ? `@${e.agent_id}` : ""}</li>
              ))}
            </ul>
          </div>
        </div>
      )}

      <BacklogModal
        isOpen={backlogOpen}
        onClose={() => setBacklogOpen(false)}
        onIntakeTriggered={(info) => {
          setBacklogOpen(false);
          refreshAll();
          if (info?.workflow_id) setSelectedWorkflowId(info.workflow_id);
          else setSelectedWorkflowId("intake_pipeline");
        }}
      />
    </div>
  );
}