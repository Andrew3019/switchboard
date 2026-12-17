import { useState } from "react";
import { Question, ago, enc, post, span } from "./api";
import { answerKey, pickKey, useDraft } from "./hooks";
import { AgentLink, LinkItem, PullLink, agentHref } from "./parts";
import { Legend, TreeList } from "./Tree";

export function QuestionCard({
  q, repo, now, page,
}: {
  q: Question;
  repo: string;
  now: number;
  page: string;
}) {
  const [note, setNote] = useDraft(answerKey(repo, q.id));
  const [pick, setPick] = useDraft(pickKey(repo, q.id));
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const p = q.parts || {};
  const at = `q-${repo}-${q.id}`;
  const back = `${page}${page.includes("?") ? "&" : "?"}at=${enc(at)}`;

  const options = (p.options || []).map((o) => (o.detail ? `${o.label}: ${o.detail}` : o.label));
  const answer = [pick && options[Number(pick)], note.trim()].filter(Boolean).join("\n\n");

  async function act(verb: "answer" | "resolve", said = answer) {
    setBusy(true);
    const r = await post(`/api/q/${enc(repo)}/${q.id}/${verb}`, verb === "answer" ? { text: said } : {});
    setBusy(false);
    setMsg(r.ok ? { ok: true, text: verb === "answer" ? "Answer sent." : "Marked resolved." } : { ok: false, text: r.error || "failed" });
    if (r.ok) {
      setNote("");
      setPick("");
    }
  }

  return (
    <article className="card qcard" id={at}>
      <div className="qmain">
        <div className="meta">
          {q.request ? <span>about what you typed in New task</span> : <span>asked by <AgentLink repo={repo} name={q.asker} at={q.created_at} /></span>}
          <span>·</span>
          <span>open {span(now - q.created_at)}</span>
          {q.escalated_at && (
            <span className="badge warn">escalated{q.escalated_from ? ` from ${q.escalated_from}` : ""}</span>
          )}
          <span className="mono small muted">question {q.id}</span>
        </div>
        <h3 className="decision">{q.body}</h3>
        {q.prs.map((p) => (
          <div key={p.url} className="inline-field">
            <span className="lbl">Pull request</span>
            <PullLink repo={repo} pr={p} />
          </div>
        ))}

        {p.about && (
          <div className="field">
            <div className="lbl">What this is about</div>
            <p className="prose">{p.about}</p>
          </div>
        )}
        {p.context && (
          <div className="field">
            <div className="lbl">What you need to know</div>
            <p className="prose">{p.context}</p>
          </div>
        )}
        {p.catch_up && (
          <div className="field">
            <div className="lbl">Since you last replied to this agent · {ago(now, q.last_reply_at)}</div>
            <p className="prose">{p.catch_up}</p>
          </div>
        )}
        {!q.parts && (
          <p className="muted small">
            This question has no structured parts. The agent's own chat has the full message: <a href={agentHref(repo, q.asker, q.created_at)}>open it</a>.
          </p>
        )}

        {p.options && p.options.length > 0 && (
          <div className="field">
            <div className="lbl">Pick one, write your own below, or both</div>
            <div className="opts">
              {p.options.map((o, i) => {
                const picked = pick === String(i);
                return (
                  <button
                    key={i}
                    className={`opt${o.recommended ? " rec" : ""}${picked ? " picked" : ""}`}
                    aria-pressed={picked}
                    disabled={busy}
                    onClick={() => (q.request && !note.trim() ? act("answer", options[i]) : setPick(picked ? "" : String(i)))}
                  >
                    <span className="opt-label">{o.label}</span>
                    {o.recommended && <span className="opt-rec">Recommended</span>}
                    {o.detail && <span className="opt-detail">{o.detail}</span>}
                  </button>
                );
              })}
            </div>
          </div>
        )}

        {p.blocked && (
          <div className="inline-field">
            <span className="lbl">Blocked until you answer</span>
            <span>{p.blocked}</span>
          </div>
        )}

        {p.links && p.links.length > 0 && (
          <div className="field">
            <div className="lbl">Links</div>
            <div className="links">
              {p.links.map((l, i) => (
                <LinkItem key={i} link={l} repo={repo} back={back} />
              ))}
            </div>
          </div>
        )}

        <div className="field">
          <label className="lbl" htmlFor={`ans-${at}`}>Your answer</label>
          <textarea
            id={`ans-${at}`}
            rows={3}
            value={note}
            placeholder="Write as much as you need. New lines are fine."
            onChange={(e) => setNote(e.target.value)}
          />
          <div className="row">
            <button className="btn primary" disabled={busy || !answer} onClick={() => act("answer")}>
              Send answer
            </button>
            <button className="btn" disabled={busy} onClick={() => act("resolve")}>
              {q.request ? "Never mind" : "Mark resolved, no answer"}
            </button>
          </div>
          {msg && <div className={msg.ok ? "ok-msg" : "err-msg"}>{msg.text}</div>}
        </div>
      </div>
      {!q.request && (
        <aside className="qtree" aria-label="Agent tree">
          <div className="lbl">Who is asking</div>
          <TreeList nodes={q.tree} highlight={q.asker} now={now} detail={false} repo={repo} />
          <Legend />
        </aside>
      )}
    </article>
  );
}
