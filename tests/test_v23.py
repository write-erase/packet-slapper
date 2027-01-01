"""Compared with your usual numbers, and rechecking before alerting."""
import json
import time

import pytest

from conftest import FAKE_RESULT, wait_for

HOOK = "https://discord.example/webhook"

# FAKE_RESULT is 912.4 down, 41.8 up, ping 9.12 ms, 0% loss.
SLOW_UPLOAD = dict(FAKE_RESULT, upload=dict(FAKE_RESULT["upload"], bandwidth=2250000))  # 18 Mbps
FAR_SERVER = dict(FAKE_RESULT, ping={"latency": 259.11, "jitter": 2.07})


@pytest.fixture
def ps(env, monkeypatch):
    """ps.test(result, manual=..., **settings) -> (outcome, Discord posts during that test)."""
    e = env()
    posts = []
    monkeypatch.setattr(e.ps, "_post_to_discord", lambda url, payload, logger: posts.append(payload) or True)
    e.settings["discord_webhook_url"] = HOOK

    def test(result=None, manual=True, **settings):
        e.settings.update(settings)
        e.ps._run_speedtest = lambda logger, server_id=None, auto_update=True: dict(result or FAKE_RESULT)
        before = len(posts)
        out = e.ps._do_one_run(e.settings, e.logger, manual=manual)
        return out, posts[before:]

    def normal_week(n=5):
        for _ in range(n):
            test()

    e.test, e.normal_week, e.posts = test, normal_week, posts
    return e


def embed(payload):
    return payload["embeds"][0]


def field(payload, name):
    return next((f["value"] for f in embed(payload)["fields"] if name in f["name"]), None)


# --- Compared with usual ---

def test_no_usual_until_five_tests(ps):
    for _ in range(4):
        out, posts = ps.test()
        assert "usual" not in out["result"]
        assert field(posts[0], "usual") is None
    assert "Usual numbers after 5 tests in 7 days (4 so far)" in ps.status(ps.ps.Plugin())


def test_normal_result_says_normal(ps):
    ps.normal_week()
    out, posts = ps.test()
    assert out["result"]["usual"]["upload"] == 41.8
    assert "vs_usual" not in out["result"] and "Unusual" not in out["message"]
    assert field(posts[0], "Compared with usual") == "Normal · usual ↓ 912 · ↑ 42 Mbps · ping 9 ms"


def test_slow_upload_is_compared_with_usual(ps):
    ps.normal_week()
    out, posts = ps.test(SLOW_UPLOAD)
    assert "Unusual: ↑ 43% of usual" in out["message"]
    assert field(posts[0], "Compared with usual") == "⚠ ↑ 43% of usual\nUsual ↓ 912 · ↑ 42 Mbps · ping 9 ms"
    assert out["alerts"] == []  # off unless the alert setting is on


def test_far_away_server_ping_is_unusual(ps):
    ps.normal_week()
    out, _ = ps.test(FAR_SERVER)
    assert "Ping 259 ms (usual 9)" in out["message"]


def test_small_ping_rise_is_not_unusual(ps):
    ps.normal_week()
    out, _ = ps.test(dict(FAKE_RESULT, ping={"latency": 30.0, "jitter": 1}))  # over 2x, but under +30 ms
    assert "vs_usual" not in out["result"]


def test_one_bad_test_does_not_move_usual(ps):
    ps.normal_week()
    ps.test(SLOW_UPLOAD)
    out, _ = ps.test()
    assert out["result"]["usual"]["upload"] == 41.8  # median, not average


def test_failed_tests_count_in_status_but_not_in_usual(ps, monkeypatch):
    ps.normal_week()
    def boom(logger, server_id=None, auto_update=True):
        raise RuntimeError("timed out")
    monkeypatch.setattr(ps.ps, "_run_speedtest", boom)
    ps.ps._do_one_run(ps.settings, ps.logger, manual=True)
    assert "Usual ↓ 912 · ↑ 42 Mbps · ping 9 ms (5 tests in 7 days, 1 failed)" in ps.status(ps.ps.Plugin())


def test_history_survives_a_restart_and_is_capped(ps, monkeypatch):
    monkeypatch.setattr(ps.ps, "_HISTORY_MAX", 100)  # the real cap is 5000; 100 keeps the test quick
    for _ in range(ps.ps._HISTORY_MAX + 5):
        ps.ps._add_to_history({"at": time.time(), "ok": True, "down": 900, "up": 40, "ping": 10, "loss": 0}, ps.logger)
    ps.redis.d.clear()  # Redis starts empty after a restart; history is in the data folder
    assert len(ps.ps._load_history()) == ps.ps._HISTORY_MAX
    out, _ = ps.test()
    assert out["result"]["usual"]["tests"] == ps.ps._HISTORY_MAX


