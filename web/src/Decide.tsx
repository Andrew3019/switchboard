import { ReactNode, useState } from "react";
import { GitHub, GitHubRead, Pull, Question, ago, enc, plural, post, pullHref } from "./api";
import { answerKey, pickKey, useDraft } from "./hooks";
import { hasBoxes, openBoxes, render, renderFromGitHub, section } from "./markdown";
import { questionHref } from "./Needs";
import { AgentLink, GrowWithPictures, LinkItem, Outside, Paths, agentHref, pullName } from "./parts";
import { Dialog } from "./Window";

/** The middle of an opened part: it scrolls, and what sits at the bottom does not move. */
export const Opened = ({ children, foot, wide }: { children: ReactNode; foot?: ReactNode; wide?: boolean }) => (
  <section className="card opened">
    <div className="scr"><div className={`ce${wide ? " wide" : ""}`}>{children}</div></div>
    {foot && <div className="ftb"><div className="ce">{foot}</div></div>}
  </section>
);

/** The reply an agent ended its turn on after it asked. */
const Message = ({ text, agent }: { text: string; agent?: string }) => (
  <div className="md asked" data-agent={agent} dangerouslySetInnerHTML={{ __html: render(text).body.innerHTML }} />
);

export type Others = { n: number; of: { id: number; href: string }[] };

/** One question, opened. `closed` says it was closed somewhere else while this was open. */
export function QuestionView({ q, repo, now, back, others, closed, onSent }: {
  q: Question; repo: string; now: number; back: string; others?: Others; closed: boolean; onSent: (said: string) => void;
}) {
  const [note, setNote] = useDraft(answerKey(repo, q.id));
  const [pick, setPick] = useDraft(pickKey(repo, q.id));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const p = q.parts || {};
  const options = (q.merge ? [] : p.options || []).map((o) => (o.detail ? `${o.label}: ${o.detail}` : o.label));
  const answer = [pick && options[Number(pick)], note.trim()].filter(Boolean).join("\n\n");
  const oneClick = Boolean(q.request) && !note.trim();

  async function act(verb: "answer" | "resolve", said = answer) {
    setBusy(true);
    setError(null);
    const r = await post(`/api/q/${enc(repo)}/${q.id}/${verb}`, verb === "answer" ? { text: said } : {});
    setBusy(false);
    if (!r.ok) return setError(r.error || "that did not work");
    setNote("");
    setPick("");
    onSent(verb === "answer" ? "Answer sent." : "Closed without an answer.");
  }
  const send = () => answer && !busy && !closed && act("answer");

  const who = q.request ? undefined : q.asker;
  return (
    <Opened
      foot={
        <>
          {closed && <p className="bad" role="status">This question was answered or closed somewhere else. What you typed is still here, and was not sent.</p>}
          <GrowWithPictures
            value={note}
            aria-label="Your answer"
            placeholder={q.merge ? "Not yet: say what to change or explain" : options.length ? "Add a note, or write your own answer" : "Your answer"}
            onChange={(e) => setNote(e.target.value)}
            send={send}
          />
          <div className="get">
            <span className="q">The agent will get</span> {answer || <span className="q">nothing yet</span>}
          </div>
          <div className="bs">
            <button className="b y" disabled={busy || closed || !answer} onClick={send}>{q.merge ? "Send as not yet" : "Send answer"}</button>
            {error ? <span className="bad" role="alert">{error}</span> : p.blocked && <span className="q wait">Waiting on this: {p.blocked}</span>}
            <span className="sp" />
            {!closed && <button className="b g" disabled={busy} onClick={() => setAsking(true)}>Close without answering</button>}
          </div>
        </>
      }
    >
      <div className="bs from">
        {q.request
          ? <span>About what you typed in New task, {ago(now, q.created_at)}</span>
          : <span><AgentLink repo={repo} name={q.asker} at={q.created_at} task={q.task_id ?? undefined} /> asks, {ago(now, q.created_at)}</span>}
        {q.escalated_at && <span className="bad">escalated{q.escalated_from ? ` from ${q.escalated_from}` : ""}</span>}
        {others && others.of.length > 1 && (
          <>
            <span className="sp" />
            {others.n ? `Decision ${others.n} of ${others.of.length}` : plural(others.of.length, "open question")}
            <nav className="seg" aria-label="Open questions">
              {others.of.map((x, i) => <a key={x.id} href={x.href} aria-current={x.id === q.id ? "page" : undefined}>{i + 1}</a>)}
            </nav>
          </>
        )}
      </div>
      <h3 className="dq"><Paths text={q.body} agent={who} /></h3>
      {p.about && <p className="ctx first"><Paths text={p.about} agent={who} /></p>}
      {p.context && <p className="ctx"><Paths text={p.context} agent={who} /></p>}
      {p.message && <Message text={p.message} agent={who} />}
      {((!q.merge && q.prs.length > 0) || (p.links?.length ?? 0) > 0) && (
        <div className="bs links">
          {p.links?.map((l, i) => <LinkItem key={i} link={l} repo={repo} back={back} className="b" />)}
          {!q.merge && q.prs.map((x) => <a key={x.url} className="b" href={pullHref(repo, x.url)}>{pullName(x)}</a>)}
        </div>
      )}
      {p.catch_up && <p className="q since">{q.last_reply_at ? `Since your last reply, ${ago(now, q.last_reply_at)}` : "So far"}: <Paths text={p.catch_up} agent={who} /></p>}
      {!p.context && !p.message && !q.request && (
        <p className="q">{q.parts && !("message" in p) && !q.escalated_at ? "The agent is still writing its message, and it will show here." : "The agent's own chat has the full message."} <a className="lk" href={agentHref(repo, q.asker, q.created_at, undefined, q.task_id ?? undefined)}>Open its chat</a></p>
      )}
      {q.merge && (
        <>
          <p className="ctx"><Options q={q} /></p>
          <p className="ctx">Words here mean not yet and approve nothing. To approve, open the pull request:</p>
          <div className="bs links">
            {q.prs.map((x) => <a key={x.url} className="b y" href={pullHref(repo, x.url, "decision")}>Approve {pullName(x)}</a>)}
          </div>
        </>
      )}
      {options.length > 0 && (
        <div className="ops">
          {p.options!.map((o, i) => {
            const picked = pick === String(i);
            return (
              <button
                key={i}
                className={`op${picked ? " on" : ""}`}
                aria-pressed={picked}
                disabled={busy || closed}
                onClick={() => (oneClick ? act("answer", options[i]) : setPick(picked ? "" : String(i)))}
              >
                <b>{o.label}{o.recommended && <span className="rec"> Recommended</span>}</b>
                {o.detail && <span className="q">{o.detail}</span>}
              </button>
            );
          })}
        </div>
      )}
      {asking && (
        <Dialog
          title="Close without answering?"
          onClose={() => setAsking(false)}
          foot={
            <>
              <button className="b del" disabled={busy} onClick={() => act("resolve")}>Close the question</button>
              <button className="b" onClick={() => setAsking(false)}>Cancel</button>
              {error && <span className="bad">{error}</span>}
            </>
          }
        >
          <p><b>{q.body}</b></p>
          <p>{q.request ? "Nothing will be started." : `${q.asker} is told that you gave no answer.`} This cannot be undone.</p>
        </Dialog>
      )}
    </Opened>
  );
}

