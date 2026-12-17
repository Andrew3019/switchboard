import { useEffect, useMemo, useState } from "react";
import { GitHub, GitHubRead, Pull, RepoState, State, ago, enc, plural, post, pullHref, safeUrl } from "./api";
import { useDraft, usePoll, useTitle } from "./hooks";
import { hasBoxes, openBoxes, renderFromGitHub } from "./markdown";
import { AgentLink, NotThere, StageTag, TaskLink, setWhen } from "./parts";
import { QuestionCard } from "./Question";
import { PickTask } from "./TaskForms";
import { PullRow, inOrder } from "./Task";
import { Timeline } from "./Timeline";
import { TreeList } from "./Tree";

const short = (commit: string) => commit.slice(0, 7);

const GitHubLink = ({ href, className, children }: { href: string; className?: string; children: string }) => (
  <a href={safeUrl(href) || "#"} target="_blank" rel="noopener noreferrer" className={className}>{children}</a>
);

function FromGitHub({ text, source }: { text: string; source: string }) {
  const html = useMemo(() => renderFromGitHub(text, source), [text, source]);
  return <div className="md from-github" dangerouslySetInnerHTML={{ __html: html }} />;
}

function checksSay(g: GitHub): string {
  const count = (r: string) => g.checks.filter((c) => c.result === r).length;
  if (!g.checks.length) return "No checks";
  if (count("failing")) return `${plural(count("failing"), "check")} failing`;
  return count("running") ? `${plural(count("running"), "check")} running` : "Checks passing";
}

const conflictsSay = (g: GitHub) =>
  g.state !== "open" ? null
    : g.mergeable === "CONFLICTING" ? `Conflicts with ${g.base}`
      : g.mergeable === "MERGEABLE" ? "No conflicts"
        : "GitHub has not worked out conflicts yet";

const lateCommits = (pull: Pull, g: GitHub) =>
  pull.stage === "Merge ready" ? g.commits.filter((at) => at > (pull.stage_at ?? 0)).length : 0;

function secondLook(pull: Pull, g: GitHub): string[] {
  const late = lateCommits(pull, g);
  const off = g.checks.filter((c) => c.result === "failing" || c.result === "running");
  return [
    ...openBoxes(g.comment?.text ?? "").map((box) => `Not ticked on GitHub: ${box}`),
    ...off.map((c) => `Check ${c.result}: ${c.name}`),
    ...(conflictsSay(g) && g.mergeable !== "MERGEABLE" ? [conflictsSay(g)!] : []),
    ...(late ? [`${plural(late, "commit")} added since it was marked Merge ready`] : []),
    ...(pull.stage !== "Merge ready" ? [`Its stage is ${pull.stage ?? "not set"}, not Merge ready`] : []),
  ];
}

function PickAgent({ names, value, onChange }: { names: string[]; value: string; onChange: (name: string) => void }) {
  return (
    <label className="field small">
      Which agent
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Choose an agent</option>
        {names.map((n) => <option key={n} value={n}>{n}</option>)}
      </select>
    </label>
  );
}

type Step = { head: string; to: string; pick: boolean; again: boolean };