def test_old_tests_are_not_usual(ps):
    old = time.time() - 8 * 86400
    for _ in range(10):
        ps.ps._add_to_history({"at": old, "ok": True, "down": 100, "up": 5, "ping": 50, "loss": 0}, ps.logger)
    out, _ = ps.test()
    assert "usual" not in out["result"]


def test_unreadable_history_starts_over(ps):
    with open(ps.ps._history_path(), "w") as fh:
        fh.write("not json")
    out, _ = ps.test()
    assert out["status"] == "ok" and len(ps.ps._load_history()) == 1


def test_usual_stays_out_of_prometheus(ps):
    ps.normal_week()
    ps.test(SLOW_UPLOAD, prometheus_enabled=True)
    result = json.loads(ps.redis.get(ps.ps._METRICS_KEY))["result"]
    assert "usual" not in result and "vs_usual" not in result


def test_plain_discord_shows_usual(ps):
    ps.normal_week()
    _, posts = ps.test(SLOW_UPLOAD, discord_style="plain")
    assert "> Compared with usual: ⚠ ↑ 43% of usual · Usual ↓ 912 · ↑ 42 Mbps · ping 9 ms" in posts[0]


def test_alert_far_off_usual(ps):
    ps.normal_week()
    out, posts = ps.test(SLOW_UPLOAD, alert_vs_usual=True)
    assert out["alerts"] == ["↑ 43% of usual"]
    assert "Upload 18 Mbps is 43% of your usual 42 Mbps." in embed(posts[0])["description"]


# --- Recheck before alerting ---

def test_scheduled_alert_waits_for_a_recheck(ps):
    out, posts = ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30)
    assert out["alerts"] == []
    assert "Rechecking in 5 min: ↑<30" in out["message"]
    assert "testing again in 5 minutes" in embed(posts[0])["description"]
    assert embed(posts[0])["title"] == "Speedtest result"  # not an alert yet
    pending = json.loads(ps.redis.get(ps.ps._RECHECK_KEY))
    assert pending["codes"] == ["upload"] and pending["at"] > time.time() + 250
    assert "🔁 Recheck at" in ps.status(ps.ps.Plugin())


def test_recheck_confirms_the_alert(ps):
    ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30)
    out, posts = ps.test(SLOW_UPLOAD, manual=False)
    assert out["alerts"] == ["↑<30"]
    e = embed(posts[0])
    assert e["title"] == "⚠ Speedtest result"
    assert "Confirmed by a second test 5 minutes after the first" in e["description"]
    assert ps.redis.get(ps.ps._RECHECK_KEY) is None


def test_recheck_that_looks_fine_does_not_alert(ps):
    ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30)
    out, posts = ps.test(manual=False)
    assert out["alerts"] == []
    assert embed(posts[0])["description"] == "🔁 Rechecked: the earlier ↑<30 was a blip"
    assert ps.redis.get(ps.ps._RECHECK_KEY) is None


def test_alerts_only_mode_posts_nothing_until_confirmed(ps):
    _, posts = ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30, discord_post_mode="alerts")
    assert posts == []
    _, posts = ps.test(SLOW_UPLOAD, manual=False)
    assert len(posts) == 1 and "Confirmed" in embed(posts[0])["description"]


def test_alerts_only_mode_stays_quiet_after_a_blip(ps):
    ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30, discord_post_mode="alerts")
    _, posts = ps.test(manual=False)
    assert posts == []


def test_run_now_alerts_at_once(ps):
    out, _ = ps.test(SLOW_UPLOAD, manual=True, alert_min_upload_mbps=30)
    assert out["alerts"] == ["↑<30"] and ps.redis.get(ps.ps._RECHECK_KEY) is None


def test_vpn_alert_is_never_held(ps):
    vpn = dict(FAKE_RESULT, interface=dict(FAKE_RESULT["interface"], name="tun0"))
    ps.test(vpn, vpn_check="auto")
    out, _ = ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30)
    assert "VPN off" in out["alerts"] and "↑<30" in out["alerts"]
    assert ps.redis.get(ps.ps._RECHECK_KEY) is None


def test_ongoing_alert_is_not_rechecked_again(ps):
    ps.test(SLOW_UPLOAD, manual=True, alert_min_upload_mbps=30)
    out, _ = ps.test(SLOW_UPLOAD, manual=False)
    assert out["alerts"] == ["↑<30"] and ps.redis.get(ps.ps._RECHECK_KEY) is None


def test_recheck_can_be_turned_off(ps):
    out, _ = ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30, recheck_before_alerting=False)
    assert out["alerts"] == ["↑<30"]


def test_recheck_without_redis(env, monkeypatch):
    e = env(redis_on=False)
    e.ps._run_speedtest = lambda logger, server_id=None, auto_update=True: dict(SLOW_UPLOAD)
    e.settings["alert_min_upload_mbps"] = 30
    assert e.ps._do_one_run(e.settings, e.logger, manual=False)["alerts"] == []
    assert e.ps._do_one_run(e.settings, e.logger, manual=False)["alerts"] == ["↑<30"]


