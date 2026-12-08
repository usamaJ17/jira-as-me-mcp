"""One-time local web page for entering Jira credentials.

How it stays safe:
- It listens on 127.0.0.1 only, on a random port, so nothing else on the network can reach it.
- Every request must carry a random one-time key that exists only in the URL we open.
- It checks the Host and Origin headers, which blocks DNS-rebinding and cross-site form posts.
- A strict Content-Security-Policy allows no scripts at all.
- The token is never echoed back into the page, written to a log, or put in a URL.
- The page stops after a successful save, or after 15 minutes.
"""

from __future__ import annotations

import hmac
import html
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from string import Template
from urllib.parse import parse_qs, urlsplit

from . import config
from .jira import JiraError, verify

TTL_SECONDS = 15 * 60
MAX_BODY = 16 * 1024
TOKEN_PAGE = "https://id.atlassian.com/manage-profile/security/api-tokens"
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def open_browser(url: str) -> bool:
    """Open a URL without letting the child process write to our stdout (that's the MCP channel)."""
    try:
        if sys.platform == "darwin":
            cmd = ["open", url]
        elif os.name == "nt":
            os.startfile(url)  # type: ignore[attr-defined]
            return True
        else:
            cmd = ["xdg-open", url]
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except OSError:
        return False


class SetupServer:
    def __init__(self, ttl: float = TTL_SECONDS):
        self.key = secrets.token_urlsafe(32)
        self.style_nonce = secrets.token_urlsafe(16)
        self.saved = threading.Event()
        self.result: dict[str, str] = {}
        self._submit_lock = threading.Lock()
        self._stopped = threading.Event()
        self._deadline = time.monotonic() + ttl
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self))
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.url = f"{self.origin}/?k={self.key}"

    @property
    def alive(self) -> bool:
        return not self._stopped.is_set() and time.monotonic() < self._deadline

    def start(self) -> SetupServer:
        threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.5}, daemon=True).start()
        threading.Thread(target=self._expire, daemon=True).start()
        return self

    def wait(self) -> bool:
        """Block until credentials are saved (True) or the page expires (False)."""
        while self.alive:
            if self.saved.wait(timeout=0.5):
                return True
        return self.saved.is_set()

    def stop(self) -> None:
        if not self._stopped.is_set():
            self._stopped.set()
            # shutdown() waits for serve_forever to return, so never call it on a request thread directly.
            threading.Thread(target=self._close, daemon=True).start()

    def _close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def _expire(self) -> None:
        while not self._stopped.wait(timeout=1.0):
            if time.monotonic() >= self._deadline:
                self.stop()


