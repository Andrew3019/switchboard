export type Mode = "light" | "dark";
export type Picks = { you: string; bg: string; ok: string; bad: string };
export type Space = "tight" | "normal" | "roomy";
export type Reading = { size: number; font: string; soft: boolean; space: Space };
export type Look = { theme: Mode | "auto"; picks: Record<Mode, Picks>; reading?: Partial<Reading>; markdown?: string };

/** The four colours a person picks, as they come. Every other shade is worked out from them. */
export const ORIGINAL: Record<Mode, Picks> = {
  light: { you: "#1d5bff", bg: "#ffffff", ok: "#17753f", bad: "#bd2618" },
  dark: { you: "#6a98ff", bg: "#1d1f23", ok: "#5cc98a", bad: "#ff8d80" },
};

/** Ready-made sets of picks, each for one mode. */
export const PRESETS: { name: string; mode: Mode; pick: Picks }[] = [
  { name: "Light", mode: "light", pick: ORIGINAL.light },
  { name: "Paper", mode: "light", pick: { you: "#2f5fd0", bg: "#f5f0e6", ok: "#276634", bad: "#ac241d" } },
  { name: "Soft grey", mode: "light", pick: { you: "#3a62c9", bg: "#eceef1", ok: "#1f6540", bad: "#a7271d" } },
  { name: "Dark", mode: "dark", pick: ORIGINAL.dark },
  { name: "Dim", mode: "dark", pick: { you: "#8aa8f0", bg: "#24262a", ok: "#79c79a", bad: "#f19a8f" } },
  { name: "Terminal", mode: "dark", pick: { you: "#6a98ff", bg: "#0f1012", ok: "#74cf9a", bad: "#ff8d80" } },
];

/** How conversations and markdown pages are set. An empty font means the page's own sans. */
export const READING: Reading = { size: 15, font: "", soft: false, space: "normal" };

/** A colour for each stage. `Done` is close to the text colour. */
const STAGES = {
  light: { clarifying: "#7a7f8c", investigating: "#7b46d1", building: "#b86a00", "in-review": "#0b8796", "merge-ready": "#17753f", merging: "#8a7d00", done: "#3a3f4b" },
  dark: { clarifying: "#9ba1af", investigating: "#b18cf5", building: "#eda23a", "in-review": "#3fc3d3", "merge-ready": "#5cc98a", merging: "#d6c84a", done: "#d4d8e2" },
};

/** The gaps of rendered markdown, by the spacing a person picks. */
export const SPACES: Record<Space, Record<string, string>> = {
  tight: { "md-line": "1.45", "md-gap": "5px", "md-item": "1px" },
  normal: { "md-line": "1.6", "md-gap": "10px", "md-item": "4px" },
  roomy: { "md-line": "1.75", "md-gap": "16px", "md-item": "9px" },
};

type Levels = [string, string, string];
/** A part left out looks like the text around it. Backgrounds are written for the original panel colour. */
type Palette = {
  head?: string; sub?: string; bold?: string; mark?: string; italic?: string; numbers: Levels; bullets: Levels;
  code?: string; codeBg?: string; bar: string; quoteBg?: string; headerBg: string; keyword: string; number: string; fn?: string;
};

