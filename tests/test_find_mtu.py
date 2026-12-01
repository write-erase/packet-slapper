"""Find MTU: the largest "don't fragment" ping that gets through."""
import errno
import json

import pytest


def black_hole(limit, lost_every=0):
    """A fake ping: packets up to `limit` bytes get answers; bigger ones vanish.
    lost_every=n also drops every nth ping, like a slightly lossy line."""
    count = [0]

    def ping(target, size, seq):
        count[0] += 1
        if lost_every and count[0] % lost_every == 0:
            return "lost"
        return "ok" if size <= limit else "lost"
    ping.count = count
    return ping


@pytest.mark.parametrize("limit,route", [(1380, 1420), (1400, 1500), (1281, 1400), (1200, 1400)])
def test_finds_the_largest_packet_that_gets_through(env, limit, route):
    e = env()
    assert e.ps._find_mtu("1.1.1.1", route, ping=black_hole(limit)) == limit


def test_configured_mtu_that_works_is_found_at_once(env):
    e = env()
    ping = black_hole(1400)
    assert e.ps._find_mtu("1.1.1.1", 1400, ping=ping) == 1400
    assert ping.count[0] == 1


def test_a_lost_ping_is_retried(env):
    e = env()
    assert e.ps._find_mtu("1.1.1.1", 1420, ping=black_hole(1380, lost_every=3)) == 1380


def test_too_big_from_the_kernel_stops_retrying(env):
    e = env()
    calls = []

    def ping(target, size, seq):
        calls.append(size)
        return "ok" if size <= 1380 else "too_big"
    assert e.ps._find_mtu("1.1.1.1", 1420, ping=ping) == 1380
    assert calls.count(1420) == 1


def test_nothing_gets_through(env):
    e = env()
    assert e.ps._find_mtu("1.1.1.1", 1400, ping=lambda t, s, q: "lost") is None


def test_icmp_checksum(env):
    e = env()
    packet = bytes.fromhex("0800000000010001") + b"abcd"
    checksum = e.ps._icmp_checksum(packet)
    filled = packet[:2] + checksum.to_bytes(2, "big") + packet[4:]
    assert e.ps._icmp_checksum(filled) == 0


@pytest.fixture
def mtu_env(env, monkeypatch):
    e = env()
    monkeypatch.setattr(e.ps, "_route_mtu", lambda target: 1420)
    return e


def run_find_mtu(e):
    progress = []
    ctx = dict(e.ctx, report_progress=lambda p, m=None: progress.append(p))
    out = e.ps.Plugin().run("find_mtu", {}, ctx)
    return out, progress


def test_action_reports_a_too_high_mtu(mtu_env, monkeypatch):
    monkeypatch.setattr(mtu_env.ps, "_ping_df", black_hole(1380))
    out, progress = run_find_mtu(mtu_env)
    assert out["status"] == "partial"
    assert out["message"] == ("⚠ Packets over 1380 bytes are dropped, but this connection's MTU is 1420. "
                              "Set it to 1360, a little below the limit in case the path changes. "
                              "With Gluetun and WireGuard, that's WIREGUARD_MTU=1360.")
    assert out["mtu"] == 1380 and out["suggested"] == 1360
    assert progress[0] == 5 and progress[-1] == 95
    assert "MTU 1420 ⚠ set to 1360 (checked" in mtu_env.status(mtu_env.ps.Plugin())


def test_action_reports_a_good_mtu(mtu_env, monkeypatch):
    monkeypatch.setattr(mtu_env.ps, "_ping_df", black_hole(1500))
    out, _ = run_find_mtu(mtu_env)
    assert out["status"] == "ok"
    assert out["message"].startswith("✅ Largest packet through: 1420 bytes")
    assert "MTU 1420 ✅ (checked" in mtu_env.status(mtu_env.ps.Plugin())
    assert json.loads(mtu_env.redis.get(mtu_env.ps._MTU_KEY))["mtu"] == 1420


def test_action_tries_the_second_target(mtu_env, monkeypatch):
    tried = []

    def ping(target, size, seq):
        tried.append(target)
        return "ok" if target == "8.8.8.8" else "lost"
    monkeypatch.setattr(mtu_env.ps, "_ping_df", ping)
    out, _ = run_find_mtu(mtu_env)
    assert out["status"] == "ok" and out["target"] == "8.8.8.8" and "1.1.1.1" in tried


def test_action_when_pings_get_no_answer(mtu_env, monkeypatch):
    monkeypatch.setattr(mtu_env.ps, "_ping_df", lambda t, s, q: "lost")
    out, _ = run_find_mtu(mtu_env)
    assert out["status"] == "error" and "got no answer" in out["message"]
    assert mtu_env.redis.get(mtu_env.ps._MTU_KEY) is None


def test_action_when_ping_is_not_allowed(mtu_env, monkeypatch):
    def blocked(t, s, q):
        raise mtu_env.ps._PingBlocked()
    monkeypatch.setattr(mtu_env.ps, "_ping_df", blocked)
    out, _ = run_find_mtu(mtu_env)
    assert out["status"] == "error" and "doesn't allow ping" in out["message"]


def test_action_without_a_route(env, monkeypatch):
    e = env()

    def no_route(target):
        raise OSError(errno.ENETUNREACH, "Network is unreachable")
    monkeypatch.setattr(e.ps, "_route_mtu", no_route)
    out, _ = run_find_mtu(e)
    assert out["status"] == "error" and "no route" in out["message"]


def test_find_mtu_is_listed_as_an_async_action(env):
    e = env()
    action = next(a for a in e.ps._MANIFEST["actions"] if a["id"] == "find_mtu")
    assert action["async"] is True


@pytest.mark.parametrize("limit,suggested", [(1380, 1360), (1393, 1370), (1400, 1380), (1295, 1280), (1280, 1280), (1250, 1230)])
def test_suggested_mtu_leaves_a_margin(env, limit, suggested):
    assert env().ps._suggested_mtu(limit) == suggested
