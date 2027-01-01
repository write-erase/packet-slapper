import logging
import os
import time

import pytest

from conftest import Env, load_plugin

log = logging.getLogger("t")


@pytest.fixture
def ps(tmp_path):
    e = Env(tmp_path)
    m = e.ps
    m._get_redis_client = lambda logger: None
    m.calls = {"probe": 0, "install": []}

    def probe(start, arch):
        m.calls["probe"] += 1
        return m.LATEST

    def install(version, arch, logger):
        m.calls["install"].append(version)
        os.makedirs(m.BIN_DIR, exist_ok=True)
        with open(m.SPEEDTEST_BIN, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(m.SPEEDTEST_BIN, 0o700)
        with open(m.SPEEDTEST_VERSION_FILE, "w") as fh:
            fh.write(version)

    m.LATEST = "1.3.0"
    m._latest_cli_version = probe
    m._install_cli = install
    m._arch_suffix = lambda: "x86_64"
    return m


def installed(ps, version="1.3.0", checked_age=None):
    ps._install_cli(version, "x86_64", log)
    ps.calls["install"].clear()
    if checked_age is not None:
        ps._mark_update_checked()
        ps._cli_update_checked_at = 0.0  # simulate a fresh process: only the shared file counts
        t = time.time() - checked_age
        os.utime(ps.SPEEDTEST_CHECKED_FILE, (t, t))


def test_first_install_downloads_latest(ps):
    ps.LATEST = "1.3.2"
    ps._ensure_speedtest_binary(log)
    assert ps.calls == {"probe": 1, "install": ["1.3.2"]}
    assert os.path.exists(ps.SPEEDTEST_CHECKED_FILE)


def test_recent_check_is_not_repeated_by_another_worker(ps):
    installed(ps, checked_age=3600)
    ps._ensure_speedtest_binary(log)
    assert ps.calls["probe"] == 0


def test_check_is_repeated_after_a_day(ps):
    installed(ps, checked_age=25 * 3600)
    ps.LATEST = "1.3.1"
    ps._ensure_speedtest_binary(log)
    assert ps.calls == {"probe": 1, "install": ["1.3.1"]}


def test_auto_update_off_never_probes(ps):
    installed(ps, checked_age=30 * 24 * 3600)
    ps._ensure_speedtest_binary(log, auto_update=False)
    assert ps.calls == {"probe": 0, "install": []}


def test_auto_update_off_still_installs_a_missing_cli(ps):
    ps._ensure_speedtest_binary(log, auto_update=False)
    assert ps.calls == {"probe": 0, "install": [ps.SPEEDTEST_CLI_BASE_VERSION]}


def test_failed_check_keeps_the_installed_cli_and_backs_off(ps):
    installed(ps, checked_age=25 * 3600)

    def boom(start, arch):
        ps.calls["probe"] += 1
        raise OSError("network down")

    ps._latest_cli_version = boom
    assert ps._ensure_speedtest_binary(log) == ps.SPEEDTEST_BIN
    assert ps._ensure_speedtest_binary(log) == ps.SPEEDTEST_BIN
    assert ps.calls == {"probe": 1, "install": []}


def test_prewarm_only_runs_in_one_worker(tmp_path):
    from conftest import FakeRedis
    m = Env(tmp_path).ps
    r = FakeRedis()
    m._get_redis_client = lambda logger: r
    calls = []
    m._ensure_speedtest_binary = lambda logger, auto_update=True: calls.append(auto_update)
    m._real_prewarm_cli(log, {"cli_auto_update": False})
    m._PROCESS_TOKEN = "other"  # a second worker starting at the same time
    m._real_prewarm_cli(log, {})
    assert calls == [False]


def test_data_dir_takes_over_and_adopts_the_1x_cli(tmp_path):
    """2.x keeps the CLI in Dispatcharr's data directory. A CLI that 1.x installed next to the
    plugin folder is copied over once, so updating doesn't download it again."""
    m = load_plugin()
    legacy = tmp_path / "plugins" / ".packet_slapper" / "bin"
    legacy.mkdir(parents=True)
    (legacy / "speedtest").write_text("#!/bin/sh\n")
    (legacy / "speedtest.version").write_text("1.2.0")
    m._LEGACY_DATA_DIR = str(tmp_path / "plugins" / ".packet_slapper")
    data_dir = tmp_path / "plugins" / "_data" / "packet-slapper"

    m._use_data_dir({"data_dir": str(data_dir)}, logging.getLogger("t"))

    assert m.PLUGIN_DATA_DIR == str(data_dir)
    assert m.SPEEDTEST_BIN == str(data_dir / "bin" / "speedtest")
    assert os.access(m.SPEEDTEST_BIN, os.X_OK)
    assert m._installed_cli_version() == "1.2.0"
    assert (legacy / "speedtest").exists()  # the old copy is left alone


def test_data_dir_without_a_1x_cli_stays_empty_until_first_run(tmp_path):
    m = load_plugin()
    m._LEGACY_DATA_DIR = str(tmp_path / "nothing-here")
    data_dir = tmp_path / "_data" / "packet-slapper"
    m._use_data_dir({"data_dir": str(data_dir)}, logging.getLogger("t"))
    assert m.BIN_DIR == str(data_dir / "bin")
    assert not os.path.exists(m.SPEEDTEST_BIN)


def test_no_data_dir_keeps_the_current_paths(tmp_path):
    m = load_plugin()
    before = m.SPEEDTEST_BIN
    m._use_data_dir({}, logging.getLogger("t"))
    assert m.SPEEDTEST_BIN == before


# --- 1.3.0 is the minimum ---

def test_base_version_is_1_3_0(ps):
    assert ps.SPEEDTEST_CLI_BASE_VERSION == "1.3.0"


def test_old_cli_is_replaced_even_with_auto_update_off(ps):
    installed(ps, version="1.2.0", checked_age=3600)
    ps._ensure_speedtest_binary(log, auto_update=False)
    assert ps.calls == {"probe": 0, "install": ["1.3.0"]}
    assert ps._installed_cli_version() == "1.3.0"


def test_old_cli_is_replaced_without_waiting_for_the_daily_check(ps):
    installed(ps, version="1.2.0", checked_age=3600)
    ps._ensure_speedtest_binary(log)
    assert ps.calls["install"] == ["1.3.0"]


def test_cli_of_unknown_version_is_replaced(ps):
    installed(ps, checked_age=3600)
    os.remove(ps.SPEEDTEST_VERSION_FILE)
    ps._ensure_speedtest_binary(log, auto_update=False)
    assert ps.calls["install"] == ["1.3.0"]


def test_failed_upgrade_keeps_the_old_cli_and_tries_again(ps):
    installed(ps, version="1.2.0", checked_age=3600)

    def broken(version, arch, logger):
        ps.calls["install"].append(version)
        raise RuntimeError("download failed")
    ps._install_cli = broken
    assert ps._ensure_speedtest_binary(log, auto_update=False) == ps.SPEEDTEST_BIN
    assert ps._ensure_speedtest_binary(log, auto_update=False) == ps.SPEEDTEST_BIN
    assert ps.calls["install"] == ["1.3.0", "1.3.0"]  # retried on the next test
    assert ps._installed_cli_version() == "1.2.0"


def test_1_2_0_is_never_downloaded(ps):
    ps.LATEST = "1.3.0"
    ps._ensure_speedtest_binary(log, auto_update=False)
    ps._ensure_speedtest_binary(log)
    assert "1.2.0" not in ps.calls["install"]


def test_newer_release_still_installs_with_auto_update(ps):
    installed(ps, checked_age=25 * 3600)
    ps.LATEST = "1.4.0"
    ps._ensure_speedtest_binary(log)
    assert ps.calls["install"] == ["1.4.0"]


def fake_download(monkeypatch, m, script):
    """Serve a .tgz holding a 'speedtest' shell script in place of Ookla's CDN."""
    import io
    import tarfile
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = script.encode()
        info = tarfile.TarInfo("speedtest")
        info.size, info.mode = len(data), 0o755
        tf.addfile(info, io.BytesIO(data))
    payload = buf.getvalue()

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(m.urllib.request, "urlopen", lambda url, timeout=None: Resp(payload))


def test_every_download_must_start_before_it_replaces_the_old_one(tmp_path, monkeypatch):
    m = Env(tmp_path).ps
    os.makedirs(m.BIN_DIR, exist_ok=True)
    with open(m.SPEEDTEST_BIN, "w") as fh:
        fh.write("#!/bin/sh\necho old\n")
    os.chmod(m.SPEEDTEST_BIN, 0o700)
    with open(m.SPEEDTEST_VERSION_FILE, "w") as fh:
        fh.write("1.2.0")
    fake_download(monkeypatch, m, "#!/bin/sh\nexit 3\n")  # a 1.3.0 that won't start here
    with pytest.raises(RuntimeError, match="startup check"):
        m._install_cli("1.3.0", "x86_64", log)
    assert m._installed_cli_version() == "1.2.0"
    assert "echo old" in open(m.SPEEDTEST_BIN).read()

    fake_download(monkeypatch, m, "#!/bin/sh\necho 'Speedtest by Ookla 1.3.0'\n")
    m._install_cli("1.3.0", "x86_64", log)
    assert m._installed_cli_version() == "1.3.0"
    assert "1.3.0" in open(m.SPEEDTEST_BIN).read()


def test_status_shows_the_cli_version(tmp_path, env):
    e = env()
    os.makedirs(e.ps.BIN_DIR, exist_ok=True)
    with open(e.ps.SPEEDTEST_VERSION_FILE, "w") as fh:
        fh.write("1.3.0")
    assert "Speedtest CLI 1.3.0" in e.status(e.ps.Plugin())
    with open(e.ps.SPEEDTEST_VERSION_FILE, "w") as fh:
        fh.write("1.2.0")
    assert "Speedtest CLI 1.2.0 (updating to 1.3.0)" in e.status(e.ps.Plugin())


def test_status_falls_back_to_the_history_after_a_restart(env):
    e = env()
    e.ps._do_one_run(e.settings, e.logger, manual=True)
    e.redis.delete(e.ps._LAST_RUN_KEY)  # a Dispatcharr restart clears Redis, not the history file
    e.ps._local_last_run.clear()
    status = e.status(e.ps.Plugin())
    assert "No runs yet" not in status
    assert "Last test " in status and "\u2193 912.4 Mbps / \u2191 41.8 Mbps" in status