def test_scheduler_queues_the_recheck_once_when_due(ps):
    ps.settings["scheduler_interval"] = "60"
    ps.redis.set(ps.ps._STATE_KEY, json.dumps({"next_run_at": time.time() + 3000, "started_at": time.time()}))
    ps.ps._set_recheck(ps.logger, {"at": time.time() - 1, "codes": ["upload"], "names": ["↑<30"]})
    queued = []
    ps.start_leader(dispatch=lambda action, params: queued.append((action, params)))
    assert wait_for(lambda: queued)
    time.sleep(0.3)
    assert queued == [("run_now", {"scheduled": True, "recheck": True})]
    assert json.loads(ps.redis.get(ps.ps._RECHECK_KEY))["started"]
    assert "🔁 Recheck running (↑<30)" in ps.status(ps.ps.Plugin())


def test_recheck_is_dropped_when_someone_is_watching(ps):
    ps.test(SLOW_UPLOAD, manual=False, alert_min_upload_mbps=30)
    ps.redis.sadd("live:channel:abc:clients", "client-1")
    out, posts = ps.test(SLOW_UPLOAD, manual=False, skip_if_streaming=True)
    assert out["status"] == "skipped" and posts == []
    assert ps.redis.get(ps.ps._RECHECK_KEY) is None


# --- Compared with your plan ---

def test_no_plan_changes_nothing(ps):
    out, posts = ps.test()
    assert "plan" not in out["result"] and "of plan" not in out["message"]
    assert field(posts[0], "Download") == "912.4 Mbps\n\u200b"


def test_result_shows_share_of_plan(ps):
    out, posts = ps.test(SLOW_UPLOAD, plan_download_mbps=1000, plan_upload_mbps=35)
    assert "↓ 91% · ↑ 51% of plan" in out["message"]
    assert field(posts[0], "Download") == "912.4 Mbps\n▰▰▰▰▰▰▰▰▰▱\n91% of plan\n\u200b"
    assert field(posts[0], "Upload") == "18.0 Mbps\n▰▰▰▰▰▱▱▱▱▱\n51% of plan\n\u200b"


def test_plan_can_be_upload_only(ps):
    out, posts = ps.test(plan_upload_mbps="35")
    assert "↑ 119% of plan" in out["message"]
    assert field(posts[0], "Download") == "912.4 Mbps\n\u200b"


def test_plain_discord_and_log_show_share_of_plan(ps, caplog):
    import logging
    with caplog.at_level(logging.INFO):
        _, posts = ps.test(discord_style="plain", plan_download_mbps=1000)
    assert "> Download: `912.4 Mbps` (91% of plan)" in posts[0]
    assert "↓ 912.4 Mbps (91% of plan)" in caplog.text


def test_status_shows_usual_as_share_of_plan(ps):
    ps.normal_week()
    ps.settings.update(plan_download_mbps=1000, plan_upload_mbps=35)
    assert "(5 tests in 7 days, ↓ 91% · ↑ 119% of plan)" in ps.status(ps.ps.Plugin())


def test_bad_plan_value_is_ignored(ps):
    out, _ = ps.test(plan_download_mbps="gig")
    assert out["status"] == "ok" and "plan" not in out["result"]


def test_plan_stays_out_of_prometheus(ps):
    ps.test(plan_download_mbps=1000, prometheus_enabled=True)
    assert "plan" not in json.loads(ps.redis.get(ps.ps._METRICS_KEY))["result"]


# --- Dispatcharr's own traffic during the test ---

def streaming_during_test(e, provider_bytes=0, viewer_bytes=0, vod_bytes=0, seconds=0.2, ip="93.184.216.34"):
    """A fake speedtest during which Dispatcharr pulls and sends this many bytes."""
    e.redis.hset("live:channel:abc:metadata", mapping={"total_bytes": 5_000_000})
    e.redis.sadd("live:channel:abc:clients", "client-1")
    e.redis.hset("live:channel:abc:clients:client-1", mapping={"bytes_sent": 7_000_000, "ip_address": ip})
    if vod_bytes:
        e.redis.hset("vod_persistent_connection:sess-1", mapping={"bytes_sent": 1_000, "client_ip": ip})

    def fake(logger, server_id=None, auto_update=True):
        time.sleep(seconds)
        e.redis.hset("live:channel:abc:metadata", "total_bytes", 5_000_000 + provider_bytes)
        e.redis.hset("live:channel:abc:clients:client-1", "bytes_sent", 7_000_000 + viewer_bytes)
        if vod_bytes:
            e.redis.hset("vod_persistent_connection:sess-1", "bytes_sent", 1_000 + vod_bytes)
        return dict(FAKE_RESULT)
    e.ps._run_speedtest = fake


