# Mock sb web for the demo video

Serves the real built page (`switchboard/web_dist/`) against made-up tasks: the Files tab task and six others. It touches no store and starts no agents.

    python demo/mock/server.py --port 8765

Open `http://127.0.0.1:8765/demo/<state>`, for example `/demo/v2-agents-3`, or `/demo` for the list.
That page sets a `demo_state` cookie, puts the dark theme with the original colours in localStorage, and opens the state's view.
The API then answers as the task stood at that state's moment. `--state` picks the answer for a browser with no cookie.

Captures: `PUPPETEER=<path to puppeteer> node demo/mock/capture.cjs [base url] [state ...]` makes the clicks a state needs, then writes
`demo/captures/<state>.png` (1920x1080 at device scale 2), `<state>.html` (the rendered DOM) and `theme.css` (the `:root` colour variables).

The 01-11 captures in `demo/captures/` came from the earlier dark mode story. Its mock is `demo/mock/server.py` at commit 1859272.
