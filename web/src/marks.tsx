import { Stage, Task } from "./api";

const SHAPES = {
  stop: <rect x="4" y="4" width="8" height="8" rx="1.5" fill="currentColor" />,
  terminal: <path d="m3 4.5 3.5 3.5L3 11.5M8 12h5" />,
  left: <><rect x="1.5" y="2.5" width="13" height="11" rx="2" /><path d="M6 2.5v11" /></>,
  right: <><rect x="1.5" y="2.5" width="13" height="11" rx="2" /><path d="M10 2.5v11" /></>,
  out: <path d="M6.5 3.5h-3v9h9v-3M9 3h4v4M13 3 7.5 8.5" />,
  expand: <path d="M9.5 2.5h4v4M13.5 2.5 9 7M6.5 13.5h-4v-4M2.5 13.5 7 9" />,
  shrink: <path d="M13 7H9V3M9 7l4.5-4.5M3 9h4v4M7 9l-4.5 4.5" />,
  more: <path d="M3.5 8h.01M8 8h.01M12.5 8h.01" strokeWidth="2.4" />,
  down: <path d="m4.5 6.5 3.5 3.5 3.5-3.5" />,
  tick: <path d="m3.5 8.5 3 3 6-7" />,
  close: <path d="m4 4 8 8M12 4l-8 8" />,
  back: <path d="M9.5 3.5 5 8l4.5 4.5" />,
  find: <><circle cx="7" cy="7" r="4.2" /><path d="m10.2 10.2 3.3 3.3" /></>,
  feedback: <path d="M2.5 3h11v8H8l-3 2.5V11H2.5zM8 5v2.5M8 9.2h.01" />,
  bell: <path d="M8 2a3.7 3.7 0 0 0-3.7 3.7c0 3.3-1.5 4.6-1.5 5.6h10.4c0-1-1.5-2.3-1.5-5.6A3.7 3.7 0 0 0 8 2zM6.6 13.6a1.6 1.6 0 0 0 2.8 0" />,
  settings: <><path d="M2 4.5h6M12 4.5h2M2 11.5h2M8 11.5h6" /><circle cx="10" cy="4.5" r="1.8" /><circle cx="6" cy="11.5" r="1.8" /></>,
};

export const Icon = ({ name }: { name: keyof typeof SHAPES }) => (
  <svg className="i" viewBox="0 0 16 16" aria-hidden="true">{SHAPES[name]}</svg>
);

export const Logo = () => (
  <svg className="i logo-mark" viewBox="0 0 18 18" aria-hidden="true">
    <circle cx="4" cy="4" r="2.2" /><circle cx="14" cy="9" r="2.2" /><circle cx="4" cy="14" r="2.2" />
    <path d="M6 4.8 12 8M6 13.2l6-3.2" />
  </svg>
);

export const SAYS = {
  you: "Needs you", merge: "Ready to merge", working: "Working", stuck: "Stuck", idle: "Idle",
  open: "Done, still open", done: "Closed",
};
export type Mark = keyof typeof SAYS;

/** A state as a shape. No two share one, so none is told by its colour alone. */
export const Glyph = ({ mark }: { mark: Mark }) => <span className={`gl ${mark}`} role="img" aria-label={SAYS[mark]} />;

export const ACTIVITY: Record<Task["activity"], { mark: Mark; say: string }> = {
  "needs you": { mark: "you", say: "Needs you" },
  working: { mark: "working", say: "Working" },
  stuck: { mark: "stuck", say: "Stuck" },
  idle: { mark: "idle", say: "Idle" },
  finished: { mark: "done", say: "Finished" },
};

export const STAGES: Stage[] = ["Clarifying", "Investigating", "Building", "In review", "Merge ready", "Merging", "Done"];

const Pips = ({ stage }: { stage: Stage }) => {
  const at = STAGES.indexOf(stage);
  return <i aria-hidden="true" className={stage === "Merge ready" ? "rdy" : undefined}>{STAGES.map((s, i) => <b key={s} className={i < at ? "on" : i === at ? "now" : ""} />)}</i>;
};

/** How far the work is: a bar of seven, then the word. Bars in `under` stack below the first. */
export function StageBar({ stage, assumed, under = [] }: { stage: Stage | null | undefined; assumed?: boolean; under?: Stage[] }) {
  if (!stage) return null;
  return (
    <span className={`st${stage === "Merge ready" ? " rdy" : ""}`}>
      {under.length ? <span className="stk"><Pips stage={stage} />{under.map((s, n) => <Pips key={n} stage={s} />)}</span> : <Pips stage={stage} />}
      <span>{stage}{assumed && <span className="q"> assumed</span>}</span>
    </span>
  );
}