export const short = (commit: string) => commit.slice(0, 7);

export function checksSay(g: GitHub): { text: string; good: boolean } {
  const count = (r: string) => g.checks.filter((c) => c.result === r).length;
  if (!g.checks.length) return { text: "No checks", good: true };
  if (count("failing")) return { text: `${plural(count("failing"), "check")} failing`, good: false };
  if (count("running")) return { text: `${plural(count("running"), "check")} still running`, good: false };
  return { text: "Checks passed", good: true };
}

export const conflictsSay = (g: GitHub) =>
  g.state !== "open" ? null
    : g.mergeable === "CONFLICTING" ? `Conflicts with ${g.base}`
      : g.mergeable === "MERGEABLE" ? "No conflicts"
        : "GitHub has not worked out conflicts yet";

/** Commits added after the work was marked Merge ready. */
export const lateCommits = (pull: Pull, g: GitHub | null) =>
  g && g.state === "open" && pull.stage === "Merge ready" ? g.commits.filter((at) => at > (pull.stage_at ?? 0)).length : 0;

/** What a merge that has started waits for. */
export function mergingSay(g: GitHub | null): string {
  if (!g) return "GitHub has not answered yet.";
  const running = g.checks.filter((c) => c.result === "running").length;
  return running ? `It waits for ${plural(running, "check")} to finish.` : "It merges at the next look at GitHub.";
}

export function PickAgent({ names, value, onChange }: { names: string[]; value: string; onChange: (name: string) => void }) {
  return (
    <label className="pick-agent">
      Which agent
      <select value={value} onChange={(e) => onChange(e.target.value)}>
        <option value="">Choose an agent</option>
        {names.map((n) => <option key={n} value={n}>{n}</option>)}
      </select>
    </label>
  );
}

export type PullAct = (verb: "approve" | "take-back" | "changes", body: object) => Promise<string | null>;

