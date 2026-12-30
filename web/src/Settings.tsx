import { useContext, useMemo, useState } from "react";
import { post } from "./api";
import { Look, MARKDOWN, Mode, ORIGINAL, PRESETS, Picks, READING, Reading, Space, derive, markdownShades } from "./colours";
import { usePoll } from "./hooks";
import { Saved, WorkContext } from "./Stats";

const THEMES: [Look["theme"], string][] = [["light", "Light"], ["dark", "Dark"], ["auto", "Automatic"]];
const COLOURS: [keyof Picks, string, string][] = [
  ["you", "Needs you", "Questions and merges"],
  ["bg", "Background", "Every panel follows this"],
  ["ok", "Working and ready", "Dots and stages"],
  ["bad", "Stuck and failing", "Triangles and warnings"],
];
const SPACING: [Space, string][] = [["tight", "Tight"], ["normal", "Normal"], ["roomy", "Roomy"]];
const CODE = /^#[0-9a-f]{6}$/;
const BUILT_IN: [string, string][] = [["", "Geist"], ["Geist Mono", "Geist Mono"], ["system-ui", "This computer's own"]];
const FONTS = [
  "SF Mono", "Menlo", "Monaco", "JetBrains Mono", "Fira Code", "IBM Plex Mono", "Cascadia Code", "Source Code Pro",
  "Hack", "Iosevka", "MesloLGS NF", "MesloLGS Nerd Font Mono", "PT Mono", "Andale Mono", "Ubuntu Mono", "Courier New",
  "Helvetica Neue", "Inter", "Georgia", "Charter",
];

/** Whether the browser draws `name` from a font on this computer, judged by text width against two fallbacks. */
function installed(name: string) {
  const pen = document.createElement("canvas").getContext("2d")!;
  const sample = "mmmmmmmmmmlli10OO";
  return ["monospace", "serif"].some((base) => {
    pen.font = `40px ${base}`;
    const without = pen.measureText(sample).width;
    pen.font = `40px "${name}", ${base}`;
    return pen.measureText(sample).width !== without;
  });
}

function ReadingSettings({ reading, setReading }: { reading: Reading; setReading: (next: Reading) => void }) {
  const found = useMemo(() => FONTS.filter(installed), []);
  const fonts: [string, string][] = [...BUILT_IN, ...found.map((f): [string, string] => [f, f])];
  const listed = fonts.some(([value]) => value === reading.font);
  const [typed, setTyped] = useState(listed ? "" : reading.font);
  return (
    <div className="rd">
      <h4>Reading</h4>
      <p className="q">For agent conversations and markdown files.</p>
      <label>
        <span>Text size <span className="q">{reading.size}px</span></span>
        <input type="range" min={12} max={20} step={0.5} value={reading.size} onChange={(e) => setReading({ ...reading, size: Number(e.target.value) })} />
      </label>
      <label>
        <span>Font</span>
        <select value={listed ? reading.font : "other"} onChange={(e) => {
          if (e.target.value === "other") return;
          setTyped("");
          setReading({ ...reading, font: e.target.value });
        }}>
          {fonts.map(([value, name]) => <option key={value} value={value}>{name}</option>)}
          <option value="other" disabled={!typed}>{typed || "Another, typed below"}</option>
        </select>
      </label>
      <input
        className="fi"
        type="text"
        aria-label="Another font on this computer"
        placeholder="Another font on this computer"
        spellCheck={false}
        value={typed}
        onChange={(e) => {
          setTyped(e.target.value);
          setReading({ ...reading, font: e.target.value.trim() });
        }}
      />
      <div className="seg" role="group" aria-label="Spacing">
        {SPACING.map(([space, name]) => (
          <button key={space} aria-pressed={reading.space === space} onClick={() => setReading({ ...reading, space })}>{name}</button>
        ))}
      </div>
      <p className="q">Spacing applies everywhere markdown is shown.</p>
      <div className="seg" role="group" aria-label="Text brightness">
        <button aria-pressed={!reading.soft} onClick={() => setReading({ ...reading, soft: false })}>Full contrast</button>
        <button aria-pressed={reading.soft} onClick={() => setReading({ ...reading, soft: true })}>Softer text</button>
      </div>
      <p className="q">Softer text applies to the whole page.</p>
    </div>
  );
}

function Colour({ name, hint, value, onPick }: {
  name: string; hint: string; value: string; onPick: (code: string) => void;
}) {
  const [typed, setTyped] = useState<string | null>(null);
  return (
    <div className="cp">
      <input type="color" aria-label={name} value={value} onChange={(e) => onPick(e.target.value)} />
      <span><b>{name}</b><br /><span className="q">{hint}</span></span>
      <input
        type="text"
        aria-label={`${name}, as a code`}
        maxLength={7}
        spellCheck={false}
        value={typed ?? value}
        onChange={(e) => {
          const code = e.target.value.trim().toLowerCase();
          setTyped(e.target.value);
          if (CODE.test(code)) onPick(code);
        }}
        onBlur={() => setTyped(null)}
      />
    </div>
  );
}

