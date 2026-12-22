export type Mode = "light" | "dark";
export type Picks = { you: string; bg: string; ok: string; bad: string };
export type Reading = { size: number; font: string; soft: boolean };
export type Look = { theme: Mode | "auto"; picks: Record<Mode, Picks>; reading?: Reading };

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
export const READING: Reading = { size: 15, font: "", soft: false };

/** A colour for each stage. `Done` is close to the text colour. */
const STAGES = {
  light: { clarifying: "#7a7f8c", investigating: "#7b46d1", building: "#b86a00", "in-review": "#0b8796", "merge-ready": "#17753f", merging: "#8a7d00", done: "#3a3f4b" },
  dark: { clarifying: "#9ba1af", investigating: "#b18cf5", building: "#eda23a", "in-review": "#3fc3d3", "merge-ready": "#5cc98a", merging: "#d6c84a", done: "#d4d8e2" },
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