function Confirm({
  repo, step, pull, g, act, onCancel,
}: {
  repo: string;
  step: Step;
  pull: Pull;
  g: GitHub;
  act: (body: object) => Promise<string | null>;
  onCancel: () => void;
}) {
  const [to, setTo] = useState(step.to);
  const [ticked, setTicked] = useState<number[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const look = secondLook(pull, g);
  const asked = pull.questions.filter((q) => q.asker === to);
  return (
    <div role="region" aria-label="Confirm approving this merge" className="confirm calm">
      <div className="strong">
        {step.again ? "Send your approval again" : "Approve merging"} commit <span className="mono">{short(step.head)}</span>?
      </div>
      <div>
        {to ? <><AgentLink repo={repo} name={to} /> is told to merge this commit and nothing newer.</> : "Choose who merges it."}
        {step.again && pull.approval && to && to !== pull.approval.to && ` ${pull.approval.to} is told not to.`}
      </div>
      {step.pick && <PickAgent names={pull.choices ?? []} value={to} onChange={setTo} />}
      {look.length > 0 && (
        <div className="field">
          <div className="lbl">Worth a second look</div>
          <ul>{look.map((x) => <li key={x}>{x}</li>)}</ul>
        </div>
      )}
      {asked.map((q) => (
        <div key={q.id} className="field">
          <div className="small strong"><AgentLink repo={repo} name={q.asker} at={q.created_at} /> is also asking you</div>
          <p className="prose small-prose strong">{q.body}</p>
          {q.parts?.context && <p className="prose small-prose">{q.parts.context}</p>}
          {q.parts?.options?.map((o) => (
            <p key={o.label} className="prose small-prose">
              {o.label}{o.recommended && " (recommended)"}{o.detail && `: ${o.detail}`}
            </p>
          ))}
          <label className="row">
            <input
              type="checkbox"
              checked={ticked.includes(q.id)}
              onChange={(e) => setTicked(e.target.checked ? [...ticked, q.id] : ticked.filter((x) => x !== q.id))}
            />
            This also answers it
          </label>
        </div>
      ))}
      {error && <div className="err-msg">{error}</div>}
      <div className="row">
        <button
          className="btn primary"
          disabled={busy || !to}
          onClick={async () => {
            setBusy(true);
            setError(null);
            const answers = asked.map((q) => q.id).filter((n) => ticked.includes(n));
            setError(await act({ head: step.head, to, answers, again: step.again }));
            setBusy(false);
          }}
        >
          {busy ? "Checking the newest commit…" : step.again ? "Send again" : "Approve merge"}
        </button>
        <button className="btn" disabled={busy} onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}

function AskChanges({ repo, pull, act, onDone }: {
  repo: string;
  pull: Pull;
  act: (body: object) => Promise<string | null>;
  onDone: () => void;
}) {
  const [text, setText] = useDraft(`sb:changes:${repo}:${pull.url}`);
  const held = pull.approval && pull.choices?.includes(pull.approval.to) ? pull.approval.to : pull.to;
  const [to, setTo] = useState(held ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="field">
      <label className="lbl" htmlFor="ask-changes">What should change</label>
      {held ? <span className="small">To <AgentLink repo={repo} name={to} /></span>
        : <PickAgent names={pull.choices ?? []} value={to} onChange={setTo} />}
      <textarea id="ask-changes" rows={4} value={text} onChange={(e) => setText(e.target.value)} />
      <span className="small muted">
        The pull request's title and link go in front.{pull.approval && " This also takes back your approval."}
      </span>
      <div className="row">
        <button
          className="btn primary"
          disabled={busy || !to || !text.trim()}
          onClick={async () => {
            setBusy(true);
            const failed = await act({ text, to });
            setBusy(false);
            setError(failed);
            if (!failed) {
              setText("");
              onDone();
            }
          }}
        >
          Send
        </button>
        <button className="btn" onClick={onDone}>Cancel</button>
      </div>
      {error && <div className="err-msg">{error}</div>}
    </div>
  );
}

function Decision({ repo, pull, read, now, reload }: {
  repo: string;
  pull: Pull;
  read: GitHubRead | null;
  now: number;
  reload: () => void;
}) {
  const [step, setStep] = useState<Step | null>(null);
  const [asking, setAsking] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);
  const g = read?.github ?? null;
  const head = g && !read?.error ? g.head : null;
  const { approval, choices = [] } = pull;
  const held = approval && (!g || g.head === approval.head) ? approval : null;

  useEffect(() => {
    if (!step || !g || g.head === step.head) return;
    setStep(null);
    setNote({
      ok: false,
      text: `Nothing was sent. The newest commit changed from ${short(step.head)} to ${short(g.head)} while you were deciding. Look at the new one first.`,
    });
  }, [step, g?.head]);

  const send = (verb: string, done: string) => async (body: object): Promise<string | null> => {
    const r = await post(`/api/task/${enc(repo)}/pr/${verb}`, { url: pull.url, ...body });
    reload();
    if (!r.ok) return r.error || "it failed";
    setStep(null);
    setNote({ ok: true, text: done });
    return null;
  };
  const open = (again: boolean) => {
    setNote(null);
    setAsking(false);
    const to = again ? (choices.includes(approval!.to) ? approval!.to : "") : pull.to ?? "";
    setStep({ head: head!, to, pick: again || !pull.to, again });
  };

  const state = g?.state ?? pull.state;
  const said = note && <div className={note.ok ? "ok-msg" : "err-msg"}>{note.text}</div>;
  if (state !== "open") {
    return <div className="small muted">{state === "merged" ? "Merged." : "Closed without merging."} There is nothing left to decide.</div>;
  }
  if (!choices.length) {
    return (
      <>
        {held && <div>You approved <span className="mono">{short(held.head)}</span>, {ago(now, held.at)}</div>}
        <div className="small">No main agent of this task is open, so nobody can be told to merge it. Merge it on GitHub.</div>
        {said}
      </>
    );
  }
  return (
    <>
      {held && (
        <div>
          You approved <span className="mono">{short(held.head)}</span>, {ago(now, held.at)}
          <div className="small muted">Sent to <AgentLink repo={repo} name={held.to} at={held.at} />{held.read ? "" : ", not read yet"}</div>
        </div>
      )}
      {!held && !g?.draft && (
        <div className="small muted">
          {pull.to ? <>Approving tells <AgentLink repo={repo} name={pull.to} /> to merge the commit you see here and nothing newer.</>
            : "You choose which agent merges it."}
        </div>
      )}
      {g?.draft && <div className="small muted">This is a draft, so it cannot be approved yet.</div>}
      {!head && <div className="small warn-text">{read ? "GitHub did not answer, so nothing can be approved." : "Waiting for GitHub before you can approve."}</div>}
      {!step && (
        <div className="row">
          {held ? (
            <>
              <button className="btn" disabled={!head} onClick={() => open(true)}>Send again</button>
              <button
                className="btn"
                onClick={async () => {
                  const failed = await send("take-back", "Approval taken back.")({ head: held.head });
                  if (failed) setNote({ ok: false, text: failed });
                }}
              >
                Take back
              </button>
            </>
          ) : (
            !g?.draft && <button className="btn" disabled={!head} onClick={() => open(false)}>Approve merge</button>
          )}
          <button className="btn" onClick={() => setAsking(!asking)}>Ask for changes</button>
        </div>
      )}
      {step && g && (
        <Confirm repo={repo} step={step} pull={pull} g={g} act={send("approve", "Your approval was sent.")} onCancel={() => setStep(null)} />
      )}
      {asking && !step && (
        <AskChanges repo={repo} pull={pull} act={send("changes", "Your request was sent.")} onDone={() => setAsking(false)} />
      )}
      {said}
    </>
  );
}

function FromGitHubCard({ pull, read, now }: { pull: Pull; read: GitHubRead | null; now: number }) {
  const g = read?.github;
  if (!read) return <section className="card side-card"><span className="muted">Reading GitHub…</span></section>;
  if (!g) {
    return (
      <section className="card side-card">
        <span className="warn-text">GitHub did not answer, and there is no earlier copy to show.</span>
        <span className="small muted">{read.error}</span>
      </section>
    );
  }
  return (
    <section className="card side-card">
      {read.error && (
        <div className="warn-text">
          GitHub did not answer. This is the copy read {ago(now, read.at)}.
          <div className="small muted">{read.error}</div>
        </div>
      )}
      <div className="facts">
        <span>{checksSay(g)}</span>
        {conflictsSay(g) && <span>{conflictsSay(g)}</span>}
        <span>Newest commit <span className="mono">{short(g.head)}</span></span>
        <span>{plural(g.files, "file")}, {g.added} lines added, {g.removed} removed</span>
      </div>
      {g.comment && <FromGitHub text={g.comment.text} source={g.comment.url} />}
      {g.comment && hasBoxes(g.comment.text) && (
        <span className="small muted">
          Boxes cannot be ticked here. <GitHubLink href={g.comment.url}>Tick them on GitHub</GitHubLink>
        </span>
      )}
      {g.comment_error && <span className="small warn-text">{g.comment_error}</span>}
      {!g.comment && !g.comment_error && pull.ours && <span className="small muted">The agent has not posted its summary yet.</span>}
      {g.body.trim() && (
        <details>
          <summary>Description</summary>
          <FromGitHub text={g.body} source={g.url} />
        </details>
      )}
    </section>
  );
}

function Loose({ repo, url }: { repo: RepoState; url: string }) {
  const [picking, setPicking] = useState(false);
  return (
    <section className="card side-card">
      <h2 className="lbl">No task yet</h2>
      {picking ? (
        <PickTask
          id="pick-task"
          label="Put this pull request in"
          action="Link"
          tasks={repo.tasks}
          onPick={async (task) => {
            const r = await post(`/api/task/${enc(repo.id)}/pr/link`, { url, task });
            return r.ok ? null : r.error || "link failed";
          }}
          onCancel={() => setPicking(false)}
        />
      ) : (
        <div className="row"><button className="btn" onClick={() => setPicking(true)}>Pick a task</button></div>
      )}
    </section>
  );
}

export function PullPage({ repo, url, state }: { repo: string; url: string; state: State }) {
  const base = `/api/pr/${enc(repo)}`;
  const sb = usePoll<{ now: number; pull: Pull }>(`${base}?url=${enc(url)}`, 2000);
  const gh = usePoll<GitHubRead>(`${base}/github?url=${enc(url)}`, 30000);
  const inRepo = state.repos.find((r) => r.id === repo);
  const pull = sb.data?.pull;
  const g = gh.data?.github ?? null;
  const loose = inRepo?.no_task.find((p) => p.url.toLowerCase() === url.toLowerCase());
  const title = g?.title || pull?.title || loose?.title || "Pull request";
  useTitle(title);
  if (sb.missing || !inRepo || (gh.data?.missing && pull && !pull.task)) return <NotThere what="There is no such pull request." />;
  if (!sb.data || !pull) return <main className="empty">{sb.error ? `Cannot read this pull request: ${sb.error.message}` : "Loading…"}</main>;
  const now = sb.data.now;
  const is = g?.state ?? pull.state;
  const stage = pull.ours ? (is === "merged" ? "Done" : is === "closed" ? null : pull.stage) : null;
  const late = g && is === "open" ? lateCommits(pull, g) : 0;
  const page = pullHref(repo, url).slice(2);
  return (
    <main className="one">
      <div className="small muted">
        <a href="#/activity">Activity</a> / {inRepo.name}
        {pull.task && <> / <TaskLink repo={repo} task={pull.task} /></>}
      </div>
      <div className="row baseline">
        <h1 className="ptitle">{title}</h1>
        <StageTag stage={stage} />
        {is && <span className="pill">{g?.draft && is === "open" ? "Draft" : { open: "Open", merged: "Merged", closed: "Closed, not merged" }[is]}</span>}
        <span className="small muted">
          {[stage && is === "open" && setWhen(now, pull.stage_at, pull.stage_assumed),
            is !== "open" && ago(now, g?.ended_at ?? pull.ended_at),
            pull.task && !pull.ours && "opened by somebody else, linked for reference",
            g && !gh.data?.error && `GitHub read ${ago(now, gh.data?.at)}`].filter(Boolean).join(", ")}
        </span>
        {late > 0 && <span className="warn-text small">{plural(late, "commit")} added since it was marked Merge ready</span>}
      </div>
      <div className="cols">
        <div className="col-main">
          {pull.questions.map((q) => <QuestionCard key={q.id} q={q} repo={repo} now={now} page={page} />)}
          <FromGitHubCard pull={pull} read={gh.data} now={now} />
          {pull.timeline && (
            <section className="card side-card">
              <h2 className="lbl">Timeline</h2>
              <Timeline entries={pull.timeline} repo={repo} now={now} seen={null} whole />
            </section>
          )}
        </div>
        <div className="col-side first-on-phone">
          <section className="card side-card">
            <h2 className="lbl">{pull.ours ? "Your decision" : "On GitHub"}</h2>
            <div className="row"><GitHubLink href={url} className="btn primary">Open on GitHub</GitHubLink></div>
            {pull.ours && (
              <Decision
                repo={repo}
                pull={pull}
                read={gh.data}
                now={now}
                reload={() => {
                  sb.load();
                  gh.load();
                }}
              />
            )}
          </section>
          {!pull.task && <Loose repo={inRepo} url={url} />}
          {g && g.checks.length > 0 && (
            <section className="card side-card">
              <h2 className="lbl">Checks</h2>
              {g.checks.map((c, i) => (
                <div key={i} className="row small">
                  {c.url ? <GitHubLink href={c.url}>{c.name}</GitHubLink> : <span>{c.name}</span>}
                  <span className={c.result === "failing" ? "warn-text" : "muted"}>{c.result}</span>
                </div>
              ))}
            </section>
          )}
          {pull.agent && pull.ours && (
            <section className="card side-card">
              <h2 className="lbl">Agent</h2>
              <TreeList nodes={[pull.agent]} now={now} detail={true} repo={repo} />
            </section>
          )}
          {pull.others.length > 0 && (
            <section className="card side-card">
              <h2 className="lbl">Also in this task</h2>
              {inOrder(pull.others).map((p) => <PullRow key={p.url} repo={repo} p={p} now={now} />)}
            </section>
          )}
        </div>
      </div>
    </main>
  );
}
