import { useEffect, useRef, useState } from "react";
import { post } from "./api";
import { useDraft, useStored } from "./hooks";
import { Icon } from "./marks";
import { Grow, Outside } from "./parts";
import { Dialog } from "./Window";

type Kind = "suggestion" | "bug";
const KINDS: [Kind, string][] = [["suggestion", "Suggestion"], ["bug", "Bug"]];
const LABEL = "Report a bug or suggest something";

/** A button, and the window that files a suggestion or a bug about this page as a GitHub issue. A send goes on when the window closes. */
export function Feedback() {
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useStored<Kind>("sb:feedback:kind", "suggestion");
  const [text, setText] = useDraft("sb:feedback");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [filed, setFiled] = useState<string | null>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (!open) return;
    const t = setTimeout(() => box.current?.focus());
    return () => clearTimeout(t);
  }, [open]);
  function close() {
    setOpen(false);
    setError(null);
    setFiled(null);
  }
  async function send() {
    if (busy || !text.trim()) return;
    setBusy(true);
    setError(null);
    setFiled(null);
    const r = await post(`/api/feedback/-/${kind}/send`, { text });
    setBusy(false);
    if (r.ok) {
      setText("");
      setFiled(r.url || "");
      box.current?.focus();
    } else {
      setError(r.error || "It was not sent.");
      setOpen(true);
    }
  }
  return (
    <>
      <button className="tb" aria-label={LABEL} title={LABEL} onClick={() => setOpen(true)}><Icon name="feedback" /></button>
      {open && (
        <Dialog
          title="Feedback on sb web"
          onClose={close}
          foot={
            <>
              <button className="b p" disabled={busy || !text.trim()} onClick={send}>{busy ? "Sending" : "Send to GitHub"}</button>
              <button className="b" onClick={close}>Close</button>
              {filed !== null && <span role="status">Filed. <Outside href={filed} className="lk">Open it </Outside></span>}
              {error && <span className="bad wrap" role="alert">{error}</span>}
            </>
          }
        >
          <div className="seg" role="group" aria-label="Kind">
            {KINDS.map(([k, label]) => (
              <button key={k} aria-pressed={kind === k} disabled={busy} onClick={() => setKind(k)}>{label}</button>
            ))}
          </div>
          <p className="note">
            <Grow
              box={box}
              style={{ minHeight: 120 }}
              value={text}
              readOnly={busy}
              aria-label="What is wrong, or what would be better?"
              placeholder={kind === "bug" ? "What went wrong?" : "What would be better?"}
              onChange={(e) => setText(e.target.value)}
              send={send}
            />
          </p>
          <p className="q">The first line becomes the title. The issue is public.</p>
        </Dialog>
      )}
    </>
  );
}
