import { KeyboardEvent, PointerEvent, createContext, useContext, useEffect, useState } from "react";
import { useStored } from "./hooks";

export const PHONE = 720;
export const OVERLAY = 1180;
const MIDDLE = 520;
const AGENT = 320;
const GAPS = 24;
const ARROW = 16;
const CLEAR = 16;

/** Widths and heights a person has dragged. `null` is the one the page picks. */
export type Sizes = { left: number; agent: number; side: number | null; list: number | null; needs: number | null; pulls: number; pull: number | null };
const NORMAL: Sizes = { left: 296, agent: 384, side: null, list: null, needs: null, pulls: 190, pull: null };
const LIMITS: Record<keyof Sizes, [number, number]> = {
  left: [240, 420], agent: [AGENT, Infinity], side: [300, Infinity], list: [180, 480], needs: [112, 640], pulls: [90, 560], pull: [140, 700],
};

export function useWidth(): number {
  const [width, setWidth] = useState(window.innerWidth);
  useEffect(() => {
    const change = () => setWidth(window.innerWidth);
    window.addEventListener("resize", change);
    return () => window.removeEventListener("resize", change);
  }, []);
  return width;
}

export function useSizes(width: number, leftShown: boolean) {
  const [sizes, setSizes] = useStored<Sizes>("sb:sizes", NORMAL);
  const room = width > OVERLAY ? width - GAPS - MIDDLE - AGENT : width - 440;
  const left = Math.max(LIMITS.left[0], Math.min(sizes.left, room));
  const beside = width - GAPS - (leftShown ? left : 0) - (width > OVERLAY ? MIDDLE : CLEAR);
  const agent = Math.max(AGENT, Math.min(sizes.agent, beside));
  return {
    sizes: { ...sizes, left, agent },
    set: (name: keyof Sizes, px: number) =>
      setSizes((was) => ({ ...was, [name]: Math.round(Math.max(LIMITS[name][0], Math.min(LIMITS[name][1], px))) })),
    reset: () => setSizes(NORMAL),
  };
}

export const SizesContext = createContext<ReturnType<typeof useSizes>>(null!);

/** The edge between two cards. It drags, and the arrow keys move it. */
export function Edge({ of, side, label }: { of: keyof Sizes; side: "right" | "left" | "bottom"; label: string }) {
  const { set } = useContext(SizesContext);
  const wide = side !== "bottom";
  const sign = side === "left" ? -1 : 1;
  const size = (el: HTMLElement) => (wide ? el.parentElement!.offsetWidth : el.parentElement!.offsetHeight);
  const press = (e: PointerEvent<HTMLDivElement>) => {
    if (e.button) return;
    e.preventDefault();
    const at = wide ? e.clientX : e.clientY;
    const was = size(e.currentTarget);
    const move = (m: globalThis.PointerEvent) => set(of, was + sign * ((wide ? m.clientX : m.clientY) - at));
    const up = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
      window.removeEventListener("pointercancel", up);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
    window.addEventListener("pointercancel", up);
  };
  const key = (e: KeyboardEvent<HTMLDivElement>) => {
    const by = { ArrowRight: 1, ArrowLeft: -1, ArrowDown: 1, ArrowUp: -1 }[e.key];
    if (!by || (e.key === "ArrowLeft" || e.key === "ArrowRight") !== wide) return;
    e.preventDefault();
    set(of, size(e.currentTarget) + sign * by * ARROW);
  };
  return (
    <div
      className={`edge ${side}`}
      role="separator"
      aria-label={label}
      aria-orientation={wide ? "vertical" : "horizontal"}
      tabIndex={0}
      onPointerDown={press}
      onKeyDown={key}
    />
  );
}