/** The colours of rendered markdown. A null palette leaves markdown in the text colour. */
export const MARKDOWN: { name: string; hint: string; colours: Record<Mode, Palette> | null }[] = [
  {
    name: "Colourful", hint: "Every part has its own colour.",
    colours: {
      light: {
        head: "#6d3fc0", sub: "#8a3f9e", bold: "#b4480f", italic: "#7a5c00",
        numbers: ["#c2255c", "#a8437c", "#8f4f86"], bullets: ["#0b7a6d", "#3f7566", "#57705f"],
        code: "#0f6674", codeBg: "#eaf4f5", bar: "#6d3fc0", quoteBg: "#f6f2fc", headerBg: "#f3eefb",
        keyword: "#6d3fc0", number: "#b4480f", fn: "#0b5cad",
      },
      dark: {
        head: "#c3a6ff", sub: "#dba0e8", bold: "#ffb27a", italic: "#e3c872",
        numbers: ["#ff9cc0", "#e39bc4", "#c9a0c8"], bullets: ["#62d0bf", "#8cc7b4", "#a5bfae"],
        code: "#7fd6e2", codeBg: "#22343a", bar: "#c3a6ff", quoteBg: "#26232f", headerBg: "#2a2636",
        keyword: "#c3a6ff", number: "#ffb27a", fn: "#8fbcf5",
      },
    },
  },
  {
    name: "Warm", hint: "Rust, red and olive.",
    colours: {
      light: {
        head: "#9c3d1a", sub: "#8a5a00", bold: "#b3261e", italic: "#6b5a2e",
        numbers: ["#a8480c", "#8f5a2b", "#7a644b"], bullets: ["#8a5a00", "#7a6335", "#6f644d"],
        code: "#5f6414", codeBg: "#f5f3e4", bar: "#c98a3a", quoteBg: "#fbf5ec", headerBg: "#f8eee2",
        keyword: "#9c3d1a", number: "#b3261e", fn: "#8a5a00",
      },
      dark: {
        head: "#ffab85", sub: "#eec27a", bold: "#ff9b8f", italic: "#d8c79a",
        numbers: ["#ffb066", "#dca87c", "#c2a892"], bullets: ["#eec27a", "#cfb98a", "#b8ae98"],
        code: "#c9cf7a", codeBg: "#2b2c1e", bar: "#c98a3a", quoteBg: "#29241e", headerBg: "#2e2620",
        keyword: "#ffab85", number: "#ff9b8f", fn: "#eec27a",
      },
    },
  },
  {
    name: "Cool", hint: "Blue, teal and violet.",
    colours: {
      light: {
        head: "#1f5fa8", sub: "#0f6674", bold: "#5b3fc4", italic: "#3d6a78",
        numbers: ["#0a7080", "#3d7080", "#526b75"], bullets: ["#3b62b5", "#5069a0", "#5f6d90"],
        code: "#0f6b5c", codeBg: "#e8f5f1", bar: "#1f8a9c", quoteBg: "#eff7f9", headerBg: "#e9f1fb",
        keyword: "#1f5fa8", number: "#5b3fc4", fn: "#1f5fa8",
      },
      dark: {
        head: "#8fc4ff", sub: "#7fd6e2", bold: "#b9a8ff", italic: "#a5cbd6",
        numbers: ["#5fd4e0", "#8cc3cc", "#a3b8be"], bullets: ["#93b4ff", "#a0b3df", "#a9b3cc"],
        code: "#7ddcc0", codeBg: "#1f332f", bar: "#4fb3c4", quoteBg: "#202a2f", headerBg: "#222c3a",
        keyword: "#8fc4ff", number: "#b9a8ff", fn: "#8fc4ff",
      },
    },
  },
  {
    name: "Highlighter", hint: "Bold is marked like a yellow pen.",
    colours: {
      light: {
        mark: "#ffe98a", numbers: ["#9a5b00", "#80663a", "#4f5158"], bullets: ["#9a5b00", "#80663a", "#4f5158"],
        bar: "#e0b400", headerBg: "#fff6cf", keyword: "#9a5b00", number: "#9a5b00",
      },
      dark: {
        bold: "#fff0b3", mark: "#574814", numbers: ["#f0c95c", "#cdb883", "#b4b9c2"], bullets: ["#f0c95c", "#cdb883", "#b4b9c2"],
        bar: "#c79f1a", headerBg: "#332e1c", keyword: "#f0c95c", number: "#f0c95c",
      },
    },
  },
  { name: "Plain", hint: "Everything in the text colour.", colours: null },
];

const MARKS = {
  light: { off: "#9a5b00", quiet: "#646a76", line: "#c3c6cd", stripe: "#f7f8fa" },
  dark: { off: "#eda23a", quiet: "#9ba1af", line: "#4a4c4f", stripe: "#222529" },
};

