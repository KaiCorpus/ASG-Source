"""Reconnect the channel via a laptop-to-server SSH loopback port forward."""

import argparse
import base64
import hashlib
from html import escape
import json
import os
import re
import secrets
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen

from server_publish import CHANNEL_ID, TOKEN_ENDPOINT, PublishIssue, atomic_json, require_youtube_enabled


ATTEMPT_TTL = 1800
COOKIE = "asg_oauth"
COOKIE_FLAGS = "; Path=/callback; HttpOnly; SameSite=Lax"
NOTICE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Connect ASG to YouTube</title>
<style>
body{font:1.05rem/1.55 system-ui,sans-serif;color:#f5f4f7;background:#09090d;margin:0}
main{max-width:40rem;margin:8vh auto;padding:1.5rem} h1{line-height:1.15}
a{color:#c6abf2} label{display:block;margin:1.5rem 0} button{font:inherit;padding:.65rem 1.15rem;
background:#c6abf2;color:#121016;border:0;border-radius:.35rem;cursor:pointer}
</style></head><body><main>
<h1>Connect ASG to YouTube</h1>
<p>This ASG installation uses Google authorization to upload news videos, publish them, and update playlists.
Choose the configured channel on Google. The local deployment stores the ongoing authorization
after verifying that channel.</p>
<p>Review the <a href="{PRIVACY_POLICY_URL}" target="_blank" rel="noreferrer noopener">Privacy Policy</a>
and <a href="{TERMS_URL}" target="_blank" rel="noreferrer noopener">Terms of Service</a>.</p>
<p>Continuing sets a temporary cookie named <code>asg_oauth</code> on the local address <code>127.0.0.1</code>.
It holds a random value that matches Google's return to this browser. The browser sends it only to the local
<code>/callback</code> path. It expires after 30 minutes and is cleared when a matching callback is handled.</p>
<form method="post" action="/connect">
<label><input type="checkbox" name="agree" value="yes" required>
I have reviewed the Privacy Policy and agree to the Terms of Service.</label>
<button type="submit">Continue to Google</button></form></main></body></html>"""


def reviewed_policy_url(value, kind):
    # Syntax-only validation; deployment owners must review the actual public page.
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        labels = host.split(".")
        if (value and all(33 <= ord(c) <= 126 and c not in '"<>\\' for c in value)
                and parts.scheme == "https" and parts.username is None and parts.password is None
                and parts.netloc.lower() in (host, host + ":443")
                and "{" not in value and "}" not in value
                and parts.port in (None, 443) and not parts.fragment
                and len(labels) >= 2 and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", part) for part in labels)
                and re.fullmatch(r"[a-z]{2,63}", labels[-1])
                and labels[-1] not in {"localhost", "local", "invalid", "test", "example"}
                and not any(host == domain or host.endswith("." + domain) for domain in
                            ("example.com", "example.net", "example.org"))):
            return value
    except ValueError:
        pass
    raise ValueError("Configure a reviewed HTTPS " + kind + " URL before authorization.")


def policy_notice():
    privacy = reviewed_policy_url(os.environ.get("ATH_PRIVACY_POLICY_URL", ""), "privacy policy")
    terms = reviewed_policy_url(os.environ.get("ATH_TERMS_URL", ""), "terms")
    return NOTICE.replace("{PRIVACY_POLICY_URL}", escape(privacy, quote=True)).replace("{TERMS_URL}", escape(terms, quote=True))


def authorize(port):
    notice = policy_notice()  # Fail before reading credentials or opening any listener.
    require_youtube_enabled()
    config = Path.home() / ".config" / "asg"
    client = json.loads((config / "client.json").read_text())["installed"]
    origin = f"http://127.0.0.1:{port}"
    scope = "https://www.googleapis.com/auth/youtube"
    attempts = {}
    finished = False

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass  # A callback URL contains a one-time code.

        def message(self, status, text, *, content_type="text/plain", clear_cookie=False):
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            # Preserve Origin on the same-origin consent POST. External links and the Google redirect omit referrers.
            self.send_header("Referrer-Policy", "same-origin" if content_type == "text/html" else "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'self' https://accounts.google.com")
            if clear_cookie:
                self.send_header("Set-Cookie", COOKIE + "=; Max-Age=0" + COOKIE_FLAGS)
            self.end_headers()
            self.wfile.write(text.encode())

        def do_POST(self):
            if self.headers.get("Host") != f"127.0.0.1:{port}" or self.headers.get("Origin") != origin:
                return self.message(403, "Open the local /connect page to continue.")
            if self.path != "/connect":
                return self.message(404, "Open /connect to authorize ASG.")
            size = self.headers.get("Content-Length", "")
            if (self.headers.get("Content-Type", "").split(";")[0] != "application/x-www-form-urlencoded"
                    or not size.isdecimal() or len(size) > 3 or int(size) > 128):
                return self.message(400, "Use the consent form on /connect.")
            fields = parse_qs(self.rfile.read(int(size)).decode("ascii", errors="replace"))
            if fields != {"agree": ["yes"]}:
                return self.message(400, "Review the policy and terms on /connect before continuing.")
            now = time.monotonic()
            for prior, (_, started) in list(attempts.items()):
                if now - started > ATTEMPT_TTL:
                    del attempts[prior]
            state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
            attempts[state] = (verifier, now)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
            query = urlencode(dict(client_id=client["client_id"], redirect_uri=origin + "/callback",
                                   scope=scope, response_type="code", access_type="offline",
                                   prompt="select_account consent", state=state,
                                   code_challenge=challenge.decode(), code_challenge_method="S256"))
            self.send_response(303)
            self.send_header("Location", "https://accounts.google.com/o/oauth2/v2/auth?" + query)
            self.send_header("Set-Cookie", f"{COOKIE}={state}; Max-Age={ATTEMPT_TTL}" + COOKIE_FLAGS)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

        def do_GET(self):
            nonlocal finished
            if self.headers.get("Host") != f"127.0.0.1:{port}":
                return self.message(400, "Use the loopback link from Codex.")
            path = urlsplit(self.path)
            if path.path == "/ready":
                return self.message(200, "ASG is ready for authorization.")
            if path.path == "/connect":
                return self.message(200, notice, content_type="text/html")
            if path.path != "/callback":
                return self.message(404, "Open /connect to authorize ASG.")
            params = parse_qs(path.query)
            state = params.get("state", [""])[0]
            cookies = [item.strip() for item in self.headers.get("Cookie", "").split(";")]
            if state not in attempts or COOKIE + "=" + state not in cookies:
                return self.message(400, "Session mismatch. Open /connect again.")
            verifier, started = attempts.pop(state)
            if time.monotonic() - started > ATTEMPT_TTL or not params.get("code"):
                return self.message(400, "Consent was cancelled or expired. Open /connect to retry.", clear_cookie=True)
            try:
                data = urlencode(dict(client_id=client["client_id"], client_secret=client["client_secret"],
                                      grant_type="authorization_code", code=params["code"][0],
                                      code_verifier=verifier, redirect_uri=origin + "/callback")).encode()
                with urlopen(Request(TOKEN_ENDPOINT, data=data), timeout=30) as response:
                    token = json.load(response)
                req = Request("https://www.googleapis.com/youtube/v3/channels?part=id&mine=true",
                              headers={"Authorization": "Bearer " + token["access_token"]})
                with urlopen(req, timeout=30) as response:
                    ids = [row["id"] for row in json.load(response).get("items", [])]
                if ids != [CHANNEL_ID]:
                    return self.message(400, "Another channel was selected. Open /connect again and choose the configured channel.", clear_cookie=True)
                if not token.get("refresh_token") or scope not in token.get("scope", "").split():
                    return self.message(400, "Google did not grant the required offline YouTube access. Open /connect to retry.", clear_cookie=True)
                stored = {key: client[key] for key in ("client_id", "client_secret")}
                stored["refresh_token"] = token["refresh_token"]
                if token.get("refresh_token_expires_in"):
                    stored["refresh_expires_at"] = int(time.time()) + int(token["refresh_token_expires_in"])
                atomic_json(config / "youtube.json", stored)
                finished = True
                print("Verified the configured channel. Server authorization saved.", flush=True)
                self.message(200, "The configured channel is connected to the local deployment. You can close this page.", clear_cookie=True)
            except Exception as exc:
                print("Google authorization failed:", type(exc).__name__, getattr(exc, "code", ""), flush=True)
                self.message(502, "Google could not complete verification. Open /connect to retry.", clear_cookie=True)

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        server.timeout = 1
        deadline = time.monotonic() + 7200
        print("Ready for owner consent.", flush=True)
        while not finished and time.monotonic() < deadline:
            server.handle_request()
    return 0 if finished else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", required=True, type=int)
    os.umask(0o077)
    try:
        raise SystemExit(authorize(parser.parse_args().port))
    except PublishIssue as issue:
        print(issue.reason, flush=True)
        raise SystemExit(1)