function Keepalive() {
  const { data, load } = usePoll<{ enabled: boolean }>("/api/keepalive", 20000);
  const [failed, setFailed] = useState<string | null>(null);
  const work = useContext(WorkContext);
  const set = async (enabled: boolean) => {
    const done = await post("/api/computer/local/keepalive/set", { enabled });
    setFailed(done.ok ? null : done.error ?? "That did not work.");
    load();
  };
  return (
    <div className="rd">
      <h4>Keep idle agents ready</h4>
      <div className="seg" role="group" aria-label="Keep idle agents ready">
        <button aria-pressed={data?.enabled === true} onClick={() => set(true)}>On</button>
        <button aria-pressed={data?.enabled === false} onClick={() => set(false)}>Off</button>
      </div>
      <p className="q">Claude agents stay cheap to come back to for 12 hours. Nothing shows in their chat.</p>
      {work && <Saved agents={work.agents} days={work.days} />}
      {failed && <p className="q">{failed}</p>}
    </div>
  );
}

/** The theme and the four colours a person picks. The page changes while they drag. */
export function Settings({ look, setLook, mode, resetSizes }: {
  look: Look; setLook: (look: Look) => void; mode: Mode; resetSizes?: () => void;
}) {
  const picks = look.picks[mode];
  const reading = { ...READING, ...look.reading };
  const { moved, shades } = derive(picks, mode, reading.soft);
  const setPicks = (next: Picks) => setLook({ ...look, picks: { ...look.picks, [mode]: next } });
  const said = [
    moved.bg && `The background is shown a little ${mode === "dark" ? "darker" : "lighter"} than you picked, so text stays readable.`,
    moved.you && "The Needs you colour is shown a little stronger, so it stands out from the background.",
    ...(["ok", "bad"] as const).map((k) => moved[k] && picks[k] !== ORIGINAL[mode][k] && `${COLOURS.find(([key]) => key === k)![1]} is shown a little ${mode === "dark" ? "lighter" : "darker"}, so it stays readable.`),
  ].filter(Boolean).join(" ");
  return (
    <>
      <div>
        <h4>Theme</h4>
        <div className="seg" role="group" aria-label="Theme">
          {THEMES.map(([theme, label]) => (
            <button key={theme} aria-pressed={look.theme === theme} onClick={() => setLook({ ...look, theme })}>{label}</button>
          ))}
        </div>
      </div>
      <div>
        <h4>Colour sets</h4>
        <div className="sets">
          {PRESETS.map(({ name, mode: on, pick }) => {
            const shades = derive(pick, on).shades;
            const chosen = mode === on && (Object.keys(pick) as (keyof Picks)[]).every((k) => picks[k] === pick[k]);
            return (
              <button key={name} aria-pressed={chosen} onClick={() => setLook({ ...look, theme: on, picks: { ...look.picks, [on]: pick } })}>
                <span className="chip" style={{ background: shades.pane, borderColor: shades.line }}>
                  <i style={{ background: shades.you }} /><b style={{ background: shades.ink }} />
                </span>
                {name}
              </button>
            );
          })}
        </div>
      </div>
      <div>
        <h4>Colours in {mode}</h4>
        {COLOURS.map(([key, name, hint]) => (
          <Colour key={key} name={name} hint={hint} value={picks[key]} onPick={(code) => setPicks({ ...picks, [key]: code })} />
        ))}
        <p className="q">{said || `${mode === "dark" ? "Light" : "Dark"} keeps its own colours. Text shades follow by themselves.`}</p>
        {COLOURS.some(([key]) => picks[key] !== ORIGINAL[mode][key]) && (
          <button className="b" onClick={() => setPicks(ORIGINAL[mode])}>Back to the original colours</button>
        )}
      </div>
      <div>
        <h4>Markdown colours</h4>
        <div className="sets">
          {MARKDOWN.map(({ name, hint }) => {
            const md = markdownShades(name, shades, mode);
            return (
              <button key={name} title={hint} aria-pressed={(look.markdown ?? MARKDOWN[0].name) === name} onClick={() => setLook({ ...look, markdown: name })}>
                <span className="words" style={{ background: shades.pane, borderColor: shades.line, color: shades.ink }}>
                  <span style={{ color: md["md-head"], fontWeight: 600 }}>Heading</span>
                  <span><span style={{ color: md["md-n1"], fontWeight: Number(md["md-marker"]) }}>1.</span> <b style={{ color: md["md-bold"], background: md["md-mark"] }}>Bold</b></span>
                </span>
                {name}
              </button>
            );
          })}
        </div>
      </div>
      <ReadingSettings reading={reading} setReading={(next) => setLook({ ...look, reading: next })} />
      <Keepalive />
      {resetSizes && (
        <div>
          <h4>Panels</h4>
          <button className="b" onClick={resetSizes}>Put sizes back to normal</button>
        </div>
      )}
    </>
  );
}
