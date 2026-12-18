import { useState } from "react";
import { RepoState, State } from "./api";
import { needs } from "./Needs";
import { Popup } from "./Window";

type Props = { all: State; current?: RepoState; open: () => void };

export function RepoList({ all, current, open }: Props) {
  const [query, setQuery] = useState("");
  const repos = all.repos.filter(r => r.checkout.toLowerCase().includes(query.trim().toLowerCase()))
    .sort((a, b) => a.name.localeCompare(b.name));
  return <div className="repos">
    <input autoFocus className="fi" type="search" aria-label="Search repos" placeholder="Search repos"
      value={query} onChange={e => setQuery(e.target.value)} />
    <div className="scr">
      {repos.map(r => <a key={r.id} href={`/${r.id}`} aria-current={r.id === current?.id ? "page" : undefined}>
        <img src={`/api/icon/${r.id}`} alt="" />
        <span className="el" title={r.checkout}><b>{r.name}</b> {r.id === current?.id && "✓"}<br />{r.checkout}</span>
        <span>{r.working} working<br />{needs({ ...all, repos: [r] }).length} waiting</span>
      </a>)}
      {!repos.length && <p className="q pad">{query ? "No matching repos" : "No repos open"}</p>}
    </div>
    <button className="tb" onClick={open}>Open another repo</button>
  </div>;
}

export function Switcher({ all, current, open }: Props & { current: RepoState }) {
  const other = needs({ ...all, repos: all.repos.filter(r => r !== current) }).length;
  return <Popup at="repo-popup" title="Switch repo" label={<>
    <img src={`/api/icon/${current.id}`} alt="" />
    <b className="el">{current.name}</b> ▾
    <span className="cnt" title="Needs you in other repos">{other}</span>
  </>}>
    {close => <RepoList all={all} current={current} open={() => { close(); open(); }} />}
  </Popup>;
}