def _make_handler(setup: SetupServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "jira-as-me-mcp-setup"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:
            pass  # stay quiet: stdout may be the MCP channel

        def _send(self, status: int, body: str) -> None:
            data = _page(setup.style_nonce, body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                f"default-src 'none'; style-src 'nonce-{setup.style_nonce}'; form-action 'self'; "
                "frame-ancestors 'none'; base-uri 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "same-origin")  # "no-referrer" makes browsers send Origin: null on POST
            self.send_header("Cross-Origin-Opener-Policy", "same-origin")
            self.end_headers()
            self.wfile.write(data)

        def _host_ok(self) -> bool:
            return self.headers.get("Host") == f"127.0.0.1:{setup.port}"

        def _key_ok(self, given: str) -> bool:
            return bool(given) and hmac.compare_digest(given.encode(), setup.key.encode())

        def do_GET(self) -> None:
            if not self._host_ok():
                return self._send(403, _message("Blocked", "This page only opens from this computer."))
            url = urlsplit(self.path)
            if url.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if url.path != "/" or not self._key_ok(parse_qs(url.query).get("k", [""])[0]):
                return self._send(403, _message("Link not valid", _REOPEN))
            if setup.saved.is_set():
                return self._send(200, _success(setup.result))
            if not setup.alive:
                return self._send(410, _message("This setup page has expired", _REOPEN))
            self._send(200, _form(setup.key, *_prefill()))

        def do_POST(self) -> None:
            origin = self.headers.get("Origin")
            if not self._host_ok() or (origin is not None and origin != setup.origin):
                return self._send(403, _message("Blocked", "This form only accepts submissions from its own page."))
            if urlsplit(self.path).path != "/save":
                return self._send(404, _message("Not found", _REOPEN))
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if content_type != "application/x-www-form-urlencoded":
                return self._send(415, _message("Unsupported request", _REOPEN))
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_BODY:
                return self._send(413, _message("Request too large", _REOPEN))
            fields = parse_qs(self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True)

            def field(name: str) -> str:
                return fields.get(name, [""])[0]

            if not self._key_ok(field("k")):
                return self._send(403, _message("Link not valid", _REOPEN))
            if setup.saved.is_set():
                return self._send(200, _success(setup.result))
            if not setup.alive:
                return self._send(410, _message("This setup page has expired", _REOPEN))
            if not setup._submit_lock.acquire(blocking=False):
                return self._send(409, _message("Already checking", "Wait a moment, then reload this page."))
            try:
                self._save(field("site"), field("email").strip(), field("token").strip())
            finally:
                setup._submit_lock.release()
            if setup.saved.is_set():
                setup.stop()

        def _save(self, site_raw: str, email: str, token: str) -> None:
            def fail(message: str) -> None:
                self._send(400, _form(setup.key, site_raw, email, message))

            try:
                site = config.normalize_site(site_raw)
            except ValueError as e:
                return fail(str(e))
            if not EMAIL_RE.match(email):
                return fail("Enter the email address you log in to Jira with.")
            if not token:
                return fail("Paste your API token.")
            if len(token) > 2048 or any(c.isspace() for c in token):
                return fail("That doesn't look like an API token. Copy it again from Atlassian.")
            try:
                api_base, profile = verify(site, email, token)
            except JiraError as e:
                return fail(str(e))
            try:
                where = config.save(site, email, token, api_base)
            except OSError as e:
                return fail(f"Jira accepted the token, but saving it failed: {e}")
            setup.result = {
                "name": str(profile.get("displayName") or email),
                "email": email,
                "site": site,
                "where": where,
            }
            # Answer the browser before signalling, so `jira-as-me-mcp setup` can't exit mid-response.
            self._send(200, _success(setup.result))
            setup.saved.set()

    return Handler


def _prefill() -> tuple[str, str]:
    try:
        cfg = config.read_config()
    except config.ConfigError:
        cfg = {}
    site = cfg.get("site") or os.environ.get("JIRA_BASE_URL", "")
    email = cfg.get("email") or os.environ.get("JIRA_EMAIL", "")
    return site, email


_REOPEN = (
    "Ask Claude to <strong>open the Jira setup page</strong>, or run <code>jira-as-me-mcp setup</code> "
    "in a terminal, to get a fresh link."
)

_PAGE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="same-origin">
<title>Connect Jira</title>
<style nonce="$nonce">
:root{--bg:#f4f5f7;--card:#fff;--text:#172b4d;--muted:#5e6c84;--line:#dfe1e6;--field:#fafbfc;--accent:#0c66e4;--on-accent:#fff;--ok-bg:#e3fcef;--ok:#006644;--err-bg:#ffebe6;--err:#ae2a19;--code:#ebecf0}
@media (prefers-color-scheme:dark){:root{--bg:#161a1d;--card:#22272b;--text:#dee4ea;--muted:#9fadbc;--line:#38414a;--field:#1d2125;--accent:#579dff;--on-accent:#161a1d;--ok-bg:#1c3329;--ok:#7ee2b8;--err-bg:#42221f;--err:#fd9891;--code:#2c333a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
main{max-width:980px;margin:0 auto;padding:40px 16px 56px;display:grid;gap:20px;grid-template-columns:minmax(0,1fr) minmax(0,1fr);align-items:start}
@media (max-width:760px){main{grid-template-columns:minmax(0,1fr);padding-top:24px}}
header,.wide{grid-column:1/-1}
h1{font-size:26px;line-height:1.2;margin:0 0 6px}
.lead{color:var(--muted);margin:0;max-width:62ch}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:24px}
h2{font-size:17px;margin:0 0 16px}
label{display:block;font-weight:600;margin:18px 0 6px}
form label:first-of-type{margin-top:0}
.hint{display:block;font-weight:400;color:var(--muted);font-size:13px}
input{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:8px;background:var(--field);color:var(--text);font:inherit}
input:focus{outline:2px solid var(--accent);outline-offset:1px;border-color:transparent}
button{margin-top:22px;width:100%;padding:11px 16px;border:0;border-radius:8px;background:var(--accent);color:var(--on-accent);font:inherit;font-weight:600;cursor:pointer}
button:hover{filter:brightness(1.07)}
.alert{padding:12px 14px;border-radius:8px;margin:0 0 18px}
.err{background:var(--err-bg);color:var(--err)}
.ok{background:var(--ok-bg);color:var(--ok)}
ol{padding-left:22px;margin:0}
li{margin:0 0 12px}
li:last-child{margin-bottom:0}
a{color:var(--accent)}
code{background:var(--code);padding:1px 6px;border-radius:4px;font-size:13px}
.note{margin:20px 0 0;padding-top:16px;border-top:1px solid var(--line);color:var(--muted);font-size:13px}
.note ul{margin:6px 0 0;padding-left:18px}
.note li{margin:0 0 4px}
</style>
</head>
<body>
<main>
<header>
<h1>Connect Jira</h1>
<p class="lead">This lets Claude work in Jira as you, with your own API token. Every change it makes shows in Jira as made by you.</p>
</header>
$body
</main>
</body>
</html>
""")

_FORM = Template("""<section>
<h2>Your Jira details</h2>
$alert<form method="post" action="/save" autocomplete="off">
<input type="hidden" name="k" value="$key">
<label for="site">Jira site <span class="hint">The address you open Jira at, for example your-company.atlassian.net</span></label>
<input id="site" name="site" type="text" inputmode="url" value="$site" placeholder="your-company.atlassian.net" required spellcheck="false" autocapitalize="off" autocorrect="off">
<label for="email">Atlassian email <span class="hint">The email you log in to Jira with</span></label>
<input id="email" name="email" type="email" value="$email" placeholder="you@company.com" required spellcheck="false" autocapitalize="off">
<label for="token">API token <span class="hint">See the steps on the right to create one</span></label>
<input id="token" name="token" type="password" required autocomplete="off" spellcheck="false" autocapitalize="off" autocorrect="off">
<button type="submit">Test and save</button>
</form>
<div class="note"><strong>How your token is kept safe</strong>
<ul>
<li>It's saved in $store, not in your project or in Claude's settings.</li>
<li>It's only ever sent to your Jira site, over HTTPS.</li>
<li>This page runs only on this computer and closes after setup or 15 minutes.</li>
</ul></div>
</section>
<section>
<h2>How to get an API token</h2>
<ol>
<li>Open <a href="$token_page" target="_blank" rel="noopener noreferrer">Atlassian API tokens</a> and log in with your work account.</li>
<li>Click <strong>Create API token</strong>. Use the plain one, not <strong>Create API token with scopes</strong>.</li>
<li>Name it something you'll recognise, such as <code>jira-as-me-mcp</code>, and pick an expiry date. Atlassian allows up to one year.</li>
<li>Click <strong>Create</strong>, then <strong>Copy</strong>. Atlassian shows the token only once.</li>
<li>Paste it into <strong>API token</strong> here and click <strong>Test and save</strong>.</li>
</ol>
<p class="note">When the token expires or you revoke it, open this page again: ask Claude to open the Jira setup page, or run <code>jira-as-me-mcp setup</code>. To stop using it, revoke it on the same Atlassian page.</p>
</section>
""")


def _page(nonce: str, body: str) -> str:
    return _PAGE.substitute(nonce=nonce, body=body)


def _form(key: str, site: str, email: str, error: str = "") -> str:
    alert = f'<p class="alert err" role="alert">{html.escape(error)}</p>\n' if error else ""
    store = config.keychain_name() or "a private file that only your user account can read"
    return _FORM.substitute(
        alert=alert,
        key=html.escape(key),
        site=html.escape(site),
        email=html.escape(email),
        store=html.escape(store),
        token_page=TOKEN_PAGE,
    )


def _success(result: dict[str, str]) -> str:
    e = {k: html.escape(v) for k, v in result.items()}
    return (
        '<section class="wide">'
        f'<p class="alert ok" role="status">Connected as <strong>{e["name"]}</strong> ({e["email"]}) on {e["site"]}.</p>'
        f"<p>Your token is saved in {e['where']}. You can close this tab and go back to Claude.</p>"
        "</section>"
    )


def _message(title: str, text_html: str) -> str:
    return f'<section class="wide"><h2>{html.escape(title)}</h2><p>{text_html}</p></section>'
