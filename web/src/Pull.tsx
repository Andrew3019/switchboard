import { useMemo, useState } from "react";
import { GitHub, GitHubRead, Pull, RepoState, TaskPR, ago, enc, plural, post, pullHref, taskHref } from "./api";
import { canTick, conflictsSay, short } from "./Decide";
import { usePoll } from "./hooks";
import { PullLines } from "./Stats";
import { StageBar } from "./marks";
import { renderFromGitHub } from "./markdown";
import { Outside, pullName, setWhen } from "./parts";
import { TaskList } from "./PickTask";
import { Dialog } from "./Window";

export function PullRow({ repo, p, now, wide }: { repo: string; p: TaskPR; now: number; wide?: boolean }) {
  const open = p.state === "open";
  const said = open
    ? p.approved_at ? [`You approved it ${ago(now, p.approved_at)}`]
      : [p.draft && "draft", p.checks || "no checks", p.no_summary && "no summary yet"]
    : [`${p.state === "closed" ? "closed" : "merged"} ${ago(now, p.ended_at)}`];
  if (p.unchecked) said.push("not checked");
  const text = said.filter(Boolean).join(", ");
  const set = open ? setWhen(now, p.stage_at, p.stage_assumed) : null;
  return (
    <a className={`pr${wide ? " wide" : ""}${open ? "" : " over"}`} href={pullHref(repo, p.url)} title={set ?? undefined}>
      {p.state === "closed" ? <span className="q">Closed, not merged</span>
        : p.stage ? <StageBar stage={p.stage} assumed={p.stage_assumed} /> : <span className="q">Somebody else's</span>}
      <span className="pr-title"><span className="t el">{pullName(p)}</span><PullLines repo={repo} url={p.url} /></span>
      {wide && <span className="q">{set}</span>}
      <span className="q say">{text.charAt(0).toUpperCase() + text.slice(1)}</span>
    </a>
  );
}

/** How fresh what GitHub said is, for the top of a card. */
export function GitHubAge({ read, now }: { read: GitHubRead | null; now: number }) {
  if (!read) return <span className="q">Reading GitHub</span>;
  if (!read.error) return null;
  return <span className="bad small" title={read.error}>{read.github ? `GitHub not answering. Copy from ${ago(now, read.at)}` : "GitHub not answering"}</span>;
}

function FromGitHub({ text, source }: { text: string; source: string }) {
  const html = useMemo(() => renderFromGitHub(text, source), [text, source]);
  return <div className="md" dangerouslySetInnerHTML={{ __html: html }} />;
}

function Facts({ g }: { g: GitHub }) {
  const tone = { passing: "good", failing: "bad", running: "q", skipped: "q" };
  const says = { passing: "passed", failing: "failing", running: "running", skipped: "skipped" };
  return (
    <div className="mr">
      {g.checks.map((c, i) => (
        <span key={i}>
          {c.name} <span className={tone[c.result]}>{says[c.result]}</span>{" "}
          {c.url && <Outside href={c.url} className="lk" label={`${c.name} on GitHub`} />}
        </span>
      ))}
      {!g.checks.length && <span>No checks</span>}
      {conflictsSay(g) && <span className={g.mergeable === "CONFLICTING" ? "bad" : ""}>{conflictsSay(g)}</span>}
      <span className="q">{plural(g.files, "file")}, {g.added} lines added, {g.removed} removed, newest commit <span className="m">{short(g.head)}</span></span>
    </div>
  );
}

/** What GitHub knows about a pull request, and the agent's comment on it. */
export function PullSummary({ pull, read }: { pull: Pull; read: GitHubRead | null }) {
  const g = read?.github;
  if (!g) {
    return (
      <div className="sm2">
        <div className="q">{pull.agent ? `${pull.agent.name} opened it. ` : ""}Stage and timeline are from sb and show at once.</div>
        {!read ? <><div className="sk" /><div className="sk" style={{ width: "70%" }} /><div className="sk" style={{ width: "84%" }} /></>
          : <div>GitHub did not answer, and there is no earlier copy to show. <span className="q">{read.error}</span></div>}
      </div>
    );
  }
  return (
    <div className="sm2">
      <Facts g={g} />
      {g.comment && <FromGitHub text={g.comment.text} source={g.comment.url} />}
      {canTick(g) && <p className="q">Boxes cannot be ticked here. <Outside href={g.comment!.url} className="lk">Tick them on GitHub </Outside></p>}
      {g.comment_error && <p className="bad">{g.comment_error}</p>}
      {!g.comment && !g.comment_error && pull.ours && <p className="q">No summary yet. The agent writes it when the work is finished.</p>}
      {g.body.trim() && <details className="desc"><summary>Description</summary><FromGitHub text={g.body} source={g.url} /></details>}
    </div>
  );
}

/** A pull request that belongs to no task: look at it, then give it one or ignore it. */
export function LoosePull({ repo, url, title, onClose }: {
  repo: RepoState; url: string; title: string; onClose: () => void;
}) {
  const { data: read } = usePoll<GitHubRead>(`/api/pr/${enc(repo.id)}/github?url=${enc(url)}`, 30000);
  const [error, setError] = useState<string | null>(null);
  const call = (verb: string, body: object) => post(`/api/task/${enc(repo.id)}/pr/${verb}`, { url, ...body });
  return (
    <Dialog
      title={read?.github?.title || title}
      onClose={onClose}
      foot={
        <>
          <button
            className="b"
            onClick={async () => {
              const r = await call("ignore", {});
              if (r.ok) onClose();
              else setError(r.error || "that did not work");
            }}
          >
            Ignore it
          </button>
          <Outside href={url} className="b">Open on GitHub </Outside>
          {error && <span className="bad" role="alert">{error}</span>}
        </>
      }
    >
      {read?.github ? <Facts g={read.github} /> : <p className="q">{read ? "GitHub did not answer." : "Reading GitHub"}</p>}
      <p className="note"><b>Pick a task</b> <span className="q">It has no stage and no agent until you do.</span></p>
      <TaskList
        tasks={repo.tasks}
        onPick={async (task) => {
          const r = await call("link", { task });
          if (!r.ok) return r.error || "that did not work";
          window.location.hash = taskHref(repo.id, task);
          return null;
        }}
      />
    </Dialog>
  );
}
