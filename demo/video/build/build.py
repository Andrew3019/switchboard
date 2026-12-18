"""Write the video's scenes into compositions/ and copy in the fonts and sounds it needs."""
import shutil
from pathlib import Path

VIDEO = Path(__file__).resolve().parents[1]
REPO = VIDEO.parents[1]
SFX = Path.home() / ".claude/skills/media-use/audio/assets/sfx"
SOUNDS = ["click", "click-soft", "typing", "whoosh", "whoosh-short", "impact-bass-1"]


def assets() -> None:
    (VIDEO / "assets/fonts").mkdir(parents=True, exist_ok=True)
    for font in (REPO / "switchboard/web_dist/fonts").iterdir():
        shutil.copy(font, VIDEO / "assets/fonts" / font.name)
    (VIDEO / "assets/sfx").mkdir(parents=True, exist_ok=True)
    for name in SOUNDS:
        shutil.copy(SFX / f"{name}.mp3", VIDEO / "assets/sfx" / f"{name}.mp3")


def scenes() -> None:
    look = (VIDEO / "build/look.js").read_text()
    for scene in sorted((VIDEO / "build/scenes").glob("*.html")):
        (VIDEO / "compositions" / scene.name).write_text(scene.read_text().replace("{{LOOK}}", look))


if __name__ == "__main__":
    assets()
    scenes()
