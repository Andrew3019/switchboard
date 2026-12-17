import { ReactNode, useEffect, useRef, useState } from "react";
import { useDismiss } from "./hooks";
import { Icon } from "./marks";

/** A window over the page. Esc, the cross and a click beside it close it. */
export function Dialog({ title, onClose, foot, wide, children }: {
  title: string; onClose: () => void; foot?: ReactNode; wide?: boolean; children: ReactNode;
}) {
  const box = useRef<HTMLDialogElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => {
    const el = box.current!;
    const before = document.activeElement as HTMLElement | null;
    const cancel = (e: Event) => {
      e.preventDefault();
      close.current();
    };
    el.addEventListener("cancel", cancel);
    el.showModal();
    (el.querySelector<HTMLElement>(".db input, .db select") ?? el.querySelector<HTMLElement>(".df .b:not(.del):not(:disabled)"))?.focus();
    return () => {
      el.removeEventListener("cancel", cancel);
      el.close();
      before?.focus?.({ preventScroll: true });
    };
  }, []);
  return (
    <dialog ref={box} className={`dlg${wide ? " wide" : ""}`} aria-label={title} onClick={(e) => e.target === box.current && onClose()}>
      <div className="dw">
        <div className="dh">
          <h3>{title}</h3>
          <span className="sp" />
          <button className="ex" onClick={onClose} aria-label="Close"><Icon name="close" /></button>
        </div>
        <div className="db scr">{children}</div>
        {foot && <div className="df">{foot}</div>}
      </div>
    </dialog>
  );
}

/** A button that opens something small under it. `children` gets a way to close it. */
export function Popup({ label, title, className = "tb", at = "", children }: {
  label: ReactNode; title?: string; className?: string; at?: string; children: (close: () => void) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLSpanElement>(null);
  return (
    <span ref={box} className="pw">
      <button className={className} aria-expanded={open} aria-label={title} title={title} onClick={() => setOpen(!open)}>{label}</button>
      {open && <Popped box={box} at={at} close={() => setOpen(false)}>{children}</Popped>}
    </span>
  );
}

function Popped({ box, at, close, children }: {
  box: React.RefObject<HTMLElement>; at: string; close: () => void; children: (close: () => void) => ReactNode;
}) {
  useDismiss(box, close);
  return <div className={`pop ${at}`}>{children(close)}</div>;
}
