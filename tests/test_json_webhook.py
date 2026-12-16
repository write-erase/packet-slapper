"""The JSON webhook: every event as JSON, for Home Assistant, n8n and similar tools."""
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

UTC = timezone.utc
URL = "http://automation.example/webhook"


@pytest.fixture
def j(env, monkeypatch):
    e = env()
    sent, discord = [], []

    def post_json(url, body, logger, secret=""):
        sent.append({"url": url, "body": body, "secret": secret})
        return True

    def post_discord(url, payload, logger, silent=False):
        if not (url or "").strip():
            return None
        discord.append(payload)
        return True
    monkeypatch.setattr(e.ps, "_post_json", post_json)
    monkeypatch.setattr(e.ps, "_post_to_discord", post_discord)
    e.settings.update(json_webhook_url=URL, display_timezone="UTC")
    e.sent, e.discord = sent, discord
    return e


def test_nothing_sent_without_a_url(j):
    j.settings["json_webhook_url"] = ""
    j.ps._do_one_run(j.settings, j.logger, manual=True)
    assert j.sent == []


def test_every_result_is_sent(j):
    j.ps._do_one_run(j.settings, j.logger, manual=True)
    body = j.sent[0]["body"]
    assert body["source"] == "packet_slapper" and body["event"] == "result"
    assert body["version"] == j.ps._MANIFEST["version"]
    assert body["quiet_hours"] is False and body["alerts"] == [] and body["cleared"] == []
    data = body["data"]
    assert data["download_mbps"] == 912.4 and data["upload_mbps"] == 41.8 and data["manual"] is True
    assert data["capacity"]["viewers"] == 4 and data["bufferbloat_grade"] == "C"
    assert "exit_ip" not in data  # follows 'Include exit IP in Discord posts'
    assert "**" not in body["text"] and "Download: 912.4 Mbps" in body["text"]
    assert "https://www.speedtest.net/result/c/8f2e1c4a" in body["text"]
    json.dumps(body)


def test_exit_ip_when_allowed(j):
    j.settings["discord_include_exit_ip"] = True
    j.ps._do_one_run(j.settings, j.logger, manual=True)
    assert j.sent[0]["body"]["data"]["exit_ip"] == "203.0.113.45"


def test_alerts_and_recoveries(j):
    j.settings.update(alert_min_upload_mbps=50)
    j.ps._do_one_run(j.settings, j.logger, manual=True)
    alerts = j.sent[0]["body"]["alerts"]
    assert alerts == [{"code": "upload", "short": "↑<50",
                       "detail": "Upload 41.8 Mbps is below your 50 Mbps alert."}]
    assert j.sent[0]["body"]["text"].startswith("⚠ Upload 41.8 Mbps")
    j.settings["alert_min_upload_mbps"] = 30
    j.ps._do_one_run(j.settings, j.logger, manual=True)
    assert j.sent[1]["body"]["cleared"][0]["code"] == "upload"


def test_every_result_even_with_discord_on_alerts_only(j):
    j.settings.update(discord_webhook_url="https://discord.example/hook", discord_post_mode="alerts")
    j.ps._do_one_run(j.settings, j.logger, manual=False)
    assert j.discord == [] and j.sent[0]["body"]["event"] == "result"


def test_not_held_in_quiet_hours(j):
    now = datetime.now(UTC)
    j.settings.update(discord_webhook_url="https://discord.example/hook", alert_min_upload_mbps=50,
                      recheck_before_alerting=False, quiet_mode="hold",
                      quiet_hours=f"{(now - timedelta(hours=1)):%H:%M}-{(now + timedelta(hours=1)):%H:%M}")
    j.ps._do_one_run(j.settings, j.logger, manual=False)
    assert j.discord == []
    assert j.sent[0]["body"]["quiet_hours"] is True and j.sent[0]["body"]["alerts"][0]["code"] == "upload"


def test_failed_test(j):
    def broken(logger, server_id=None, auto_update=True):
        raise RuntimeError("no route to host")
    j.ps._run_speedtest = broken
    j.ps._do_one_run(j.settings, j.logger, manual=False)
    body = j.sent[0]["body"]
    assert body["event"] == "test_failed" and body["data"] == {"error": "no route to host", "manual": False}
    assert body["alerts"][0]["code"] == "failed"


