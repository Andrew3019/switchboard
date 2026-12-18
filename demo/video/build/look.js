    const tl = gsap.timeline({ paused: true });
    const pt = (el) => {
      const r = el.closest("[data-composition-id]").getBoundingClientRect(), b = el.getBoundingClientRect(), k = r.width / 1920;
      return { x: (b.left - r.left + b.width / 2) / k, y: (b.top - r.top + b.height / 2) / k };
    };
    const kin = (sel, t, out) => {
      tl.fromTo(sel, { opacity: 0 }, { opacity: 1, duration: 0.1 }, t);
      tl.fromTo(sel + " .w", { y: 60, opacity: 0, filter: "blur(10px)" }, { y: 0, opacity: 1, filter: "blur(0px)", duration: 0.35, ease: "expo.out", stagger: 0.06 }, t);
      tl.to(sel, { opacity: 0, y: -16, filter: "blur(8px)", duration: 0.2, ease: "power2.in" }, out);
    };
    const grow = (sel, h, t) => {
      tl.fromTo(sel, { height: 0 }, { height: h, duration: 0.45, ease: "power3.out" }, t);
      tl.fromTo(sel + " > *", { opacity: 0, x: -36, scale: 0.96, transformOrigin: "0% 50%" }, { opacity: 1, x: 0, scale: 1, duration: 0.5, ease: "back.out(1.7)" }, t + 0.08);
      tl.fromTo(sel + " > *", { backgroundColor: "rgba(106,152,255,0.16)" }, { backgroundColor: "rgba(106,152,255,0)", duration: 0.9, ease: "power2.out" }, t + 0.15);
    };
    const appear = (sel, t) => tl.fromTo(sel, { opacity: 0, y: 26, scale: 0.98 }, { opacity: 1, y: 0, scale: 1, duration: 0.45, ease: "expo.out" }, t);
    const press = (cur, t) => { tl.to(cur, { scale: 0.85, duration: 0.06 }, t); tl.to(cur, { scale: 1, duration: 0.08 }, t + 0.06); };
    const COL = ["#8d929c", "#b18cf5", "#eda23a", "#3fc3d3", "#5cc98a", "#d6c84a", "#d4d8e2"];
    const NAMES = ["Clarifying", "Investigating", "Building", "In review", "Merge ready", "Merging", "Done"];
    const stage = (el, n, t, d = 0.25) => {
      const label = el.querySelector(".sl"), dots = el.querySelectorAll(".dots b");
      dots.forEach((b, i) => tl.to(b, { backgroundColor: i <= n ? COL[n] : "#3a3d44", duration: d }, t));
      tl.to(label, { color: COL[n], duration: d }, t);
      tl.set(label, { textContent: NAMES[n] }, t);
    };
    const setStage = (el, n) => {
      el.querySelectorAll(".dots b").forEach((b, i) => { b.style.backgroundColor = i <= n ? COL[n] : "#3a3d44"; });
      el.querySelector(".sl").style.color = COL[n];
      el.querySelector(".sl").textContent = NAMES[n];
    };
    const px = (sel, d) => () => pt(document.querySelector(sel)).x + d;
    const py = (sel, d) => () => pt(document.querySelector(sel)).y + d;
