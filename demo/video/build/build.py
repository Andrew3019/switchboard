"""Build the video's sb web scenes from the real page's captures and stylesheet."""
import glob
import re
import shutil
from pathlib import Path

VIDEO = Path(__file__).resolve().parents[1]
DEMO = VIDEO.parent
REPO = DEMO.parent
SFX = Path.home() / ".claude/skills/media-use/audio/assets/sfx"
SOUNDS = ["click", "click-soft", "typing", "whoosh", "whoosh-short", "pop", "impact-bass-1"]


def assets() -> None:
    """Copy fonts from the built page and sound effects from the installed media-use skill."""
    (VIDEO / "assets/fonts").mkdir(parents=True, exist_ok=True)
    for font in (REPO / "switchboard/web_dist/fonts").iterdir():
        shutil.copy(font, VIDEO / "assets/fonts" / font.name)
    (VIDEO / "assets/sfx").mkdir(parents=True, exist_ok=True)
    for name in SOUNDS:
        shutil.copy(SFX / f"{name}.mp3", VIDEO / "assets/sfx" / f"{name}.mp3")
    (VIDEO / "assets/shots").mkdir(parents=True, exist_ok=True)
    shutil.copy(DEMO / "captures/v2-timeline-full.png", VIDEO / "assets/shots/timeline-full.png")


def stylesheet() -> None:
    """The page's stylesheet, scoped to .sbapp so it cannot reach the video's own layers."""
    [path] = glob.glob(str(REPO / "switchboard/web_dist/assets/index-*.css"))
    css = Path(path).read_text().replace("#root", ".sbapp").replace("url(/fonts/", "url(fonts/")
    faces = re.findall(r"@font-face\{[^}]*\}", css)
    rest = re.sub(r"@font-face\{[^}]*\}", "", css).replace(":root", ":scope")
    theme = (DEMO / "captures/theme.css").read_text()
    base = ".sbapp{background:var(--frame);color:var(--ink);font:13.5px/1.45 var(--f);width:1920px;height:1080px;overflow:hidden}"
    (VIDEO / "assets/sbweb.css").write_text(theme + "\n" + "".join(faces) + "\n@scope (.sbapp) {" + rest + "}\n" + base + "\n")


def state(name: str, tag: str) -> str:
    """The rendered app of one capture, without ids, with local asset paths."""
    exact = DEMO / "captures" / f"{name}.html"
    [page] = [exact] if exact.exists() else (DEMO / "captures").glob(f"{name}-*.html")
    text = page.read_text()
    body = text[text.index('<div id="root">'):text.rindex("</body>")]
    body = body.replace('<div id="root">', '<div class="sbapp">', 1)
    body = body.replace('id="codex-mark"', f'data-keep="codex-{tag}"').replace("url(#codex-mark)", f"url(#codex-{tag})")
    body = re.sub(r'\sid="[^"]*"', "", body).replace('data-keep="', 'id="')
    return body.replace('src="/api/icon/switchboard"', 'src="assets/repo-icon.svg"').strip()


def scenes() -> None:
    helpers = (VIDEO / "build/helpers.js").read_text()
    look = (VIDEO / "build/look.js").read_text()
    for tpl in sorted((VIDEO / "build/scenes").glob("*.html")):
        text = tpl.read_text().replace("{{HELPERS}}", helpers).replace("{{LOOK}}", look)
        count = iter(range(100))
        text = re.sub(r"\{\{STATE ([\w-]+)\}\}", lambda m: state(m.group(1), f"{tpl.stem}-{next(count)}"), text)
        for needed in re.findall(r'own\([^,]+, "([^"]+)"', text):
            if text.count(needed) < 2:
                raise SystemExit(f"{tpl.name}: no element says {needed!r}")
        (VIDEO / "compositions" / tpl.name).write_text(text)


if __name__ == "__main__":
    assets()
    stylesheet()
    scenes()
