"""Room for (viewer capacity), outages, quiet hours, daily summaries and the monthly report."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

UTC = timezone.utc
HOOK = "https://discord.example/webhook"


@pytest.fixture
def r(env, monkeypatch):
    e = env()
    posts = []

    def post(url, payload, logger, silent=False):
        posts.append({"payload": payload, "silent": silent})
        return True
    monkeypatch.setattr(e.ps, "_post_to_discord", post)
    e.settings.update(discord_webhook_url=HOOK, display_timezone="UTC", watch_outages=True)
    e.posts = posts
    return e


def quiet_now(e, mode="silent"):
    """Quiet hours that include the current minute."""
    now = datetime.now(UTC)
    start = (now - timedelta(hours=1)).strftime("%H:%M")
    end = (now + timedelta(hours=1)).strftime("%H:%M")
    e.settings.update(quiet_hours=f"{start}-{end}", quiet_mode=mode)


def not_quiet_now(e, mode="hold"):
    now = datetime.now(UTC)
    start = (now + timedelta(hours=1)).strftime("%H:%M")
    end = (now + timedelta(hours=2)).strftime("%H:%M")
    e.settings.update(quiet_hours=f"{start}-{end}", quiet_mode=mode)


# --- Room for ---

def test_capacity_keeps_20_percent_spare(r):
    c = r.ps._capacity(1000, 41.8, 8)
    assert c == {"viewers": 4, "streams": 100, "per": 8}
    assert r.ps._fmt_capacity(c) == "↑ 4 remote viewers · ↓ 100 provider streams at 8 Mbps each, keeping 20% spare"
    assert r.ps._fmt_capacity(r.ps._capacity(12, 10, 8)).startswith("↑ 1 remote viewer · ↓ 1 provider stream ")
    assert r.ps._capacity(None, 40, 8) is None


def test_stream_bitrate_setting(r):
    assert r.ps._stream_mbps({}, r.logger) == 8
    assert r.ps._stream_mbps({"stream_mbps": "20"}, r.logger) == 20
    assert r.ps._stream_mbps({"stream_mbps": 0}, r.logger) is None
    assert r.ps._stream_mbps({"stream_mbps": "lots"}, r.logger) == 8


def test_result_shows_room_for(r):
    out = r.ps._do_one_run(r.settings, r.logger, manual=True)
    assert out["result"]["capacity"]["viewers"] == 4
    fields = r.posts[0]["payload"]["embeds"][0]["fields"]
    room = [f for f in fields if "Room for" in f["name"]][0]
    assert room["value"] == "↑ 4 remote viewers · ↓ 91 provider streams\nat 8 Mbps each, keeping 20% spare"


def test_room_for_can_be_turned_off(r):
    r.settings["stream_mbps"] = 0
    out = r.ps._do_one_run(r.settings, r.logger, manual=True)
    assert "capacity" not in out["result"]
    assert not [f for f in r.posts[0]["payload"]["embeds"][0]["fields"] if "Room for" in f["name"]]


def test_plain_post_shows_room_for(r):
    r.settings["discord_style"] = "plain"
    r.ps._do_one_run(r.settings, r.logger, manual=True)
    assert "> Room for: ↑ 4 remote viewers · ↓ 91 provider streams at 8 Mbps each" in r.posts[0]["payload"]


# --- Quiet hours ---

def test_quiet_window_parsing(r):
    q = r.ps._quiet_window
    assert q({}) is None
    assert q({"quiet_hours": "22:00-07:00"}) == ((22, 0), (7, 0))
    assert q({"quiet_hours": "22:00 – 7"}) == ((22, 0), (7, 0))
    assert q({"quiet_hours": "late"}) == "bad"
    assert q({"quiet_hours": "22:00-22:00"}) == "bad"
    assert q({"quiet_hours": "25:00-07:00"}) == "bad"


def test_in_quiet_wraps_past_midnight(r):
    s = {"quiet_hours": "22:00-07:00", "display_timezone": "UTC"}
    at = lambda h, m=0: datetime(2026, 12, 15, h, m, tzinfo=UTC).timestamp()  # noqa: E731
    assert r.ps._in_quiet(s, at(23)) and r.ps._in_quiet(s, at(3)) and r.ps._in_quiet(s, at(6, 59))
    assert not r.ps._in_quiet(s, at(7)) and not r.ps._in_quiet(s, at(12)) and not r.ps._in_quiet(s, at(21, 59))
    s["quiet_hours"] = "01:00-05:00"
    assert r.ps._in_quiet(s, at(2)) and not r.ps._in_quiet(s, at(23))


def test_quiet_hours_post_silently(r):
    quiet_now(r)
    r.ps._send(r.settings, "hello", r.logger)
    r.ps._send(r.settings, "alert!", r.logger, alert=True)
    assert [p["silent"] for p in r.posts] == [True, True]


def test_manual_tests_post_normally_in_quiet_hours(r):
    quiet_now(r, "hold")
    r.ps._do_one_run(r.settings, r.logger, manual=True)
    assert r.posts and r.posts[0]["silent"] is False


def test_hold_keeps_alerts_for_the_morning(r):
    quiet_now(r, "hold")
    r.settings.update(alert_min_upload_mbps=50, recheck_before_alerting=False)
    out = r.ps._do_one_run(r.settings, r.logger, manual=False)
    assert r.posts == []
    assert "held for the morning" in out["message"]
    held = r.ps._load_held()
    assert len(held) == 1 and held[0]["codes"] == ["upload"] and "below your 50 Mbps alert" in held[0]["text"]

    r.settings["alert_min_upload_mbps"] = 30  # the next test is fine: cleared overnight
    r.ps._do_one_run(r.settings, r.logger, manual=False)
    assert r.posts == []
    assert r.ps._load_held()[0].get("cleared_at")

    assert r.ps._quiet_tick(r.settings, r.logger, r.redis) is False  # still quiet
    not_quiet_now(r)
    assert r.ps._quiet_tick(r.settings, r.logger, r.redis) is True
    embed = r.posts[0]["payload"]["embeds"][0]
    assert embed["title"] == "While quiet hours were on: 1 alert"
    assert "(cleared by " in embed["description"] and r.posts[0]["silent"] is False
    assert r.ps._load_held() == []
    assert r.ps._quiet_tick(r.settings, r.logger, r.redis) is False


def test_morning_post_says_still_happening(r):
    quiet_now(r, "hold")
    r.settings.update(alert_min_upload_mbps=50, recheck_before_alerting=False)
    r.ps._do_one_run(r.settings, r.logger, manual=False)
    not_quiet_now(r)
    r.ps._quiet_tick(r.settings, r.logger, r.redis)
    assert "(still happening)" in r.posts[0]["payload"]["embeds"][0]["description"]


def test_hold_mode_still_posts_ordinary_results_silently(r):
    quiet_now(r, "hold")
    r.ps._do_one_run(r.settings, r.logger, manual=False)
    assert len(r.posts) == 1 and r.posts[0]["silent"] is True


def test_alert_from_before_quiet_hours_clears_overnight(r):
    r.settings.update(alert_min_upload_mbps=50, recheck_before_alerting=False)
    r.ps._do_one_run(r.settings, r.logger, manual=False)  # alert posted before quiet hours
    quiet_now(r, "hold")
    r.settings["alert_min_upload_mbps"] = 30
    r.ps._do_one_run(r.settings, r.logger, manual=False)
    assert len(r.posts) == 1
    held = r.ps._load_held()
    assert held[0]["kind"] == "cleared" and held[0]["text"].startswith("Back to normal")


def test_quiet_hours_in_status(r):
    r.settings["quiet_hours"] = "22:00-07:00"
    assert "Quiet hours 22:00–07:00" in r.status(r.ps.Plugin())
    r.settings["quiet_hours"] = "nope"
    assert "Quiet hours: couldn't read 'nope' (use 22:00-07:00)" in r.status(r.ps.Plugin())


# --- Outages ---

def test_outage_is_recorded_and_posted_when_back(r):
    t = time.time()
    tick = r.ps._outage_tick
    assert tick(r.settings, r.logger, online=True, now=t) is None
    assert tick(r.settings, r.logger, online=False, now=t + 60) is None
    assert tick(r.settings, r.logger, online=False, now=t + 120) == "down"
    for minute in range(3, 16):  # checked every minute while it's down
        assert tick(r.settings, r.logger, online=False, now=t + 60 * minute) is None
    outage = tick(r.settings, r.logger, online=True, now=t + 960)
    assert outage == {"start": t + 60, "end": t + 960}
    assert r.ps._load_outages() == [outage]
    embed = r.posts[0]["payload"]["embeds"][0]
    assert embed["title"] == "✅ Connection is back" and "(15m)" in embed["description"]


def test_one_failed_check_is_a_blip(r):
    t = time.time()
    r.ps._outage_tick(r.settings, r.logger, online=True, now=t)
    r.ps._outage_tick(r.settings, r.logger, online=False, now=t + 60)
    assert r.ps._outage_tick(r.settings, r.logger, online=True, now=t + 120) is None
    assert r.ps._load_outages() == [] and r.posts == []


def test_no_outage_until_the_connection_has_worked(r):
    for _ in range(3):
        assert r.ps._outage_tick(r.settings, r.logger, online=False) is None
    assert r.ps._outage_now() == {}


def test_outages_are_off_by_default(r):
    del r.settings["watch_outages"]
    assert r.ps._outage_tick(r.settings, r.logger, online=True) is None
    assert "outage" not in r.status(r.ps.Plugin()).lower()


def test_outages_can_be_turned_off(r):
    r.settings["watch_outages"] = False
    r.ps._outage_tick(r.settings, r.logger, online=True)
    for _ in range(3):
        r.ps._outage_tick(r.settings, r.logger, online=False)
    assert r.ps._outage_now() == {}


def test_scheduled_tests_wait_out_an_outage(r):
    t = time.time()
    for i, up in enumerate((True, False, False)):
        r.ps._outage_tick(r.settings, r.logger, online=up, now=t + 60 * i)
    sched = r.ps._Scheduler(lambda: r.settings, r.logger)
    assert r.ps._scheduled_run(sched, r.redis, r.settings, r.logger) == "down"
    assert r.runs == []
    assert "Connection down since" in r.status(r.ps.Plugin())


def test_outages_in_status_and_weekly(r):
    now = time.time()
    with open(r.ps.os.path.join(r.data_dir, "outages.json"), "w") as fh:
        json.dump([{"start": now - 3600, "end": now - 3000}], fh)
    assert "1 outage in 7 days; last " in r.status(r.ps.Plugin())
    stats = r.ps._outage_stats(r.ps._load_outages(), now - 86400, now)
    assert r.ps._fmt_outage_stats(stats, r.settings).startswith("1 · 10m in all (")


# --- Daily summaries and the monthly report ---

def day_entry(when, down=900.0, up=38.0, **extra):
    return dict({"at": when.timestamp(), "ok": True, "down": down, "up": up, "ping": 12.0, "loss": 0.0}, **extra)


def test_daily_totals(r):
    r.settings.update(plan_download_mbps=1000, plan_upload_mbps=35)
    day = datetime(2026, 11, 3, 20, tzinfo=UTC)
    r.ps._record_day(day_entry(day, down=900, up=20), r.settings, r.logger)
    r.ps._record_day(day_entry(day, down=700, up=36), r.settings, r.logger)
    r.ps._record_day({"at": day.timestamp(), "ok": False}, r.settings, r.logger)
    r.ps._record_day({"at": day.timestamp(), "skipped": True}, r.settings, r.logger)
    d = r.ps._read_json_file("daily.json", {})["2026-11-03"]
    assert d["tests"] == 2 and d["failed"] == 1 and d["skipped"] == 1
    assert d["down"] == [2, 1600, 700, 900]
    assert d["down_met"] == [2, 1] and d["up_met"] == [2, 1]
    assert d["parts"]["18"] == [2, 1600, 56]


def test_daily_totals_keep_92_days(r):
    start = datetime(2026, 1, 1, 12, tzinfo=UTC)
    for i in range(100):
        r.ps._record_day(day_entry(start + timedelta(days=i)), r.settings, r.logger)
    days = r.ps._read_json_file("daily.json", {})
    assert len(days) == 92 and min(days) == "2026-01-09"


def fill_november(r):
    r.settings.update(plan_download_mbps=1000, plan_upload_mbps=35)
    for day in range(1, 31):
        for hour, up in ((3, 36.0), (10, 35.0), (15, 34.0), (20, 18.0)):
            r.ps._record_day(day_entry(datetime(2026, 11, day, hour, tzinfo=UTC), up=up), r.settings, r.logger)
    r.ps._record_day({"at": datetime(2026, 11, 5, tzinfo=UTC).timestamp(), "ok": False}, r.settings, r.logger)
    start = datetime(2026, 11, 9, 2, 4, tzinfo=UTC).timestamp()
    with open(r.ps.os.path.join(r.data_dir, "outages.json"), "w") as fh:
        json.dump([{"start": start, "end": start + 900}], fh)


def test_monthly_summary(r):
    fill_november(r)
    m = r.ps._monthly_summary(r.ps._read_json_file("daily.json", {}), r.ps._load_outages(),
                              datetime(2026, 11, 1, tzinfo=UTC))
    assert m["label"] == "November 2026" and m["tests"] == 120 and m["failed"] == 1
    assert m["down_met"] == 100 and m["up_met"] == 75
    assert m["slow"] and m["slow"][0]["key"] == "up" and m["slow"][0]["slow"][0][1] == "in the evening"
    assert m["outages"]["count"] == 1 and m["outages"]["total"] == 900


def test_monthly_report_posts_on_the_first_once(r):
    fill_november(r)
    r.settings["monthly_report"] = True
    before = datetime(2026, 12, 1, 8, 59, tzinfo=UTC).timestamp()
    due = datetime(2026, 12, 1, 9, 5, tzinfo=UTC).timestamp()
    assert r.ps._monthly_tick(r.settings, r.logger, r.redis, now=before) is False
    assert r.ps._monthly_tick(r.settings, r.logger, r.redis, now=due) is True
    assert r.ps._monthly_tick(r.settings, r.logger, r.redis, now=due + 7200) is False
    embed = r.posts[0]["payload"]["embeds"][0]
    assert embed["title"] == "Monthly report · November 2026"
    names = [f["name"] for f in embed["fields"]]
    assert names[-3:] == ["⊗ Outages", "⊞ Room for", "⊙ When it's slowest"]
    assert "80% of plan in 75% of tests" in embed["fields"][1]["value"]
    assert embed["fields"][6]["value"].startswith("1 · 15m in all (")


def test_monthly_report_off_by_default(r):
    fill_november(r)
    assert r.ps._monthly_tick(r.settings, r.logger, r.redis,
                              now=datetime(2026, 12, 1, 9, 5, tzinfo=UTC).timestamp()) is False


def test_monthly_report_plain(r):
    fill_november(r)
    r.settings.update(monthly_report=True, discord_style="plain")
    r.ps._monthly_tick(r.settings, r.logger, r.redis, now=datetime(2026, 12, 1, 9, 5, tzinfo=UTC).timestamp())
    text = r.posts[0]["payload"]
    assert text.startswith("**Monthly report · November 2026**")
    assert "> Outages: 1 · 15m in all" in text and "> Room for: " in text


def test_empty_month(r):
    r.settings["monthly_report"] = True
    r.ps._monthly_tick(r.settings, r.logger, r.redis, now=datetime(2026, 12, 1, 9, 5, tzinfo=UTC).timestamp())
    assert r.posts[0]["payload"]["embeds"][0]["description"] == "No tests ran last month."


def test_next_monthly(r):
    r.settings["monthly_report"] = True
    due = r.ps._next_monthly(r.settings, now=datetime(2026, 12, 15, tzinfo=UTC).timestamp())
    assert (due.year, due.month, due.day, due.hour) == (2027, 1, 1, 9)
    due = r.ps._next_monthly(r.settings, now=datetime(2026, 12, 1, 8, tzinfo=UTC).timestamp())
    assert (due.month, due.day) == (12, 1)


def test_tests_feed_the_daily_totals(r):
    r.ps._do_one_run(r.settings, r.logger, manual=True)
    today = datetime.now(UTC).date().isoformat()
    assert r.ps._read_json_file("daily.json", {})[today]["tests"] == 1


def test_status_shows_room_for_and_monthly(r):
    for _ in range(5):
        r.ps._do_one_run(r.settings, r.logger, manual=True)
    r.settings["monthly_report"] = True
    status = r.status(r.ps.Plugin())
    assert "Room for ↑ 4 remote viewers · ↓ 91 provider streams at 8 Mbps each" in status
    assert "Monthly report " in status and "No outages in 7 days" in status


def test_online_check_uses_a_plain_socket(env):
    import socket
    e = env()
    online = e.ps._real_online
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        assert online(targets=(("127.0.0.1", port),), timeout=1) is True
    finally:
        listener.close()
    assert online(targets=(("127.0.0.1", port),), timeout=1) is False
    assert "create_connection" not in open(e.ps.__file__).read()


# --- 2.6.3 fixes ---

def test_ongoing_alert_overnight_still_posts_silently_in_hold_mode(r):
    r.settings.update(discord_post_mode="every", alert_min_upload_mbps=50, recheck_before_alerting=False)
    r.ps._do_one_run(r.settings, r.logger, manual=False)  # the alert starts in the daytime
    quiet_now(r, "hold")
    r.ps._do_one_run(r.settings, r.logger, manual=False)  # still there at night
    assert [p["silent"] for p in r.posts] == [False, True]
    assert r.ps._load_held() == []


def test_repeated_failures_overnight_post_silently_in_hold_mode(r):
    def broken(logger, server_id=None, auto_update=True):
        raise RuntimeError("no route to host")
    r.ps._run_speedtest = broken
    r.settings["discord_post_mode"] = "every"
    r.ps._do_one_run(r.settings, r.logger, manual=False)
    quiet_now(r, "hold")
    r.ps._do_one_run(r.settings, r.logger, manual=False)
    assert [p["silent"] for p in r.posts] == [False, True]


def test_turning_outages_off_forgets_an_outage_in_progress(r):
    t = time.time() - 5 * 86400
    for i, up in enumerate((True, False, False)):
        r.ps._outage_tick(r.settings, r.logger, online=up, now=t + 60 * i)
    r.settings["watch_outages"] = False
    r.ps._outage_tick(r.settings, r.logger, online=True, now=t + 600)
    assert r.ps._outage_now() == {}
    r.settings["watch_outages"] = True
    assert r.ps._outage_tick(r.settings, r.logger, online=True) is None
    assert r.ps._load_outages() == [] and r.posts == []


def test_outage_ends_at_the_last_check_after_a_gap(r):
    t = time.time() - 5 * 86400
    for i, up in enumerate((True, False, False, False)):
        r.ps._outage_tick(r.settings, r.logger, online=up, now=t + 60 * i)
    # Dispatcharr was stopped for days; the first check after it is fine
    assert r.ps._outage_tick(r.settings, r.logger, online=True) is None
    assert r.ps._load_outages() == [{"start": t + 60, "end": t + 240}]
    assert r.posts == [] and r.ps._outage_now() == {}


def test_new_outage_after_a_gap_starts_fresh(r):
    t = time.time() - 86400
    for i, up in enumerate((True, False, False)):
        r.ps._outage_tick(r.settings, r.logger, online=up, now=t + 60 * i)
    now = time.time()
    r.ps._outage_tick(r.settings, r.logger, online=False, now=now)  # down again, a day later
    assert r.ps._outage_now()["start"] == now
    assert r.ps._load_outages() == [{"start": t + 60, "end": t + 180}]


def test_morning_post_counts_buffering_alerts(r):
    held = [{"at": 0, "kind": "outage", "text": "Connection down 02:04 to 02:19 (15m)"},
            {"at": 0, "kind": "event", "text": "Buffering in Dispatcharr: 6 times"},
            {"at": 0, "kind": "event", "text": "Buffering in Dispatcharr: 4 times"},
            {"at": 0, "kind": "cleared", "text": "Back to normal"}]
    embed = r.ps._held_payload(held, r.settings, set(), "embed")["embeds"][0]
    assert embed["title"] == "While quiet hours were on: 3 alerts"
