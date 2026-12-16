"""Weekly summary, when is it slow, the trend in Status, and Reset usual numbers."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import FAKE_RESULT

UTC = timezone.utc
HOOK = "https://discord.example/webhook"
# A Monday at 09:05 UTC; the week being summarised starts the Monday before.
MONDAY = datetime(2026, 12, 14, 9, 5, tzinfo=UTC)
LAST_WEEK = datetime(2026, 12, 7, tzinfo=UTC)


def entry(when, down=900.0, up=38.0, ping=13.0, loss=0.0, **extra):
    return dict({"at": when.timestamp(), "ok": True, "down": down, "up": up, "ping": ping, "loss": loss}, **extra)


def at(day, hour):
    return LAST_WEEK + timedelta(days=day, hours=hour)


@pytest.fixture
def w(env, monkeypatch):
    e = env()
    posts = []
    monkeypatch.setattr(e.ps, "_post_to_discord", lambda url, payload, logger: posts.append(payload) or True)
    e.settings.update(discord_webhook_url=HOOK, weekly_summary=True, display_timezone="UTC")
    e.posts = posts

    def save(entries):
        path = e.ps._history_path()
        with open(path, "w") as fh:
            json.dump(entries, fh)
    e.save = save
    return e


# --- When is it slow? ---

def evening_slow_history():
    entries = []
    for day in range(7):
        for hour in (2, 8, 14):
            entries.append(entry(at(day, hour), up=36.0))
        entries.append(entry(at(day, 20), up=19.0))
    return entries


def test_slow_time_of_day_is_found(w):
    found = w.ps._slow_times(evening_slow_history(), UTC, LAST_WEEK.timestamp(), MONDAY.timestamp())
    assert len(found) == 1 and found[0]["key"] == "up"
    assert w.ps._fmt_slow(found[0]) == ("↑ Upload is slowest in the evening (6 PM to midnight): "
                                         "19 Mbps, against 36 Mbps overnight")


def test_no_time_of_day_stands_out(w):
    entries = [entry(at(day, hour)) for day in range(7) for hour in (2, 8, 14, 20)]
    assert w.ps._slow_times(entries, UTC, LAST_WEEK.timestamp(), MONDAY.timestamp()) == []


def test_slow_times_need_enough_tests(w):
    entries = [entry(at(0, 2)), entry(at(0, 20), up=5.0)]
    assert w.ps._slow_times(entries, UTC, LAST_WEEK.timestamp(), MONDAY.timestamp()) is None


def test_slow_times_use_your_timezone(w):
    # 02:00 UTC is 20:00 the evening before in Chicago.
    chicago = w.ps._tz({"display_timezone": "America/Chicago"})
    assert w.ps._day_part(at(0, 2).timestamp(), chicago)[1] == "in the evening"


# --- Trend in Status ---

def test_sparkline_scales_from_zero():
    from conftest import load_plugin
    ps = load_plugin()
    assert ps._sparkline([40, 40, 20, 40]) == "██▅█"
    assert ps._sparkline([0, 0]) == ""


def test_trend_needs_four_good_tests(w):
    assert w.ps._trend_text([entry(at(0, h)) for h in range(3)]) is None
    text = w.ps._trend_text([entry(at(0, h), up=38.0 if h != 2 else 19.0) for h in range(5)])
    assert text == "Last 5 tests ↓ █████ ↑ ██▅██"


def test_status_shows_trend_slowest_time_and_next_summary(w):
    now = datetime.now(UTC)
    entries = []
    for day in range(1, 7):
        base = (now - timedelta(days=day)).replace(minute=0, second=0, microsecond=0)
        for hour in (2, 8, 14):
            entries.append(entry(base.replace(hour=hour), up=36.0))
        entries.append(entry(base.replace(hour=20), up=19.0))
    w.save(entries)
    status = w.status(w.ps.Plugin())
    assert "Last 24 tests ↓ " in status
    assert "Upload is slowest in the evening (6 PM to midnight): 19 Mbps, against 36 Mbps overnight" in status
    assert "Weekly summary Mon " in status and " 09:00" in status


# --- Weekly summary ---

def full_week():
    entries = evening_slow_history()
    entries.append({"at": at(1, 21).timestamp(), "skipped": True})
    entries.append({"at": at(2, 3).timestamp(), "ok": False})
    entries.append(entry(at(3, 4), up=15.0, alerts=["⬆<30"]))
    entries += [entry(at(day - 7, 12), down=910.0, up=40.0, ping=12.0) for day in range(7)]  # the week before
    return entries


def test_weekly_summary_numbers(w):
    s = w.ps._weekly_summary(full_week(), UTC, LAST_WEEK)
    t = s["this"]
    assert t["tests"] == 29 and t["skipped"] == 1 and t["failed"] == 1
    assert t["alert_tests"] == 1 and t["alert_names"] == [("⬆<30", 1)]  # saved by an earlier version
    assert t["up"]["low"] == 15.0 and t["up"]["high"] == 36.0
    assert s["start_label"] == "Mon Dec 7" and s["end_label"] == "Sun Dec 13"
    assert s["change"]["down"] == -1 and s["change"]["ping"] == pytest.approx(1.0)


def test_weekly_post_looks_like_the_result_card(w):
    w.save(full_week())
    w.settings.update(plan_download_mbps=1000, plan_upload_mbps=35)
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp()) is True
    e = w.posts[0]["embeds"][0]
    assert e["title"] == "Weekly summary" and e["description"] == "Mon Dec 7 to Sun Dec 13"
    names = [f["name"].replace(" ", " ") for f in e["fields"]]
    assert names == ["↓ Download", "↑ Upload", "◷ Ping", "⊘ Packet loss", "≡ Tests", "◎ Alerts",
                     "▤ Compared with the week before", "⊞ Room for",
                     "⊙ When it's slowest"]
    download = e["fields"][0]["value"].split("\n")
    assert download[0].startswith("avg ") and download[1].startswith("low ") and download[3].endswith("% of plan")
    assert e["fields"][4]["value"] == "29 run\n1 skipped · 1 failed\n​"
    assert e["fields"][5]["value"] == "1 test\nupload below 30 Mbps ×1\n\u200b"
    assert e["fields"][6]["value"].startswith("↓ −1% · ↑ ")
    assert "evening (6 PM to midnight)" in e["fields"][8]["value"]
    assert e["footer"]["text"] == "Week of Dec 7"


def test_weekly_posts_once_per_week(w):
    w.save(full_week())
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp()) is True
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp() + 600) is False
    w.redis.d.clear()  # a restart: the marker in the data folder still stops a second post
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp() + 1200) is False
    assert len(w.posts) == 1


def test_weekly_waits_until_monday_nine(w):
    w.save(full_week())
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=(MONDAY - timedelta(minutes=10)).timestamp()) is False
    assert w.posts == []


def test_weekly_is_off_by_default_and_needs_a_webhook(w):
    w.save(full_week())
    for settings in ({**w.settings, "weekly_summary": False}, {**w.settings, "discord_webhook_url": ""}):
        assert w.ps._weekly_tick(settings, w.logger, w.redis, now=MONDAY.timestamp()) is False
    assert w.posts == []
    field = next(f for f in w.ps._MANIFEST["fields"] if f["id"] == "weekly_summary")
    assert field["default"] is False


def test_failed_weekly_post_is_retried_after_an_hour(w, monkeypatch):
    w.save(full_week())
    monkeypatch.setattr(w.ps, "_post_to_discord", lambda url, payload, logger: False)
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp()) is False
    monkeypatch.setattr(w.ps, "_post_to_discord", lambda url, payload, logger: w.posts.append(payload) or True)
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp() + 60) is False  # throttled
    w.redis.delete(w.ps._WEEKLY_TRY_KEY)  # the hour has passed
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp() + 3700) is True


def test_week_with_no_tests(w):
    w.save([])
    assert w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp()) is True
    assert w.posts[0]["embeds"][0]["description"] == "Mon Dec 7 to Sun Dec 13\nNo tests ran last week."


def test_plain_weekly_summary(w):
    w.save(full_week())
    w.settings["discord_style"] = "plain"
    w.ps._weekly_tick(w.settings, w.logger, w.redis, now=MONDAY.timestamp())
    post = w.posts[0]
    assert post.startswith("**Weekly summary** (Mon Dec 7 to Sun Dec 13)")
    assert "> Tests: 29 run (1 skipped · 1 failed)" in post and len(post) <= 2000


def test_next_weekly_time(w):
    due = w.ps._next_weekly(w.settings, now=(MONDAY - timedelta(hours=1)).timestamp())
    assert due.isoformat().startswith("2026-12-14T09:00")
    due = w.ps._next_weekly(w.settings, now=MONDAY.timestamp())
    assert due.isoformat().startswith("2026-12-21T09:00")


# --- History: skips and alerts ---

def test_skips_and_alerts_are_saved_and_skips_are_not_failures(w):
    w.ps._run_speedtest = lambda logger, server_id=None, auto_update=True: dict(FAKE_RESULT)
    w.redis.sadd("live:channel:abc:clients", "client-1")
    w.settings["skip_if_streaming"] = True
    assert w.ps._do_one_run(w.settings, w.logger, manual=False)["status"] == "skipped"
    w.redis.d.clear()
    w.settings.update(alert_min_upload_mbps=100, recheck_before_alerting=False)
    w.ps._do_one_run(w.settings, w.logger, manual=True)
    history = w.ps._load_history()
    assert history[0].get("skipped") is True and history[1]["alerts"] == ["↑<100"]
    for _ in range(5):
        w.ps._add_to_history(entry(datetime.now(UTC)), w.logger)
    usual = w.ps._usual(w.ps._load_history())
    assert usual["failed"] == 0


# --- Reset usual numbers ---

def test_reset_usual_numbers(w):
    w.save(full_week())
    out = w.ps.Plugin().run("reset_history", {}, w.ctx)
    assert out["status"] == "ok" and "start again after 5 new tests" in out["message"]
    assert w.ps._load_history() == []
    action = next(a for a in w.ps._MANIFEST["actions"] if a["id"] == "reset_history")
    assert action["button_color"] == "red" and action["confirm"]["title"] == "Reset usual numbers?"


@pytest.mark.parametrize("short,words", [("⬇<500", "download below 500 Mbps"), ("⬆<30", "upload below 30 Mbps"),
                                         ("Loss>1%", "packet loss above 1%"), ("Loaded>100ms", "loaded ping above 100 ms"),
                                         ("Bloat C", "bufferbloat grade C"), ("VPN off", "VPN off")])
def test_alert_names_are_spelled_out(w, short, words):
    assert w.ps._readable_alert(short) == words
