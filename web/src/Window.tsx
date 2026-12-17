import { ReactNode, useEffect, useRef, useState } from "react";
import { useDismiss } from "./hooks";
import { Icon } from "./marks";

/** A window over the page. Esc, the cross and a click beside it close it. */
export function Dialog({ title, onClose, foot, wide, bare, children }: {
  title: string; onClose: () => void; foot?: ReactNode; wide?: boolean; bare?: boolean; children: ReactNode;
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
    (el.querySelector<HTMLElement>("input, select") ?? el.querySelector<HTMLElement>(".df .b:not(.del):not(:disabled)"))?.focus();
    return () => {
      el.removeEventListener("cancel", cancel);
      el.close();
      before?.focus?.({ preventScroll: true });
    };
  }, []);
  return (
    <dialog ref={box} className={`dlg${wide ? " wide" : ""}${bare ? " bare" : ""}`} aria-label={title} onClick={(e) => e.target === box.current && onClose()}>
      <div className="dw">
        {!bare && (
          <div className="dh">
            <h3>{title}</h3>
            <span className="sp" />
            <button className="ex" onClick={onClose} aria-label="Close"><Icon name="close" /></button>
          </div>
        )}
        {bare ? children : <div className="db scr">{children}</div>}
        {foot && <div className="df">{foot}</div>}
      </div>
    </dialog>
  );
}

/** A button that opens something small under it. With `hover`, pointing at it is enough, and a click keeps it. */
export function Popup({ label, title, className = "tb", at = "", hover, onOpen, children }: {
  label: ReactNode; title?: string; className?: string; at?: string; hover?: boolean; onOpen?: (open: boolean) => void;
  children: (close: () => void) => ReactNode;
}) {
  const [kept, setKept] = useState(false);
  const [over, setOver] = useState(false);
  const box = useRef<HTMLSpanElement>(null);
  const open = kept || over;
  const close = () => {
    setKept(false);
    setOver(false);
  };
  useEffect(() => onOpen?.(open), [open]);
  useEffect(() => {
    if (!open) return;
    document.dispatchEvent(new Event("sb-popup"));
    document.addEventListener("sb-popup", close);
    return () => document.removeEventListener("sb-popup", close);
  }, [open]);
  return (
    <span
      ref={box}
      className="pw"
      onPointerEnter={(e) => hover && e.pointerType === "mouse" && setOver(true)}
      onPointerLeave={() => setOver(false)}
    >
      <button className={className} aria-expanded={open} aria-label={title} title={hover ? undefined : title} onClick={() => setKept(!kept)}>{label}</button>
      {open && <Popped box={box} at={at} close={close}>{children}</Popped>}
    </span>
  );
}

function Popped({ box, at, close, children }: {
  box: React.RefObject<HTMLElement>; at: string; close: () => void; children: (close: () => void) => ReactNode;
}) {
  useDismiss(box, close);
  return <div className={`pop ${at}`}>{children(close)}</div>;
}