def run_now(e):
    return e.ps._do_one_run(e.settings, e.logger, manual=True)


def test_traffic_during_the_test_is_shown(ps):
    streaming_during_test(ps, provider_bytes=250_000, viewer_bytes=500_000)
    out = run_now(ps)
    t = out["result"]["dispatcharr_traffic"]
    assert 8 <= t["from_providers"] <= 10.5 and 16 <= t["to_viewers"] <= 20.5  # 2 and 4 Mbit over ~0.2 s
    assert "Dispatcharr ↓" in out["message"]
    value = field(ps.posts[-1], "Dispatcharr during this test")
    assert "Mbps from providers · ↑" in value and "Mbps to remote viewers" in value


def test_vod_viewers_count_too(ps):
    streaming_during_test(ps, vod_bytes=500_000)
    t = run_now(ps)["result"]["dispatcharr_traffic"]
    assert t["from_providers"] == 0 and t["to_viewers"] >= 16


def test_idle_dispatcharr_shows_nothing(ps):
    streaming_during_test(ps)
    out = run_now(ps)
    assert "dispatcharr_traffic" not in out["result"] and "Dispatcharr ↓" not in out["message"]
    assert field(ps.posts[-1], "Dispatcharr during") is None


def test_viewer_who_joins_during_the_test_counts(ps):
    def fake(logger, server_id=None, auto_update=True):
        time.sleep(0.2)
        ps.redis.hset("live:channel:xyz:clients:late", mapping={"bytes_sent": 500_000, "ip_address": "151.101.1.69"})
        return dict(FAKE_RESULT)
    ps.ps._run_speedtest = fake
    assert run_now(ps)["result"]["dispatcharr_traffic"]["to_viewers"] >= 16


def test_traffic_without_redis_is_skipped(env):
    e = env(redis_on=False)
    out = e.ps._do_one_run(e.settings, e.logger, manual=True)
    assert out["status"] == "ok" and "dispatcharr_traffic" not in out["result"]


def test_traffic_stays_out_of_prometheus(ps):
    streaming_during_test(ps, viewer_bytes=500_000)
    ps.settings["prometheus_enabled"] = True
    run_now(ps)
    assert "dispatcharr_traffic" not in json.loads(ps.redis.get(ps.ps._METRICS_KEY))["result"]


def test_traffic_in_plain_discord(ps):
    streaming_during_test(ps, viewer_bytes=500_000)
    ps.settings["discord_style"] = "plain"
    run_now(ps)
    assert "> Dispatcharr during this test: ↑" in ps.posts[-1]


@pytest.mark.parametrize("ip", ["192.168.1.50", "10.0.0.7", "172.18.0.3", "127.0.0.1", "fe80::1", "::ffff:192.168.1.5"])
def test_viewers_on_your_network_dont_count_as_upload(ps, ip):
    streaming_during_test(ps, provider_bytes=250_000, viewer_bytes=500_000, vod_bytes=500_000, ip=ip)
    t = run_now(ps)["result"]["dispatcharr_traffic"]
    assert t["to_viewers"] == 0 and t["from_providers"] >= 8
    assert "remote viewers" not in field(ps.posts[-1], "Dispatcharr during")


def test_local_viewers_only_shows_nothing_for_upload(ps):
    streaming_during_test(ps, viewer_bytes=500_000, ip="192.168.1.50")
    assert "dispatcharr_traffic" not in run_now(ps)["result"]


@pytest.mark.parametrize("ip", ["100.101.102.103", "", "not-an-ip"])
def test_tailscale_and_unknown_viewers_count_as_remote(ps, ip):
    streaming_during_test(ps, viewer_bytes=500_000, ip=ip)
    assert run_now(ps)["result"]["dispatcharr_traffic"]["to_viewers"] >= 16


def test_history_entries_with_bad_timestamps_are_ignored(ps):
    with open(ps.ps._history_path(), "w") as fh:
        json.dump([{"at": "yesterday", "ok": True}, {"at": True, "ok": True}, "junk", {"ok": True}], fh)
    out, _ = ps.test()
    assert out["status"] == "ok" and "Usual numbers after 5 tests in 7 days (1 so far)" in ps.status(ps.ps.Plugin())


def test_history_drops_tests_older_than_15_days(ps):
    old = time.time() - 16 * 86400
    ps.ps._add_to_history({"at": old, "ok": True, "down": 1, "up": 1, "ping": 1, "loss": 0}, ps.logger)
    ps.ps._add_to_history({"at": time.time(), "ok": True, "down": 2, "up": 2, "ping": 2, "loss": 0}, ps.logger)
    assert [h["down"] for h in ps.ps._load_history()] == [2]
