import type { ReactNode } from "react";

export function Panel(props: { title: string; right?: ReactNode; className?: string; children: ReactNode }) {
  return (
    <section className={`panel ${props.className ?? ""}`}>
      <header className="panel-head">
        <h2>{props.title}</h2>
        {props.right ? <div className="panel-right">{props.right}</div> : null}
      </header>
      {props.children}
    </section>
  );
}

export function Stat(props: { label: string; value: ReactNode; tone?: "ok" | "warn" | "bad" | "muted"; sub?: ReactNode }) {
  return (
    <div className="stat">
      <div className="stat-label">{props.label}</div>
      <div className={`stat-value tone-${props.tone ?? "plain"}`}>{props.value}</div>
      {props.sub ? <div className="stat-sub">{props.sub}</div> : null}
    </div>
  );
}

export function Pill(props: { tone: "ok" | "warn" | "bad" | "muted"; children: ReactNode; title?: string }) {
  return (
    <span className={`pill pill-${props.tone}`} title={props.title}>
      <span className="dot" />
      {props.children}
    </span>
  );
}
