import { useEffect, useState } from "react";

const VIEWS = ["needs", "activity", "task", "pr", "read", "agent", "terminal", "terminals", "agents", "track", "stats", "later"] as const;

export type Where = { view: (typeof VIEWS)[number]; get: (name: string) => string; hash: string };

/** What an address asks for. Every address the page has ever had still works. */
export function parse(hash: string): Where {
  const [view, query] = hash.replace(/^#\/?/, "").split("?");
  const p = new URLSearchParams(query || "");
  return { view: VIEWS.find((v) => v === view) ?? "needs", get: (name) => p.get(name) || "", hash };
}

export function useWhere(): Where {
  const [where, setWhere] = useState(() => parse(window.location.hash));
  useEffect(() => {
    const change = () => setWhere(parse(window.location.hash));
    window.addEventListener("hashchange", change);
    return () => window.removeEventListener("hashchange", change);
  }, []);
  return where;
}

export const go = (hash: string) => {
  window.location.hash = hash;
};
