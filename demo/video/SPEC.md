# Switchboard in one minute

GOAL:    a developer who runs AI agents sees one page run a whole team of Claude and Codex agents, and wants it.
OUTPUT:  HyperFrames, 1920 x 1080, 30 fps.
TIME:    60 s x 30 = 1800 frames. No music source yet: cut to an implied 120 BPM grid, 15 frames a beat, layout changes every 4 beats (2 s).

LOOK:
- Medium: the real sb web page, dark theme, rebuilt from its own built CSS and captured DOM (demo/captures). Act 1 is plain terminals using sb web's own terminal colours.
- Ground: sb web dark bg #1d1f23 behind the window; outside the window a flat #121316, no gradient, no texture.
- Ink #dfe2e6, dim #989da7. Accent: sb web "you" blue #6a98ff, only on the thing being clicked or arriving.
- Stage colours are the product's own: clarifying #9ba1af, investigating #b18cf5, building #eda23a, in review #3fc3d3, merge ready #5cc98a, merging #d6c84a, done #d4d8e2. Problem red #ff8d80 (the product's bad).
- Display face Geist 700, 96 px (8.9% of height), tracking -3%. Captions Geist 600, 44 px, -1%. UI in Geist and Geist Mono at its real size x 1.6 to 2 when punched in; never under 26 px on screen after the push.
- Window: sb web at 1600 x 900 inside the frame, 14 px radius, shadow 0 40px 80px rgba(0,0,0,0.55). No tilt.

OBJECTS:
- The sb web window: header (logo, Workbench / Track / Stats / Terminals, Find box), left side (Needs you, Tasks, New task), Workbench with task header, stage bar and tabs.
- The agent tree: indented rows with status glyphs, agent names in Geist Mono.
- A terminal pane: #0b0c0e, Geist Mono 24 px, green prompt #74cf9a.
- The cursor: macOS arrow, 64 px tall (6% of frame), enters from off-frame, click scales 0.9 for 3 frames.

MOTION:
- Arrivals expo.out 0.5 s; camera moves power2.inOut 0.5 s with 8 px blur peak; zoom-throughs power3.in 0.35 s.
- Exits 40% shorter than entrances. List stagger 60 ms. Title words: blur 6px to 0 in 0.13 s, 0.067 s apart.
- Counters tick linearly. Nothing loops, breathes or floats.

SHOTS (s):
- 0.0-4.0   01 one agent: terminal fills the frame, "Investigating..." with a context meter 12% to 91% and tokens 18k to 182k, red at the end. Caption "One agent runs out of room."
- 4.0-10.0  02 split: left you copy-pasting between three chat panes (paste counter 1 to 14), right subagents re-reading the same files and handing back one line (parent context 61% to 88%). Same clock top centre. Both end red. Caption "Two bad ways to scale."
- 10.0-13.0 03 title: both halves collapse to a line, the switchboard logo lands, wordmark wipes in, then the window builds around it (logo becomes the header logo).
- 13.0-17.0 04 new task: punch into the New task box, text types "Add dark mode to settings", cursor clicks Start, the task row drops into Tasks with stage Clarifying.
- 17.0-42.0 05 the tree (main shot): Agent tab; researcher appears (17-22), Needs you 1 and the plan question answered in the Decision tab (22-26), two workers and two reviewers grow (26-42). Inserts over it:
  - 27-33 06 messages: worker-settings-ui's conversation, the reviewer's note lands, the reply, the pass.
  - 33-37 07 question: worker-persist-pref's question in Needs you, answered with one click.
  - 37-42 08 Claude and Codex: Stats tab agent table, Claude / Codex column highlighted.
- 42.0-49.0 09 two pull requests: Pull requests tab, both Merge ready; Merge tab, Approve merge, stage to Merging to Done.
- 49.0-53.0 10 zoom out 1: the Timeline tab, branch boxes scroll past.
- 53.0-57.0 11 zoom out 2: the Track page, chips step to Done.
- 57.0-60.0 12 end card: logo and "Many agents. One page." held 2 s.

BANNED: the default list in the skill's spec.md, plus: any UI element the real sb web does not have; command-line text after shot 03; glow on the window; every scene entering the same way; captions that move after landing.

QA: frames 2, 8, 12, 15, 20, 24, 30, 35, 40, 45, 51, 55, 59 s. Each must show the beat's one hero element, readable at phone width, with real sb web labels only.
