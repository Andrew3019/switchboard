import { useState } from "react";
import { Look, Mode, ORIGINAL, Picks, derive } from "./colours";

const THEMES: [Look["theme"], string][] = [["light", "Light"], ["dark", "Dark"], ["auto", "Automatic"]];
const COLOURS: [keyof Picks, string, string][] = [
  ["you", "Needs you", "Questions and merges"],
  ["bg", "Background", "Every panel follows this"],
  ["ok", "Working and ready", "Dots and stages"],
  ["bad", "Stuck and failing", "Triangles and warnings"],
];
const CODE = /^#[0-9a-f]{6}$/;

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

/** The theme and the four colours a person picks. The page changes while they drag. */
export function Settings({ look, setLook, mode, resetSizes }: {
  look: Look; setLook: (look: Look) => void; mode: Mode; resetSizes?: () => void;
}) {
  const picks = look.picks[mode];
  const { moved } = derive(picks, mode);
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
        <h4>Colours in {mode}</h4>
        {COLOURS.map(([key, name, hint]) => (
          <Colour key={key} name={name} hint={hint} value={picks[key]} onPick={(code) => setPicks({ ...picks, [key]: code })} />
        ))}
        <p className="q">{said || `${mode === "dark" ? "Light" : "Dark"} keeps its own colours. Text shades follow by themselves.`}</p>
        {COLOURS.some(([key]) => picks[key] !== ORIGINAL[mode][key]) && (
          <button className="b" onClick={() => setPicks(ORIGINAL[mode])}>Back to the original colours</button>
        )}
      </div>
      {resetSizes && (
        <div>
          <h4>Panels</h4>
          <button className="b" onClick={resetSizes}>Put sizes back to normal</button>
        </div>
      )}
    </>
  );
}
