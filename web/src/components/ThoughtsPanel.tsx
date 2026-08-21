"use client";

import { useState } from "react";
import type { ChatThoughts, ThoughtStepData } from "@/lib/types";

function Step({ step }: { step: ThoughtStepData }) {
  const body = <><span className="ts-icon">{step.icon}</span><span className="ts-body"><span className="ts-name">{step.name}</span>{step.name && step.args ? " " : ""}<span className="ts-args">{step.args || step.raw}</span>{step.status && <span className="ts-status">{step.status}</span>}</span></>;
  return (step.output || (step.kind === "tool" && step.args)) ? <details className={`thought-step kind-${step.kind} ${step.status === "running" ? "running" : ""}`}><summary>{body}</summary><div className="ts-detail">{step.args && <pre className="ts-args-block">{step.args}</pre>}{step.output && <pre className="ts-output">{step.output}</pre>}</div></details> :
    <div className={`thought-step kind-${step.kind} ${step.status === "running" ? "running" : ""}`}>{body}</div>;
}

export function ThoughtsPanel({ thoughts }: { thoughts: ChatThoughts }) {
  const [open, setOpen] = useState(true);
  const label = thoughts.live ? "Working…" : "Activity";
  const meta = thoughts.steps.length ? `${thoughts.steps.length} step${thoughts.steps.length === 1 ? "" : "s"}` : "";
  return <div className={`thoughts${open ? " open" : ""}${thoughts.live ? " live" : ""}`}>
    <button type="button" className="thoughts-toggle" aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="thoughts-spinner" aria-hidden="true"/><span className="thoughts-label">{label}</span><span className="thoughts-meta">{meta}</span><span className="thoughts-chevron" aria-hidden="true">▾</span>
    </button>
    <div className="thoughts-panel"><div className="thoughts-steps">{thoughts.steps.map((step, i) => <Step key={`${i}-${step.raw}`} step={step}/>)}</div></div>
  </div>;
}
