"""The extra fields Packet Slapper publishes for the Dispatcharr Exporter: Room for, active alerts and outages."""
import json
import time


def metrics(e):
    return json.loads(e.redis.get(e.ps._METRICS_KEY))


def test_room_for_and_alerts_are_published(env):
    e = env()
    e.settings.update(prometheus_enabled=True, alert_min_upload_mbps=50, recheck_before_alerting=False)
    e.ps._do_one_run(e.settings, e.logger, manual=True)
    m = metrics(e)
    assert m["result"]["capacity_viewers"] == 4 and m["result"]["capacity_streams"] == 91
    assert m["result"]["via_vpn"] is False and m["result"]["bufferbloat_ms"] == 111.3
    assert m["alerts"] == {"vpn": 0, "download": 0, "upload": 1, "loss": 0, "loaded": 0, "bloat": 0,
                           "usual": 0, "failed": 0}
    assert "capacity" not in m["result"] and "outage" not in m  # outages are off by default


def test_room_for_off(env):
    e = env()
    e.settings.update(prometheus_enabled=True, stream_mbps=0)
    e.ps._do_one_run(e.settings, e.logger, manual=True)
    assert "capacity_viewers" not in metrics(e)["result"]


def test_failed_test_sets_the_failed_alert(env):
    e = env()

    def broken(logger, server_id=None, auto_update=True):
        raise RuntimeError("no route to host")
    e.ps._run_speedtest = broken
    e.settings["prometheus_enabled"] = True
    e.ps._do_one_run(e.settings, e.logger, manual=True)
    m = metrics(e)
    assert m["last_attempt_success"] == 0 and m["alerts"]["failed"] == 1


def test_outages_are_published_live(env, monkeypatch):
    e = env()
    monkeypatch.setattr(e.ps, "_post_to_discord", lambda *a, **k: True)
    e.settings.update(prometheus_enabled=True, watch_outages=True)
    t = time.time()
    for i, up in enumerate((True, False, False)):
        e.ps._outage_tick(e.settings, e.logger, online=up, now=t + 60 * i)
    assert metrics(e)["outage"] == {"active": 1, "since_timestamp_seconds": t + 60, "last_7d": 0,
                                    "last_duration_seconds": None, "last_end_timestamp_seconds": None}
    e.ps._outage_tick(e.settings, e.logger, online=True, now=t + 180)
    assert metrics(e)["outage"] == {"active": 0, "since_timestamp_seconds": None, "last_7d": 1,
                                    "last_duration_seconds": 120, "last_end_timestamp_seconds": t + 180}
    e.ps._do_one_run(e.settings, e.logger, manual=True)  # a test keeps them
    assert metrics(e)["outage"]["last_7d"] == 1


def test_nothing_published_without_prometheus(env, monkeypatch):
    e = env()
    monkeypatch.setattr(e.ps, "_post_to_discord", lambda *a, **k: True)
    e.settings["watch_outages"] = True
    t = time.time()
    for i, up in enumerate((True, False, False)):
        e.ps._outage_tick(e.settings, e.logger, online=up, now=t + 60 * i)
    assert e.redis.get(e.ps._METRICS_KEY) is None
