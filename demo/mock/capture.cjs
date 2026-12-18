// Opens each demo state at 1920x1080, makes the clicks some states need, and saves a PNG, the rendered DOM, and the theme's colours.
const fs = require("fs");
const path = require("path");
const puppeteer = require(process.env.PUPPETEER || "puppeteer");

const base = process.argv[2] || "http://127.0.0.1:8765";
const only = process.argv.slice(3);
const out = path.join(__dirname, "..", "captures");
const settle = (ms = 2500) => new Promise((r) => setTimeout(r, ms));
const pr = (n) => encodeURIComponent(`https://github.com/example/switchboard/pull/${n}`);

async function click(page, selector, text) {
  const find = (sel, t) => [...document.querySelectorAll(sel)].find((b) => b.textContent.includes(t) && !b.disabled);
  await page.waitForFunction(find, { timeout: 15000 }, selector, text);
  await page.evaluate((sel, t) => [...document.querySelectorAll(sel)].find((b) => b.textContent.includes(t) && !b.disabled).click(), selector, text);
  await settle(1200);
}

async function visit(page, hash) {
  await page.evaluate((h) => { location.hash = h; }, hash);
  await settle();
}

async function save(page, name) {
  await page.evaluate(() => document.fonts.ready);
  await page.screenshot({ path: path.join(out, `${name}.png`) });
  fs.writeFileSync(path.join(out, `${name}.html`), await page.evaluate(() => document.documentElement.outerHTML));
  console.log("saved", name);
}

const approve = async (p, n) => {
  await visit(p, `#/pr?repo=switchboard&url=${pr(n)}&tab=decision`);
  await click(p, "button.b.y", "Approve merge");
};

const pickAgent = async (p, name) => {
  await click(p, "button.pick", "");
  await click(p, "button.agr", name);
};

const STEPS = {
  "v2-created": (p) => click(p, "button.b", "Start"),
  "v2-research-panel": (p) => pickAgent(p, "researcher-diff-viewer"),
  "v2-picked": (p) => click(p, "button.op", "react-diff-view"),
  "v2-sent": async (p) => { await click(p, "button.op", "react-diff-view"); await click(p, "button.b", "Send answer"); },
  "v2-talk": (p) => pickAgent(p, "worker-diff-api"),
  "v2-merging": async (p) => {
    await click(p, "button.b.y", "Approve merge");
    await approve(p, 432);
    await visit(p, `#/pr?repo=switchboard&url=${pr(433)}&tab=decision`);
    await p.click(".alsoq input[type=checkbox]");
    await settle(800);
    await save(p, "v2-merging-433-ticked");
    await click(p, "button.b.y", "Approve merge");
    await save(p, "v2-merging-433");
    await visit(p, "#/task?repo=switchboard&id=t50");
  },
  "v2-timeline": async (p) => {
    for (const b of await p.$$("button.tl-head[aria-expanded=false]")) await b.click();
    await settle(800);
    const extra = await p.evaluate(() => {
      const box = [...document.querySelectorAll(".scr")].sort((a, b) => b.scrollHeight - a.scrollHeight)[0];
      box.scrollTop = 0;
      return box.scrollHeight - box.clientHeight;
    });
    await p.setViewport({ width: 1920, height: 1080 + extra, deviceScaleFactor: 2 });
    await settle(1200);
    await save(p, "v2-timeline-full");
    await p.setViewport({ width: 1920, height: 1080, deviceScaleFactor: 2 });
    await settle(1200);
    await p.evaluate(() => document.querySelectorAll(".scr").forEach((x) => { x.scrollTop = 0; }));
  },
  "v2-track-4": (p) => click(p, "button.tb", "Show finished"),
};

(async () => {
  const states = (await (await fetch(`${base}/demo`)).text()).match(/\/demo\/([\w-]+)/g).map((s) => s.slice(6));
  const browser = await puppeteer.launch({ headless: true, defaultViewport: { width: 1920, height: 1080, deviceScaleFactor: 2 } });
  try {
    for (const name of states.filter((s) => !only.length || only.includes(s))) {
      const page = await browser.newPage();
      await page.emulateMediaFeatures([{ name: "prefers-color-scheme", value: "dark" }]);
      await page.goto(`${base}/demo/${name}`);
      await page.waitForFunction(() => location.pathname !== "/" && !location.pathname.startsWith("/demo") && document.querySelector(".app"));
      await settle();
      if (STEPS[name]) {
        await STEPS[name](page);
        await settle();
      }
      await save(page, name);
      if (!fs.existsSync(path.join(out, "theme.css"))) {
        const style = await page.evaluate(() => document.documentElement.getAttribute("style"));
        fs.writeFileSync(path.join(out, "theme.css"), `:root {\n  ${style.split(";").map((s) => s.trim()).filter(Boolean).join(";\n  ")};\n}\n`);
      }
      await page.close();
    }
  } finally {
    await browser.close();
  }
})();
