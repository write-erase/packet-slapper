"""Hardening: no pings from post text, no Markdown from outside text, no secrets passed on by redirects."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from conftest import FAKE_RESULT

EVIL = "Evil [click me](https://phish.example) @everyone *bold* _x_ `code` # head\nsecond line"


# --- 2: nothing in a post can ping anyone ---

@pytest.mark.parametrize("payload", ["plain @everyone", {"embeds": [{"title": "x"}]}])
def test_every_post_blocks_mentions(env, payload):
    e = env()
    assert e.ps._dress_for_discord(payload)["allowed_mentions"] == {"parse": []}


def test_allowed_mentions_reach_discord(env, monkeypatch):
    e = env()
    sent = []

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def geturl(self):
            return "https://discord.example/hook"

    def urlopen(req, timeout=None):
        sent.append(json.loads(req.data))
        return Resp()
    monkeypatch.setattr(e.ps.urllib.request, "urlopen", urlopen)
    assert e.ps._post_to_discord("https://discord.example/hook", "hi @here", e.logger) is True
    assert sent[0]["allowed_mentions"] == {"parse": []}


# --- 3: outside text can't add links or formatting ---

def test_md_escapes_markdown_and_line_breaks(env):
    e = env()
    out = e.ps._md(EVIL)
    assert "\\[click me\\](https://phish.example)" in out
    assert "\\*bold\\*" in out and "\\_x\\_" in out and "\\`code\\`" in out and "\\# head" in out
    assert "\n" not in out
    assert e.ps._unmd(out) == EVIL.replace("\n", " ")


def evil_result():
    r = json.loads(json.dumps(FAKE_RESULT))
    r["server"]["name"] = EVIL
    r["isp"] = "ISP [here](https://phish.example)"
    return r


def test_result_post_escapes_outside_text(env):
    e = env()
    s = e.ps._summarize_result(evil_result(), "UTC")
    embed = e.ps._discord_result_payload(s, "embed")["embeds"][0]
    text = json.dumps(dict(embed, footer=None))
    assert "[click me](" not in text and "[here](" not in text
    assert embed["footer"]["text"].startswith("Evil [click me](https://phish.example)")  # footers show text as is
    plain = e.ps._discord_result_payload(s, "plain")
    assert "\\[click me\\]" in plain and "\\[here\\]" in plain
    assert s["server_name"] == EVIL  # the summary itself (log, JSON) is untouched


def test_result_link_only_to_speedtest_net(env):
    e = env()
    for url, ok in (("https://www.speedtest.net/result/c/8f2e1c4a", True),
                    ("https://speedtest.net/result/12345", True),
                    ("https://phish.example/result", False),
                    ("https://www.speedtest.net/result/c/x)[y](https://phish.example", False),
                    ("http://www.speedtest.net/result/c/8f2e1c4a", False)):
        r = json.loads(json.dumps(FAKE_RESULT))
        r["result"]["url"] = url
        assert (e.ps._summarize_result(r, "UTC")["result_url"] == url) is ok, url


def test_error_post_escapes(env):
    e = env()
    assert "\\[click me\\]" in e.ps._discord_error_payload(EVIL, "plain")
    assert "\\[click me\\]" in e.ps._discord_error_payload(EVIL, "embed")["embeds"][0]["description"]


def test_server_list_escapes(env):
    e = env()
    servers = [{"id": 1, "name": EVIL, "location": "A"}, {"id": 2, "name": "Fine", "location": "B"}]
    text = json.dumps(e.ps._discord_servers_payload(servers, None, "embed"))
    assert "[click me](" not in text


def test_buffering_alert_escapes_for_discord_only(env, monkeypatch):
    e = env()
    posts, js = [], []
    monkeypatch.setattr(e.ps, "_post_to_discord", lambda url, payload, logger, silent=False: posts.append(payload) or True)
    monkeypatch.setattr(e.ps, "_post_json", lambda url, body, logger, secret="": js.append(body) or True)
    monkeypatch.setattr(e.ps, "_recent_buffering", lambda logger: (3, [("[Free TV](https://phish.example)", 3)]))
    e.settings.update(discord_webhook_url="https://discord.example/hook", json_webhook_url="http://x.example/h",
                      alert_buffering_per_hour=2)
    assert e.ps._check_buffering_alert(e.settings, e.logger, e.redis) is True
    assert "\\[Free TV\\]" in posts[0]["embeds"][0]["description"]
    assert js[0]["data"]["channels"][0]["name"] == "[Free TV](https://phish.example)"


def test_held_alerts_are_escaped_when_posted(env):
    e = env()
    line = e.ps._held_line({"at": 0, "kind": "event", "text": "Buffering in Dispatcharr: [x](https://phish.example)"},
                           {"display_timezone": "UTC"}, set())
    assert "\\[x\\](https://phish.example)" in line


# --- 1: a redirect never gets the secret, and counts as a failed post ---

def serve(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.parametrize("code", [301, 302, 303, 307, 308])
def test_redirect_does_not_pass_on_the_secret(env, code):
    e = env()
    seen = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
        do_POST = do_GET

        def log_message(self, *a):
            pass

    target = serve(Target)

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(code)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

        def log_message(self, *a):
            pass

    start = serve(Redirect)
    try:
        url = f"http://127.0.0.1:{start.server_port}/hook"
        assert e.ps._post_json(url, {"event": "x"}, e.logger, "s3cret") is False
    finally:
        start.shutdown()
        target.shutdown()
    assert all("Authorization" not in h for h in seen)


def test_no_redirect_still_sends_the_secret(env):
    e = env()
    seen = []

    class Hook(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.headers.get("Authorization"))
            self.send_response(204)
            self.end_headers()

        def log_message(self, *a):
            pass

    server = serve(Hook)
    try:
        assert e.ps._post_json(f"http://127.0.0.1:{server.server_port}/h", {}, e.logger, "s3cret") is True
    finally:
        server.shutdown()
    assert seen == ["Bearer s3cret"]


def test_redirect_check(env):
    e = env()

    class R:
        def __init__(self, url, code=200):
            self._url, self.code = url, code

        def geturl(self):
            return self._url
    assert e.ps._redirected("https://a/h", R("https://a/h"), "x", e.logger) is False
    assert e.ps._redirected("https://a/h", R("https://b/h"), "x", e.logger) is True
    assert e.ps._redirected("https://a/h", R("https://a/h", 307), "x", e.logger) is True


# --- A: the Speedtest CLI only gets the environment it needs ---

def test_cli_env_keeps_secrets_out(env, monkeypatch, tmp_path):
    e = env()
    for key, value in {"POSTGRES_PASSWORD": "pw", "DJANGO_SECRET_KEY": "sk", "REDIS_URL": "redis://:pw@x",
                       "PATH": "/usr/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                       "TZ": "America/Chicago", "HTTPS_PROXY": "http://proxy:3128", "no_proxy": "localhost",
                       "SSL_CERT_FILE": "/etc/ssl/cert.pem"}.items():
        monkeypatch.setenv(key, value)
    out = e.ps._cli_env()
    assert not {"POSTGRES_PASSWORD", "DJANGO_SECRET_KEY", "REDIS_URL"} & set(out)
    assert out["PATH"] == "/usr/bin" and out["HOME"] == str(tmp_path) and out["LC_ALL"] == "C.UTF-8"
    assert out["HTTPS_PROXY"] == "http://proxy:3128" and out["no_proxy"] == "localhost"
    assert out["SSL_CERT_FILE"] == "/etc/ssl/cert.pem" and out["TZ"] == "America/Chicago"


def test_cli_env_defaults(env, monkeypatch):
    e = env()
    monkeypatch.delenv("PATH", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent/home")
    out = e.ps._cli_env()
    assert out["PATH"].startswith("/usr/local/sbin") and out["HOME"] == e.ps.PLUGIN_DATA_DIR
