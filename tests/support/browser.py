"""One headless Chrome run that lays a page out at given widths and returns what a probe script measured."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

BROWSERS = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
MAC_CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

#: Taller than any measured page, so every control is inside the viewport and can be hit.
FRAME_HEIGHT = 8000

_TIMEOUT_SECONDS = 90

#: A headless window has a minimum width above a phone's, so each width is a frame of its own.
_HOST = """<!doctype html><meta charset="utf-8"><body><script>
const answers = {};
addEventListener('message', (event) => {
  answers[event.data.width] = event.data;
  document.getElementById('answers').textContent = JSON.stringify(answers);
});
</script><pre id="answers"></pre>FRAMES</body>"""

_PROBE = """<script>addEventListener('load', async () => {
  const answer = {width: WIDTH};
  try { answer.value = await (async () => {PROBE})(); } catch (error) { answer.error = String(error.stack || error); }
  parent.postMessage(answer, '*');
});</script></body>"""


def require_browser() -> str:
    """The Chrome or Chromium of this host. Without one a local run skips and GitHub CI fails."""
    for name in BROWSERS:
        if found := shutil.which(name):
            return found
    if Path(MAC_CHROME).is_file():
        return MAC_CHROME
    missing = f"no browser for the layout tests: none of {', '.join(BROWSERS)} is on PATH"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise RuntimeError(missing)
    raise unittest.SkipTest(missing)


def measure(browser: str, page: str, probe: str, widths: tuple[int, ...]) -> dict[int, Any]:
    """What `probe`, a JavaScript async function body, returns on `page` once loaded at each width."""
    with tempfile.TemporaryDirectory(prefix="browser-layout-", ignore_cleanup_errors=True) as temporary:
        root = Path(temporary)
        frames = []
        for width in widths:
            script = _PROBE.replace("WIDTH", str(width)).replace("PROBE", probe)
            before, _, after = page.rpartition("</body>")
            (root / f"{width}.html").write_text(before + script + after, encoding="utf-8")
            frames.append(
                f'<iframe src="{width}.html" style="border:0;width:{width}px;height:{FRAME_HEIGHT}px"></iframe>'
            )
        host = root / "host.html"
        host.write_text(_HOST.replace("FRAMES", "".join(frames)), encoding="utf-8")
        ran = subprocess.run(
            [
                browser,
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--disable-background-networking",
                f"--user-data-dir={root / 'profile'}",
                "--window-size=1600,1000",
                "--virtual-time-budget=5000",
                "--dump-dom",
                host.as_uri(),
            ],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    found = re.search(r'<pre id="answers">(.*?)</pre>', ran.stdout, re.DOTALL)
    answers = json.loads(html.unescape(found.group(1)) or "{}") if found else {}
    if set(answers) != {str(width) for width in widths}:
        raise RuntimeError(
            f"{browser} exited {ran.returncode} and measured {sorted(answers)}: {ran.stderr[-2000:]}"
        )
    for width, answer in answers.items():
        if "error" in answer:
            raise RuntimeError(f"the probe failed at {width} px: {answer['error']}")
    return {int(width): answer["value"] for width, answer in answers.items()}
