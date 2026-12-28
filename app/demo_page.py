"""The sales demo: the agency portal's real screens with made-up data, for showing a department in person.

* Online at /demo/ (not linked from the site, and search engines are told to skip it).
* As one file that works with no internet:  python -m app.demo_page dalpr-demo.html

Both are built from portal/index.html as it is now, so the demo changes when the portal does. In place of
the server, demo/demo.js answers every request from data held in the browser tab. The page can't reach the
database or any account: it is served with connect-src 'none'.
"""
from __future__ import annotations

import base64
import re
import sys
from pathlib import Path

_APP = Path(__file__).parent
DEMO_DIR = _APP / "demo"

_BAR = """<div class="demo-bar" role="region" aria-label="Demo controls">
  <p><b>Demo.</b> Made-up plates, places and people. Not connected to live data.</p>
  <button id="demo-read" type="button">Simulate a camera read</button>
  <button id="demo-reset" type="button" class="quiet">Start over</button>
  <p id="demo-say" role="status"></p>
</div>
"""


def _swap(html: str, old: str, new: str) -> str:
    if html.count(old) != 1:
        raise RuntimeError(f"portal/index.html changed: expected {old!r} once; update app/demo_page.py")
    return html.replace(old, new)


def page() -> str:
    html = (_APP / "portal" / "index.html").read_text()
    html = _swap(html, "<title>Agency portal</title>", "<title>Demo · Agency portal</title>")
    html = _swap(html, 'href="portal.css">', 'href="/portal/portal.css">\n<link rel="stylesheet" href="/demo/demo.css">')
    html = _swap(html, '<script src="common.js" defer>',
                 '<script src="/demo/demo.js" defer></script>\n<script src="/portal/common.js" defer>')
    html = _swap(html, 'src="agency.js"', 'src="/portal/agency.js"')
    return _swap(html, "<body>\n", "<body>\n" + _BAR)


def standalone() -> str:
    """The same page with its styles, scripts, font and icon inside it."""
    def data(name: str, kind: str) -> str:
        return f"data:{kind};base64," + base64.b64encode((_APP / "site" / "brand" / name).read_bytes()).decode()

    def source(url: str) -> str:
        folder, name = re.fullmatch(r"/(portal|demo|brand)/([\w.-]+)", url).groups()
        return (_APP / ("site/brand" if folder == "brand" else folder) / name).read_text()

    html = page()
    html = html.replace('href="/brand/favicon.svg"', f'href="{data("favicon.svg", "image/svg+xml")}"')
    html = re.sub(r'<link rel="stylesheet" href="([^"]+)">', lambda m: f"<style>\n{source(m[1])}</style>", html)
    html = html.replace("/brand/hanken-grotesk.woff2", data("hanken-grotesk.woff2", "font/woff2"))
    late = []  # inline scripts can't be deferred, so those that were go at the end of the body

    def script(m):
        tag = "<script>\n" + source(m[1]).replace("</script", "<\\/script") + "</script>"
        if m[2]:
            late.append(tag)
            return ""
        return tag
    html = re.sub(r'<script src="([^"]+)"( defer)?></script>', script, html)
    return _swap(html, "</body>", "\n".join(late) + "\n</body>")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python -m app.demo_page OUTPUT.html")
    Path(sys.argv[1]).write_text(standalone())
    print(f"Wrote {sys.argv[1]}. Open it in any browser; it needs no internet.")
