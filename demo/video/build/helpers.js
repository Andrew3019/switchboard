    const tl = gsap.timeline({ paused: true });
    const cam = (s, px, py) => {
      const x = Math.min(0, Math.max(1920 - 1920 * s, 960 - px * s));
      const y = Math.min(0, Math.max(850 - 1080 * s, 540 - py * s));
      return { scale: s, x, y };
    };
    const own = (root, txt, n = 0) => {
      const hit = [...root.querySelectorAll("*")].filter((e) => [...e.childNodes].some((c) => c.nodeType === 3 && c.textContent.trim() === txt))[n];
      if (!hit) throw new Error(`no element says ${txt}`);
      return hit;
    };
    const box = (root, el) => {
      const r = root.getBoundingClientRect(), b = el.getBoundingClientRect(), k = r.width / 1920;
      return { x: (b.left - r.left + b.width / 2) / k, y: (b.top - r.top + b.height / 2) / k, w: b.width / k, h: b.height / k };
    };
    const at = (c, p) => ({ x: c.x + p.x * c.scale, y: c.y + p.y * c.scale });
    const press = (sel, t) => {
      tl.to(sel, { scale: 0.85, duration: 0.06 }, t);
      tl.to(sel, { scale: 1, duration: 0.08 }, t + 0.06);
    };
    const frame = (root, els, pad = 40, max = 2.6) => {
      const bs = els.map((e) => box(root, e));
      const l = Math.min(...bs.map((b) => b.x - b.w / 2)) - pad, r = Math.max(...bs.map((b) => b.x + b.w / 2)) + pad;
      const t = Math.min(...bs.map((b) => b.y - b.h / 2)) - pad, btm = Math.max(...bs.map((b) => b.y + b.h / 2)) + pad;
      const s = Math.max(1, Math.min(max, 1920 / (r - l), 820 / (btm - t)));
      return cam(s, (l + r) / 2, (t + btm) / 2 + 115 / s);
    };
    const hold = (sel) => tl.fromTo(sel, { opacity: 0 }, { opacity: 0, duration: 0.01 }, 0);
    const swap = (show, hide, t) => { tl.set(show, { opacity: 1 }, t); tl.set(hide, { opacity: 0 }, t + 0.02); };
    const crop = (x, y, w) => cam(1920 / w, x + w / 2, y + (w * 9) / 32);
    const kin = (sel, t, out) => {
      tl.fromTo(sel, { opacity: 0 }, { opacity: 1, duration: 0.12 }, t);
      tl.fromTo(sel + " .w", { y: 70, opacity: 0, filter: "blur(10px)" }, { y: 0, opacity: 1, filter: "blur(0px)", duration: 0.3, ease: "expo.out", stagger: 0.07 }, t);
      tl.to(sel, { opacity: 0, y: -20, filter: "blur(8px)", duration: 0.18, ease: "power3.in" }, out);
    };
    const card = (root, title) => root.querySelector('section.agent-card a[title="' + title + '"]').closest("section");
    const said = (root, txt) => [...root.querySelectorAll(".cv .said, .cv .not-you")].find((p) => p.textContent.includes(txt));