def test_outage(j):
    j.settings["watch_outages"] = True
    t = time.time()
    for i, up in enumerate((True, False, False, True)):
        j.ps._outage_tick(j.settings, j.logger, online=up, now=t + 60 * i)
    body = j.sent[0]["body"]
    assert body["event"] == "outage" and body["data"] == {"start": t + 60, "end": t + 180, "seconds": 120}
    assert body["text"].startswith("Connection is back. Connection down ")


def test_buffering(j, monkeypatch):
    j.settings["alert_buffering_per_hour"] = 2
    monkeypatch.setattr(j.ps, "_recent_buffering", lambda logger: (3, [("ESPN", 2), ("CNN", 1)]))
    assert j.ps._check_buffering_alert(j.settings, j.logger, j.redis) is True
    data = j.sent[0]["body"]["data"]
    assert j.sent[0]["body"]["event"] == "buffering"
    assert data["count"] == 3 and data["channels"] == [{"name": "ESPN", "count": 2}, {"name": "CNN", "count": 1}]


def test_weekly_summary_without_discord(j):
    j.settings["weekly_summary"] = True
    monday = datetime(2026, 12, 14, 9, 5, tzinfo=UTC).timestamp()
    assert j.ps._weekly_tick(j.settings, j.logger, j.redis, now=monday) is True
    assert j.ps._weekly_tick(j.settings, j.logger, j.redis, now=monday + 60) is False
    body = j.sent[0]["body"]
    assert body["event"] == "weekly_summary" and body["text"].startswith("Weekly summary (")
    assert body["data"]["week_label"] == "Dec 7"


def test_monthly_report_without_discord(j):
    j.settings["monthly_report"] = True
    assert j.ps._monthly_tick(j.settings, j.logger, j.redis,
                              now=datetime(2026, 12, 1, 9, 5, tzinfo=UTC).timestamp()) is True
    body = j.sent[0]["body"]
    assert body["event"] == "monthly_report" and body["data"]["label"] == "November 2026"


def test_summary_marked_sent_after_discord_even_if_json_fails(j, monkeypatch):
    j.settings.update(weekly_summary=True, discord_webhook_url="https://discord.example/hook")
    monkeypatch.setattr(j.ps, "_post_json", lambda *a, **k: False)
    monday = datetime(2026, 12, 14, 9, 5, tzinfo=UTC).timestamp()
    assert j.ps._weekly_tick(j.settings, j.logger, j.redis, now=monday) is True


@pytest.mark.parametrize("discord,json_url,expect", [
    ("", "", ("ok", "No Discord or JSON webhook set")),
    ("", URL, ("ok", "Test message sent to the JSON webhook")),
    ("https://discord.example/hook", URL, ("ok", "Test message sent to Discord and the JSON webhook")),
    ("https://discord.example/hook", "", ("ok", "Test message sent to Discord")),
])
def test_send_test_message(j, discord, json_url, expect):
    j.settings.update(discord_webhook_url=discord, json_webhook_url=json_url)
    out = j.ps.Plugin().run("test_webhook", {}, j.ctx)
    assert out["status"] == expect[0] and out["message"].startswith(expect[1])
    if json_url:
        assert j.sent[0]["body"]["event"] == "test_message"


def test_send_test_message_partial(j, monkeypatch):
    j.settings["discord_webhook_url"] = "https://discord.example/hook"
    monkeypatch.setattr(j.ps, "_post_json", lambda *a, **k: False)
    out = j.ps.Plugin().run("test_webhook", {}, j.ctx)
    assert out == {"status": "partial",
                   "message": "Test message sent to Discord; the JSON webhook failed (see the Dispatcharr log)"}


def test_strip_md(j):
    assert j.ps._strip_md("**Title**\n> Host: `x`\n> Result: <https://a.example/r>") == \
        "Title\nHost: x\nResult: https://a.example/r"


def test_real_post_with_secret(env):
    e = env()
    got = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            got["auth"] = self.headers.get("Authorization")
            got["type"] = self.headers.get("Content-Type")
            got["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.handle_request, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/hook"
        assert e.ps._post_json(url, {"event": "x"}, e.logger, "s3cret") is True
    finally:
        server.server_close()
    assert got == {"auth": "Bearer s3cret", "type": "application/json", "body": {"event": "x"}}


def test_bad_urls(env):
    e = env()
    assert e.ps._post_json("ftp://x", {}, e.logger) is False
    assert e.ps._post_json("", {}, e.logger) is None
    assert e.ps._post_json("http://127.0.0.1:9/nothing", {}, e.logger) is False
