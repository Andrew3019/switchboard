# Cut 6 review notes

What it is: a 53-second, silent-voice demo of switchboard for the GitHub repo page, rendered with HyperFrames from `index.html`.

How shots are made:
- s01 and s03 are hand-built: the lone agent running out of context, then "Give every job a team."
- s04 to s10 are lookalikes of sb web, not captures. They use sb web's colours, fonts and stage names, with text about twice the real size. `build/scenes/*.html` are the sources and `build/build.py` writes `compositions/`. Shared CSS is `assets/look.css`, shared motion is `build/look.js`.
- Each shot keeps one centered panel and animates inside it: the new task drops into the list, the builders and reviewers grow in one at a time, chips slide across Track.
- Merges happen on each pull request's own page, one card at a time, as in sb web.
- Sound: one whoosh per shot change, clicks only on the human's actions (Start, the option, Send answer, three Approves).

Creative calls a reviewer should know:
- Agents' lines name Claude or Codex. The real page names the vendor only in conversations; the label makes "review each other" readable.
- The Track shot shows chip labels shortened to fit, not real PR titles.

Checks run: `hf check` with no errors; snapshots across every shot; render 53.0 s, 1080p30; loudness -12.7 LUFS, peak -1.3 dBFS; ffmpeg freezedetect finds one still stretch, the last 1.2 s of the end card. Nobody has listened to the sound.
