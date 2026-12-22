/* Checks that every colour a person can pick stays readable: text at 4.5 to 1, marks at 3 to 1. */
import { MARKDOWN, ORIGINAL, PRESETS, TERMINAL, contrast, derive, markdownShades } from "./src/colours.ts";

const PICKS = 4000;
const pairs = (shades) => [
  ...["frame", "side", "pane", "hover", "sel"].flatMap((on) =>
    ["ink", "ink2", "ink3", "youTx", "ok", "bad"].map((text) => [text, on, 4.5])),
  ...["ink", "ink2", "ink3", "youTx"].map((text) => [text, "youBg", 4.5]),
  ...Object.keys(shades).filter((x) => x.startsWith("at-")).map((text) => [text, "pane", 4.5]),
  ["youInk", "you", 4.5], ["actInk", "act", 4.5], ["pane", "bad", 4.5],
  ["you", "pane", 3], ["you", "side", 3], ["line2", "pane", 3],
  ["tink", "tbg", 4.5], ["tdim", "tbg", 4.5], ["tink", "tsel", 4.5], ["tok", "tbg", 3],
].map(([a, b, least]) => ({ a, b, least, got: contrast(shades[a], shades[b]) }));

const markdownPairs = [
  ...["head", "sub", "italic", "del", "n1", "n2", "n3", "b1", "b2", "b3", "on", "off", "link", "path", "key", "str", "gone", "num", "fn", "com"]
    .flatMap((x) => ["pane", "side", "code-bg", "quote-bg", "th-bg", "stripe"].map((on) => [x, on])),
  ["bold", "mark"], ["code", "code-bg"], ["quote", "quote-bg"], ["th", "th-bg"],
];

const random = () => `#${Math.floor(Math.random() * 0x1000000).toString(16).padStart(6, "0")}`;
let lowest = 99;
let failures = 0;

function check(pick, mode, soft = false) {
  for (const { a, b, least, got } of pairs({ ...derive(pick, mode, soft).shades, ...TERMINAL[mode] })) {
    if (least === 4.5) lowest = Math.min(lowest, got);
    if (got >= least) continue;
    failures += 1;
    console.error(`${mode}: ${a} on ${b} is ${got.toFixed(2)}, under ${least}`, JSON.stringify(pick));
  }
}

function checkMarkdown(pick, mode, soft = false) {
  const { shades } = derive(pick, mode, soft);
  for (const { name } of MARKDOWN) {
    const md = markdownShades(name, shades, mode);
    for (const [x, on] of markdownPairs) {
      const text = md[`md-${x}`] === "inherit" ? shades.ink : md[`md-${x}`];
      const under = shades[on] ?? (md[`md-${on}`] === "none" ? shades.pane : md[`md-${on}`]);
      const got = contrast(text, under);
      lowest = Math.min(lowest, got);
      if (got >= 4.5) continue;
      failures += 1;
      console.error(`${mode} ${name}: ${x} on ${on} is ${got.toFixed(2)}, under 4.5`, JSON.stringify(pick));
    }
  }
}

for (const { pick, mode } of PRESETS) for (const soft of [false, true]) checkMarkdown(pick, mode, soft);
for (const { pick, mode } of PRESETS) for (const soft of [false, true]) check(pick, mode, soft);
for (let i = 0; i < PICKS; i++) {
  const args = [{ you: random(), bg: random(), ok: random(), bad: random() }, i % 2 ? "light" : "dark", i % 4 > 1];
  check(...args);
  checkMarkdown(...args);
}
console.log(`${PICKS} random picks, lowest text ${lowest.toFixed(2)}, ${failures} failures`);
process.exit(failures ? 1 : 0);
