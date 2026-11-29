import React from "react";

const toneStyles = {
  indigo: "bg-indigo-500/10 text-indigo-300 border-indigo-500/30",
  emerald: "bg-emerald-500/10 text-emerald-300 border-emerald-500/30",
  amber: "bg-amber-500/10 text-amber-300 border-amber-500/30",
  rose: "bg-rose-500/10 text-rose-300 border-rose-500/30",
  slate: "bg-slate-500/10 text-slate-300 border-slate-500/30",
};

export function SurfaceCard({ children, className = "", padding = "p-4", ...props }) {
  return (
    <div
      className={`rounded-2xl border border-slate-800/80 bg-slate-900/70 backdrop-blur-sm min-w-0 max-w-full overflow-hidden ${padding} ${className}`}
      {...props}
    >
      {children}
    </div>
  );
}

export function StatusBadge({ children, tone = "slate", className = "" }) {
  const toneClass = toneStyles[tone] || toneStyles.slate;
  return (
    <span
      className={`inline-flex items-center text-xs font-medium px-2.5 py-1 rounded-full border ${toneClass} ${className}`}
    >
      {children}
    </span>
  );
}

export function SegmentedControl({ options, value, onChange, ariaLabel, className = "" }) {
  return (
    <div
      role="radiogroup"
      aria-label={ariaLabel}
      className={`inline-flex flex-wrap items-center gap-1 rounded-xl border border-slate-800 bg-slate-900/60 p-1 ${className}`}
    >
      {options.map((opt) => {
        const active = opt.value === value;
        return (
          <button
            key={opt.value}
            type="button"
            role="radio"
            aria-checked={active}
            data-testid={opt.dataTestId || opt.testId}
            onClick={() => onChange && onChange(opt.value)}
            className={`min-h-[44px] px-3 py-1.5 rounded-lg text-xs font-semibold transition ${
              active
                ? "bg-indigo-600 text-white"
                : "text-slate-300 hover:text-white hover:bg-slate-800"
            }`}
            title={opt.title || opt.label}
          >
            {opt.label}
          </button>
        );
      })}
    </div>
  );
}

export function SectionHeader({ title, subtitle, action, className = "" }) {
  return (
    <div className={`flex flex-wrap items-start justify-between gap-2 ${className}`}>
      <div className="min-w-0">
        <h2 className="text-lg font-bold text-white">{title}</h2>
        {subtitle ? <p className="text-xs text-slate-400 mt-0.5">{subtitle}</p> : null}
      </div>
      {action ? <div className="shrink-0">{action}</div> : null}
    </div>
  );
}

export default { SurfaceCard, StatusBadge, SegmentedControl, SectionHeader };