const Options = ({ q }: { q: Question }) => (
  <>
    {q.parts?.options?.map((o) => (
      <span key={o.label} className="q more">{o.label}{o.recommended && " (recommended)"}{o.detail && `: ${o.detail}`}</span>
    ))}
  </>
);

/** Everything worth a look before a merge, and the one click that approves it. */
export function MergeView({ repo, pull, read, now, act, changes, onDone, title }: {
  repo: string; pull: Pull; read: GitHubRead | null; now: number; act: PullAct; changes: () => void; onDone: () => void; title: string;
}) {
  const g = read?.github ?? null;
  const [looked, setLooked] = useState<string | null>(null);
  const head = looked ?? g?.head ?? null;
  if (!looked && g) setLooked(g.head);
  const { choices = [], approval } = pull;
  const on = pull.merging ?? null;
  const [picked, setPicked] = useState("");
  const [opened] = useState(pull.to ?? "");
  const still = (name: string) => (choices.includes(name) ? name : "");
  const first = on ? still(on.to) : still(opened) || (pull.to ?? "");
  const to = still(picked) || first;
  const [ticked, setTicked] = useState<number[]>([]);
  const [closes, setCloses] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function press(verb: "approve" | "take-back", body: object, done?: () => void) {
    setBusy(verb);
    setError(null);
    const failed = await act(verb, body);
    setBusy(null);
    setError(failed);
    if (!failed) done?.();
  }
  const state = g?.state ?? pull.state;
  const name = to ? <AgentLink repo={repo} name={to} task={pull.task?.id} /> : "The agent you pick";
  const age = read?.error && g && <span className="bad">GitHub not answering. Copy from {ago(now, read.at)}</span>;
  const top = (
    <>
      <div className="bs from">
        <span>{state !== "open" ? "Nothing left to decide" : on ? "The merge has started" : pull.stage === "Merge ready" ? <>{name} asks for your merge</> : "Nobody has asked for this merge yet"}</span>
        <span className="sp" />{age}
      </div>
      <h3 className="dq">{title}</h3>
    </>
  );
  if (state !== "open") {
    return <Opened foot={<div className="bs"><Outside href={pull.url} className="b">Open on GitHub </Outside></div>}>{top}<p className="ctx">{state === "merged" ? "It is merged." : "It was closed without merging."}</p></Opened>;
  }
  const late = lateCommits(pull, g);
  const checks = g && checksSay(g);
  const conflicts = g && conflictsSay(g);
  const boxes = openBoxes(g?.comment?.text ?? "");
  const review = g?.comment && section(g.comment.text, "Verified and reviewed");
  const merging = on ? [] : pull.questions.filter((q) => q.merge);
  const asked = on ? [] : pull.questions.filter((q) => q.asker === to && !q.merge);
  const others = pull.questions.filter((q) => !asked.includes(q) && !q.merge);
  const moved = g && head && g.head !== head;
  const why = !read ? "Waiting for GitHub." : read.error || !g ? "You can approve when GitHub answers again." : g.draft ? "This is a draft, so it cannot be approved yet." : g.mergeable === "CONFLICTING" ? "It has a conflict, so it cannot be merged." : g.checks.some((c) => c.result === "failing") ? "A check failed, so it cannot be merged." : !to ? "Choose which agent hears about it." : null;
  const inTheWay = read?.closing?.in_the_way;
  const last = read?.closing?.last;
  const clear = last && inTheWay?.length === 0;
  const both = clear || (closes && inTheWay?.length === 0);
  const approve = (close: boolean) => press("approve", { head, to, answers: asked.map((q) => q.id).filter((n) => ticked.includes(n)), close }, onDone);
  const open = <Outside href={pull.url} className="b">Open on GitHub </Outside>;
  const foot = on ? (
    <>
      {error && <p className="bad" role="alert">{error}</p>}
      <p><b className="good">sb is merging {short(on.head)}</b>, started {ago(now, on.at)}. {mergingSay(g)}</p>
      <div className="bs">
        {open}
        <button className="b" disabled={!!busy} onClick={() => press("take-back", { head: on.head })}>Stop the merge</button>
        <span className="sp" />
        <button className="b g" disabled={!!busy} onClick={changes}>Ask for changes</button>
      </div>
    </>
  ) : !choices.length ? (
    <div className="bs">
      {open}
      <span className="q wait">No main agent of this task is open, so nobody could fix it if the merge fails. Merge it on GitHub.</span>
    </div>
  ) : (
    <>
      {error && <p className="bad" role="alert">{error}</p>}
      {!first && <PickAgent names={choices} value={to} onChange={setPicked} />}
      <div className="bs">
        {moved ? (
          <>
            <span className="wait" role="status">The newest commit is now <span className="m">{short(g.head)}</span>. Nothing was sent.</span>
            <button className="b" onClick={() => { setLooked(g.head); setError(null); }}>Look at {short(g.head)}</button>
          </>
        ) : (
          <>
            <button className="b y" disabled={!!busy || !!why} onClick={() => approve(clear || closes)}>
              {busy ? "Asking GitHub" : both ? "Approve merge and close task" : "Approve merge"}
            </button>
            {clear && <button className="b" disabled={!!busy || !!why} onClick={() => approve(false)}>Approve only</button>}
          </>
        )}
        {open}
        {why && <span className="q wait">{why}</span>}
        <span className="sp" />
        <button className="b g" disabled={!!busy} onClick={changes}>Ask for changes</button>
      </div>
    </>
  );
  return (
    <Opened foot={foot}>
      {top}
      <p className="ctx">
        Look at it on GitHub, then approve here. sb merges commit <span className="m">{head ? short(on?.head ?? head) : "shown here"}</span> once its checks pass, and nothing newer.
        {approval && !on && approval.head !== head && ` You approved ${short(approval.head)} before, and a newer commit has come since.`}
      </p>
      <div className="chk">
        {!on && pull.stage !== "Merge ready" && <div><b className="bad">The stage is {pull.stage ?? "not set"}</b>, which is before Merge ready</div>}
        {late > 0 && <div><b className="bad">{plural(late, "commit")}</b> added since it was marked Merge ready</div>}
        {boxes.map((box) => <div key={box}>{"\u2610"} {box}<br /><span className="q">Not ticked on GitHub yet</span></div>)}
        {!g && <div className="q">{read ? "GitHub did not answer, and there is no earlier copy." : "Reading GitHub"}</div>}
        {checks && <div className={checks.good ? (g!.checks.length ? "good" : "") : on ? "" : "bad"}>{checks.text}{!checks.good && `: ${g!.checks.filter((c) => c.result === "failing" || c.result === "running").map((c) => c.name).join(", ")}`}</div>}
        {conflicts && <div className={g!.mergeable === "CONFLICTING" ? "bad" : ""}>{conflicts}</div>}
        {g && !g.comment && <div>{g.comment_error || "No summary from the agent yet"}</div>}
        {review && <div className="md" dangerouslySetInnerHTML={{ __html: renderFromGitHub(review, g!.comment!.url) }} />}
      </div>
      {!on && inTheWay && !clear && (
        <label className="alsoq">
          <input type="checkbox" checked={closes} onChange={(e) => setCloses(e.target.checked)} />
          <span>
            <b>Also close the task</b>
            {!last && <span className="q more">The main agent has not said this is the task's last pull request. Tick this if it is.</span>}
            <span className="q more">It closes after the merge, and only if nothing is in the way by then.{inTheWay.length > 0 && " Now:"}</span>
            {inTheWay.map((x) => <span key={x} className="q more">{x}</span>)}
          </span>
        </label>
      )}
      {merging.map((q) => (
        <div key={q.id} className="alsoq">
          <span>
            <b>{q.body}</b>
            {q.parts?.context && <span className="q more">{q.parts.context}</span>}
            {q.parts?.message && <Message text={q.parts.message} agent={q.asker} />}
            <Options q={q} />
            <span className="more">
              {q.prs.length > 1 ? `It asks about ${q.prs.length} pull requests, and closes when you have approved them all. ` : "Approving the merge answers it. "}
              <a className="lk" href={questionHref(repo, q)}>Not yet, answer in words</a>
            </span>
          </span>
        </div>
      ))}
      {asked.map((q) => (
        <label key={q.id} className="alsoq">
          <input
            type="checkbox"
            checked={ticked.includes(q.id)}
            onChange={(e) => setTicked(e.target.checked ? [...ticked, q.id] : ticked.filter((x) => x !== q.id))}
          />
          <span>
            This also answers its open question:<br /><b>{q.body}</b>
            {q.parts?.context && <span className="q more">{q.parts.context}</span>}
            {q.parts?.message && <Message text={q.parts.message} agent={q.asker} />}
            <Options q={q} />
          </span>
        </label>
      ))}
      {others.map((q) => (
        <p key={q.id} className="alsoq"><span><span className="q">Also open here, from {q.asker}</span><br /><a className="lnk" href={questionHref(repo, q)}>{q.body}</a></span></p>
      ))}
    </Opened>
  );
}

export const canTick = (g: GitHub) => Boolean(g.comment && hasBoxes(g.comment.text));