/** The terminal's own colours, which no pick changes. */
export const TERMINAL = {
  light: { tbg: "#202227", tink: "#e6e8eb", tdim: "#a0a5ae", tok: "#7bd5a0", tsel: "#3a4560" },
  dark: { tbg: "#0b0c0e", tink: "#dfe2e6", tdim: "#989da7", tok: "#74cf9a", tsel: "#33405e" },
};

const WHITE = "#ffffff";
const BLACK = "#000000";
const COOL = "#101a36";

const parts = (hex: string) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16));

const mix = (a: string, b: string, share: number) => {
  const to = parts(b);
  return `#${parts(a)
    .map((v, i) => Math.round(v + (to[i] - v) * share).toString(16).padStart(2, "0"))
    .join("")}`;
};

const light = (hex: string) => {
  const [r, g, b] = parts(hex)
    .map((v) => v / 255)
    .map((v) => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};

export const contrast = (a: string, b: string) => {
  const [high, low] = [light(a), light(b)].sort((p, q) => q - p);
  return (high + 0.05) / (low + 0.05);
};

/** Move a colour toward `to` in small steps until it reads at `least` on every background. */
function until(colour: string, to: string, on: string[], least: number): string {
  for (let share = 0; share <= 1; share += 0.02) {
    const moved = mix(colour, to, share);
    if (on.every((b) => contrast(moved, b) >= least)) return moved;
  }
  return to;
}

/** Every shade of the page, from the four picks. `soft` dims the text toward the background. `moved` names the picks that had to shift to stay readable. */
export function derive(pick: Picks, mode: Mode, soft = false) {
  const dark = mode === "dark";
  const far = dark ? WHITE : BLACK;
  const near = dark ? BLACK : WHITE;
  const line = dark ? WHITE : COOL;
  const panels = (p: string) =>
    dark
      ? { pane: p, side: mix(p, BLACK, 0.2), frame: mix(p, BLACK, 0.46), hover: mix(p, WHITE, 0.045), sel: mix(p, WHITE, 0.1) }
      : { pane: p, side: mix(p, COOL, 0.04), frame: mix(p, COOL, 0.09), hover: mix(p, COOL, 0.07), sel: mix(p, COOL, 0.13) };
  let pane = pick.bg;
  for (let i = 1; i <= 50 && contrast(far, panels(pane).sel) < 11; i++) pane = mix(pick.bg, near, i / 50);
  const panel = panels(pane);
  const all = Object.values(panel);
  const you = until(pick.you, far, [pane, panel.side], 3);
  const youBg = mix(pane, you, dark ? 0.2 : 0.075);
  const under = [...all, youBg];
  const strong = mix(mix(far, pick.bg, dark ? 0.06 : 0), dark ? "#dfe6f5" : "#161a24", 0.9);
  const ink = soft ? until(mix(strong, pane, 0.22), far, under, 7) : until(strong, far, under, 10);
  const ok = until(pick.ok, far, all, 4.6);
  const bad = until(pick.bad, far, all, 4.6);
  const shades = {
    ...panel,
    line: mix(pane, line, dark ? 0.09 : 0.14),
    line2: until(mix(pane, far, 0.4), far, [pane], 3.2),
    line3: mix(pane, line, dark ? 0.2 : 0.25),
    track: mix(pane, line, dark ? 0.2 : 0.21),
    you,
    youBg,
    youInk: [WHITE, "#0b0f1a", BLACK].find((x) => contrast(x, you) >= 4.5)!,
    youTx: until(pick.you, far, under, 4.6),
    ink,
    ink2: until(mix(ink, pane, 0.26), ink, under, 6),
    ink3: until(mix(ink, pane, 0.46), ink, under, 4.6),
    ok,
    bad,
    ...Object.fromEntries(Object.entries(STAGES[mode]).map(([stage, colour]) => [`at-${stage}`, until(colour, far, [pane], 4.6)])),
    act: ink,
    actInk: pane,
  };
  return { shades, moved: { bg: pane !== pick.bg, you: you !== pick.you, ok: ok !== pick.ok, bad: bad !== pick.bad } };
}

/** Every colour of rendered markdown in the preset called `name`, moved where needed to stay readable on the page. */
export function markdownShades(name: string | undefined, shades: ReturnType<typeof derive>["shades"], mode: Mode): Record<string, string> {
  const { pane, side, ink, ink2, line2, youTx, ok, bad } = shades;
  const colours = (MARKDOWN.find((p) => p.name === name) ?? MARKDOWN[0]).colours;
  const same = "inherit";
  if (!colours) {
    return {
      "md-head": same, "md-sub": same, "md-bold": same, "md-mark": "none", "md-italic": same, "md-del": same,
      "md-n1": same, "md-n2": same, "md-n3": same, "md-b1": same, "md-b2": same, "md-b3": same, "md-marker": "400",
      "md-on": same, "md-off": same, "md-link": youTx, "md-path": youTx, "md-bold-link": youTx, "md-bold-path": youTx, "md-bold-line": "none", "md-code": same, "md-code-bg": side,
      "md-key": same, "md-str": same, "md-gone": same, "md-num": same, "md-fn": same, "md-com": same,
      "md-quote": ink2, "md-bar": line2, "md-quote-bg": "none", "md-quote-pad": "0",
      "md-th": same, "md-th-bg": "none", "md-line-c": line2, "md-stripe": "none",
    };
  }
  const p = colours[mode];
  const far = mode === "dark" ? WHITE : BLACK;
  const from = parts(ORIGINAL[mode].bg);
  const on = parts(pane);
  const behind = (hex: string) =>
    `#${parts(hex).map((v, i) => Math.min(255, Math.max(0, v - from[i] + on[i])).toString(16).padStart(2, "0")).join("")}`;
  const mark = p.mark && behind(p.mark);
  const codeBg = p.codeBg ? behind(p.codeBg) : side;
  const quoteBg = p.quoteBg && behind(p.quoteBg);
  const headerBg = behind(p.headerBg);
  const { off, quiet, line } = MARKS[mode];
  const stripe = behind(MARKS[mode].stripe);
  const anywhere = [pane, side, codeBg, quoteBg ?? pane, headerBg, stripe];
  const read = (colour: string, under = anywhere) => until(colour, far, under, 4.6);
  const own = (colour: string | undefined, under?: string[]) => (colour ? read(colour, under) : same);
  const link = read(youTx);
  const path = read(p.code ?? youTx);
  return {
    "md-head": own(p.head), "md-sub": own(p.sub), "md-bold": own(p.bold, mark ? [mark] : undefined), "md-mark": mark ?? "none",
    "md-italic": own(p.italic), "md-del": read(quiet),
    ...Object.fromEntries(p.numbers.map((c, i) => [`md-n${i + 1}`, read(c)])),
    ...Object.fromEntries(p.bullets.map((c, i) => [`md-b${i + 1}`, read(c)])),
    "md-marker": "650",
    "md-on": read(ok), "md-off": read(off), "md-link": link, "md-path": path,
    "md-bold-link": mark ? same : link, "md-bold-path": mark ? same : path, "md-bold-line": mark ? "underline" : "none",
    "md-code": own(p.code, [codeBg]), "md-code-bg": codeBg,
    "md-key": read(p.keyword), "md-str": read(ok), "md-gone": read(bad), "md-num": read(p.number), "md-fn": own(p.fn), "md-com": read(quiet),
    "md-quote": read(ink2, [quoteBg ?? pane]), "md-bar": p.bar, "md-quote-bg": quoteBg ?? "none", "md-quote-pad": "6px",
    "md-th": p.head ? read(p.head, [headerBg]) : read(ink, [headerBg]), "md-th-bg": headerBg,
    "md-line-c": behind(line), "md-stripe": stripe,
  };
}
