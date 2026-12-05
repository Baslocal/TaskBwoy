"""Deterministic local fixture site for M4 browser-action tests (tests/ only).

A tiny stdlib HTTP server covering the cases the action suite needs: links,
buttons, a form (text + password + select), a scrollable region, extractable
content, a downloadable file, and a redirect. Served on 127.0.0.1 (loopback);
the browser reaches it over the test process's own loopback — network isolation
is NOT under test here (that is a separate real-host test, docs/03 § 23).
"""

from __future__ import annotations

import http.server
import socketserver
import threading
from collections.abc import Iterator
from contextlib import contextmanager

SENTINEL_PASSWORD = "P@ss-SENTINEL-9f3k"

_INDEX = """<!doctype html><html><head><title>Fixture Index</title></head><body>
<h1 id=hdr>Fixture Home</h1>
<a id=lnk href="/next">Go Next</a>
<button id=btn role=button>Press Me</button>
<form id=f action="/next">
  <input type=text name=q placeholder="search">
  <input type=password name=pw>
  <select name=sel><option value=a>A</option><option value=b>B</option></select>
</form>
<a id=content role=link href="#">EXTRACT_ME_TEXT</a>
<a id=dl href="/file.txt" download="report.txt">Download</a>
<div style="height:3000px">tall region</div>
</body></html>"""
_NEXT = ("<!doctype html><html><head><title>Next Page</title></head>"
         "<body><h1>Next</h1></body></html>")
_FILE = b"DOWNLOAD_CONTENT_123"

# M8 login fixture: a username+password form that NEVER displays the credential
# values (so any occurrence of a filled value in an observation/payload/log is an
# unambiguous leak, not a page echo) and a distinct success page reached by submit.
_LOGIN = """<!doctype html><html><head><title>Sign In</title></head><body>
<h1 id=hdr>Sign In</h1>
<form id=loginform action="/logged-in" method="post">
  <input type=text name=username id=username autocomplete=username>
  <input type=password name=password id=password autocomplete=current-password>
  <button type=submit id=submitbtn>Sign In</button>
</form>
</body></html>"""
_SUCCESS = ("<!doctype html><html><head><title>Logged In</title></head>"
            "<body><h1 id=ok>LOGIN_OK</h1><p>You are signed in.</p></body></html>")
_FAIL = ("<!doctype html><html><head><title>Login Failed</title></head>"
         "<body><h1 id=bad>LOGIN_FAILED</h1></body></html>")


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a: object) -> None:  # silence
        pass

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/next")
            self.end_headers()
            return
        if self.path == "/file.txt":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Disposition", 'attachment; filename="report.txt"')
            self.send_header("Content-Length", str(len(_FILE)))
            self.end_headers()
            self.wfile.write(_FILE)
            return
        if self.path.startswith("/login"):
            body = _LOGIN.encode()
        elif self.path.startswith("/logged-in"):
            body = _SUCCESS.encode()
        elif self.path.startswith("/next"):
            body = _NEXT.encode()
        else:
            body = _INDEX.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        # Login submit target. Parse the posted form, VALIDATE against the server's
        # expected credentials (so success proves the correct values were filled),
        # and respond with success/fail — WITHOUT ever echoing the posted values.
        import urllib.parse
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        form = urllib.parse.parse_qs(raw)
        got_u = (form.get("username") or [""])[0]
        got_p = (form.get("password") or [""])[0]
        exp_u = getattr(self.server, "expected_user", None)
        exp_p = getattr(self.server, "expected_pw", None)
        # no expected creds configured -> accept any non-empty; else exact match
        ok = (bool(got_u) and bool(got_p)) if exp_u is None else (
            got_u == exp_u and got_p == exp_p)
        body = (_SUCCESS if ok else _FAIL).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def fixture_server(login_user: str | None = None,
                   login_pw: str | None = None) -> Iterator[str]:
    """Run the fixture on an ephemeral loopback port; yields its base URL. When
    ``login_user``/``login_pw`` are given, the ``/login`` form submit validates the
    posted credentials against them (success only on an exact match) — used by the
    M8 login E2E to prove the correct stored values were filled. The values are
    never rendered into any page."""
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    httpd.expected_user = login_user  # type: ignore[attr-defined]
    httpd.expected_pw = login_pw  # type: ignore[attr-defined]
    httpd.allow_reuse_address = True
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
