"""
Packet Slapper: a speedtest plugin for Dispatcharr.

Runs scheduled or on-demand Ookla Speedtests through your Dispatcharr instance.

The 2.x line uses the plugin features added in Dispatcharr 0.34: the schedule runs as a
persistent service in one process Dispatcharr picks (on_leader_acquired), Run speedtest now
is an async action with progress and run history, and files live in the plugin's own data
directory. 1.3.0 is the last release for Dispatcharr older than 0.34.
"""

import errno
import hashlib
import ipaddress
import json
import shutil
import socket
import struct
import logging
import os
import platform
import re
import subprocess
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# The folder Dispatcharr installed this plugin into, wherever its plugins directory is
# (it can be moved with DISPATCHARR_PLUGINS_DIR, so it's never hardcoded here).
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
# Where 1.x kept the Speedtest CLI: next to the plugin folder, so updates didn't delete it.
# 2.x uses the data directory Dispatcharr gives each plugin (see _use_data_dir) and copies
# a CLI from here the first time, so updating from 1.x doesn't download it again.
_LEGACY_DATA_DIR = os.path.join(os.path.dirname(PLUGIN_DIR), ".packet_slapper")
# Until Dispatcharr hands over its data directory (in run() and on_leader_acquired), these
# point at the 1.x location. _use_data_dir() repoints all of them at once.
PLUGIN_DATA_DIR = _LEGACY_DATA_DIR
BIN_DIR = os.path.join(PLUGIN_DATA_DIR, "bin")
SPEEDTEST_BIN = os.path.join(BIN_DIR, "speedtest")
SPEEDTEST_VERSION_FILE = os.path.join(BIN_DIR, "speedtest.version")
SPEEDTEST_CHECKED_FILE = os.path.join(BIN_DIR, "speedtest.checked")  # mtime = last update check
# Known-good CLI version, used for a first install and as the floor when looking for
# newer releases. Newer releases are picked up automatically (see _ensure_speedtest_binary),
# so this never needs bumping.
SPEEDTEST_CLI_BASE_VERSION = "1.3.0"  # also the minimum: 1.3.0 replaced 2022's 1.2.0 and its old libraries
_CLI_URL = "https://install.speedtest.net/app/cli/ookla-speedtest-{version}-linux-{arch}.tgz"
_UPDATE_CHECK_INTERVAL = 24 * 3600  # look for a newer CLI at most once a day (shared by all workers)
_CLI_CHECK_LOCK_KEY = "packet_slapper:cli_check"  # lets one worker do the startup install/check
_cli_update_checked_at = 0.0  # in-process backstop if the marker file can't be written
_install_lock = threading.Lock()
_DEFAULT_TIMEZONE = "UTC"
SPEEDTEST_TIMEOUT = 90  # seconds

# Module-level so state survives across Plugin instances (Dispatcharr may
# re-instantiate the class between calls to run()).
_active_scheduler = None  # this process's _Scheduler while it holds the schedule
_local_last_run = {}    # fallback if Redis is unavailable
_local_last_skip = {}   # same, for the skip streak
_local_alert_state = {}  # same, for active alerts
_local_vpn_seen = {}     # same, for VPN check "Auto"
_local_current_run = {}  # same, for the test in progress
_local_last_exit_ip = {}  # same, for the last exit IP
_local_recheck = {}      # same, for a pending recheck
_local_mtu = {}          # same, for the last Find MTU result
_history_lock = threading.Lock()

_PROCESS_TOKEN = uuid.uuid4().hex[:8]
_run_lock = threading.Lock()
_DEFAULT_INTERVAL_MINUTES = 60

# The schedule runs as this plugin's persistent service: Dispatcharr picks one process
# (on_leader_acquired) and runs _Scheduler.serve on a thread it owns. The service re-reads
# the saved settings every few seconds, since Dispatcharr has no "setting saved" hook.
# Redis holds the schedule's state, so Status works in any process and a new leader
# picks up where the last one stopped.
# Only the scheduler holding this lock schedules tests. Dispatcharr's leader election
# should already allow just one, but its lease isn't a strict lock (and without Redis every
# process leads), so a second scheduler stands by instead of running its own schedule.
_LEADER_KEY = "packet_slapper:scheduler:leader"
_STATE_KEY = "packet_slapper:scheduler:state"
_LAST_RUN_KEY = "packet_slapper:last_run"
_LAST_SKIP_KEY = "packet_slapper:last_skip"   # current streak of runs skipped because someone was watching
_RUNNING_KEY = "packet_slapper:running"   # guards against two speedtests at once
_CURRENT_RUN_KEY = "packet_slapper:current_run"  # {"manual", "at"} while a test runs, for Status
# Latest result for Prometheus, read by the Dispatcharr Exporter plugin. No TTL, so the
# last value survives restarts; the exporter turns the timestamps into staleness alerts.
_METRICS_KEY = "packet_slapper:prometheus:latest"
_METRICS_ATTEMPTS = 3
# Which alerts are currently active, so alerts-only mode posts once when a problem starts
# or changes and once when it clears, instead of every run. No TTL: survives restarts.
_ALERT_STATE_KEY = "packet_slapper:alerts"
# Set once a test has gone through a VPN tunnel: VPN check "Auto" alerts from then on.
_VPN_SEEN_KEY = "packet_slapper:vpn_seen"
# When the last "buffering keeps happening" alert went out, so it posts at most once an hour.
_BUFFERING_ALERT_KEY = "packet_slapper:buffering_alert"
_BUFFERING_WINDOW = 3600        # "the last hour"
_BUFFERING_CHECK_SECONDS = 60   # how often the scheduler service checks for the alert
_BUFFERING_MAX_EVENTS = 1000    # cap on events read per check
# The exit IP of the last successful test, so a change (a new VPN server) can be pointed out.
_LAST_EXIT_IP_KEY = "packet_slapper:last_exit_ip"
_LAST_EXIT_IP_FILE = "last_exit_ip"  # same, in the data folder: survives a Dispatcharr restart
# Dispatcharr's own internet traffic, read from the live proxy's counters in Redis before and
# after a test: what it pulled from providers (per channel), and what it sent to viewers
# outside your network (per client). Viewers on your own network don't use your internet
# upload, so they aren't counted. (pattern, bytes field, client IP field)
_PROVIDER_COUNTERS = (("live:channel:*:metadata", "total_bytes", None),)
_VIEWER_COUNTERS = (("live:channel:*:clients:*", "bytes_sent", "ip_address"),
                    ("vod_persistent_connection:*", "bytes_sent", "client_ip"))
_TRAFFIC_MIN_MBPS = 0.1   # below this it isn't worth mentioning
# Find MTU: the largest packet that gets through, found with "don't fragment" pings.
_MTU_KEY = "packet_slapper:mtu"   # the last Find MTU result, for Status
_MTU_TARGETS = ("1.1.1.1", "8.8.8.8")
_MTU_FLOOR = 1200        # smallest size searched; real paths are far above this
_MTU_TRIES = 3           # pings per size, so one lost ping doesn't count as "too big"
_MTU_TIMEOUT = 1.0       # seconds to wait for each reply
_IP_ICMP_HEADERS = 28    # IPv4 (20) + ICMP (8) bytes on top of the ping's payload
_MTU_MARGIN = 20         # the suggested MTU stays this far below the measured limit,
_MTU_MIN_SUGGESTED = 1280  # rounded down to tens; not below 1280 (IPv6's minimum) when that fits
# Linux socket options (Python doesn't always name them).
_IP_MTU_DISCOVER = getattr(socket, "IP_MTU_DISCOVER", 10)
_IP_PMTUDISC_DO = getattr(socket, "IP_PMTUDISC_DO", 2)
_IP_MTU = getattr(socket, "IP_MTU", 14)
# Recent results, so each test can be compared with your usual numbers. Kept in the data
# folder (not Redis) so a restart doesn't wipe them.
_HISTORY_FILE = "history.json"
_HISTORY_KEEP = 15 * 86400      # long enough for last week's summary and the week before it
_HISTORY_MAX = 5000             # 15 days at one test every 5 minutes
_USUAL_WINDOW = 7 * 86400       # "usual" = the median of good tests from the last 7 days
_USUAL_MIN_TESTS = 5            # fewer than this and there's no "usual" yet
_USUAL_SPEED_SHARE = 0.6        # download/upload below 60% of usual is unusual
_USUAL_PING_FACTOR = 2.0        # ping above 2x usual ...
_USUAL_PING_MARGIN = 30.0       # ... and at least 30 ms above it is unusual
_USUAL_LOSS_MARGIN = 2.0        # loss 2 points above usual is unusual
# A scheduled test that trips a new alert is tested again before the alert goes out.
_RECHECK_KEY = "packet_slapper:recheck"
_RECHECK_DELAY = 300
_RECHECK_TTL = 3600
# Alerts a recheck may hold back. A VPN leak and a failed test are reported at once.
_RECHECKABLE = ("download", "upload", "loss", "loaded", "bloat", "usual")
_LEADER_TTL = 240       # seconds; longer than the slowest speedtest, and renewed during one
_STATE_TTL = 300
_RUN_TTL = 240
_TICK_SECONDS = 5
_KEEPALIVE_SECONDS = 30   # how often leases are renewed while a speedtest is running
_BUSY_RETRY_SECONDS = 60  # retry delay when a scheduled run finds another test in progress
_SKIP_RETRY_SECONDS = 1800  # retry delay after a run is skipped because someone was watching
_SKIP_HINT_AFTER = 3    # skips in a row before Status suggests checking what is being detected
_STARTUP_DELAY = 10     # let Dispatcharr finish starting before the first settings read
_DB_WARN_AFTER_SECONDS = 60  # settings reads failing this long get a warning in the log


def _user_agent():
    return f"Mozilla/5.0 (PacketSlapper/{_MANIFEST.get('version', '1')})"


def _arch_suffix():
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    if machine.startswith("armv7") or machine == "armhf":
        return "armhf"
    if machine in ("i386", "i686"):
        return "i386"
    raise RuntimeError(f"Unsupported architecture for the Speedtest CLI: {machine}")


def _installed_cli_version():
    try:
        with open(SPEEDTEST_VERSION_FILE) as fh:
            return fh.read().strip()
    except OSError:
        return None


def _use_data_dir(context, logger):
    """Keep the CLI in the data directory Dispatcharr gives this plugin (context["data_dir"]).

    It survives plugin updates, and writing there needs no extra permission. On the first
    switch, a CLI that 1.x installed next to the plugin folder is copied over.
    """
    global PLUGIN_DATA_DIR, BIN_DIR, SPEEDTEST_BIN, SPEEDTEST_VERSION_FILE, SPEEDTEST_CHECKED_FILE
    data_dir = str((context or {}).get("data_dir") or "")
    if not data_dir or os.path.abspath(data_dir) == os.path.abspath(PLUGIN_DATA_DIR):
        return
    with _install_lock:
        PLUGIN_DATA_DIR = data_dir
        BIN_DIR = os.path.join(data_dir, "bin")
        SPEEDTEST_BIN = os.path.join(BIN_DIR, "speedtest")
        SPEEDTEST_VERSION_FILE = os.path.join(BIN_DIR, "speedtest.version")
        SPEEDTEST_CHECKED_FILE = os.path.join(BIN_DIR, "speedtest.checked")
        _adopt_legacy_cli(logger)


def _adopt_legacy_cli(logger):
    """Copy the CLI that 1.x installed (plugins/.packet_slapper/bin) into the data directory."""
    legacy_bin_dir = os.path.join(_LEGACY_DATA_DIR, "bin")
    legacy_bin = os.path.join(legacy_bin_dir, "speedtest")
    if os.path.abspath(legacy_bin_dir) == os.path.abspath(BIN_DIR):
        return
    if os.path.isfile(SPEEDTEST_BIN) or not os.path.isfile(legacy_bin):
        return
    staged = f"{SPEEDTEST_BIN}.new.{os.getpid()}"
    try:
        os.makedirs(BIN_DIR, exist_ok=True)
        with open(legacy_bin, "rb") as src, open(staged, "wb") as out:
            shutil.copyfileobj(src, out)
        os.chmod(staged, 0o700)
        os.replace(staged, SPEEDTEST_BIN)
        try:
            with open(os.path.join(legacy_bin_dir, "speedtest.version")) as fh:
                version = fh.read().strip()
        except OSError:
            version = ""
        if version:
            with open(SPEEDTEST_VERSION_FILE, "w") as fh:
                fh.write(version)
        logger.info(f"Packet Slapper: moved the Speedtest CLI into {BIN_DIR}")
    except OSError as exc:
        try:
            os.remove(staged)
        except OSError:
            pass
        logger.warning(f"Packet Slapper: could not copy the old Speedtest CLI ({exc}); it will be downloaded again")


def _version_tuple(version):
    try:
        return tuple(int(x) for x in str(version).strip().split("."))
    except ValueError:
        return None


def _next_versions(version):
    """The releases that could directly follow this one: next patch, minor and major."""
    parts = _version_tuple(version)
    if not parts:
        return []
    parts = (list(parts) + [0, 0, 0])[:3]
    major, minor, patch = parts
    return [f"{major}.{minor}.{patch + 1}", f"{major}.{minor + 1}.0", f"{major + 1}.0.0"]


def _cli_exists(version, arch):
    """True if Ookla's CDN has this CLI release (HEAD request, nothing is downloaded)."""
    req = urllib.request.Request(
        _CLI_URL.format(version=version, arch=arch),
        headers={"User-Agent": _user_agent()},
        method="HEAD",
    )
    try:
        with urllib.request.urlopen(req, timeout=15):  # noqa: S310 - fixed Ookla CDN URL
            return True
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):  # the CDN answers 403 or 404 for releases that don't exist
            return False
        raise


def _latest_cli_version(start, arch):
    """Newest release at or above `start`, found by probing the CDN for the next version numbers."""
    latest = start
    for _ in range(20):  # safety cap
        found = [v for v in _next_versions(latest) if _cli_exists(v, arch)]
        if not found:
            break
        latest = found[0]
    return latest


def _install_cli(version, arch, logger):
    """Download one CLI release and swap it in. Raises RuntimeError if anything goes wrong,
    leaving any previously installed binary untouched."""
    os.makedirs(BIN_DIR, exist_ok=True)
    url = _CLI_URL.format(version=version, arch=arch)
    logger.info(f"Packet Slapper: downloading Ookla CLI from {url}")

    staged = f"{SPEEDTEST_BIN}.new.{os.getpid()}"  # per process, so two workers can't collide
    try:
        # The temporary download sits inside the data directory too, so every file this
        # plugin writes stays where Dispatcharr allows it without the filesystem_write permission.
        with tempfile.TemporaryDirectory(dir=BIN_DIR) as tmp:
            tgz_path = os.path.join(tmp, "speedtest.tgz")
            with urllib.request.urlopen(url, timeout=60) as resp, open(tgz_path, "wb") as out:  # noqa: S310 - fixed Ookla CDN URL
                shutil.copyfileobj(resp, out)
            with open(tgz_path, "rb") as fh:
                digest = hashlib.sha256(fh.read()).hexdigest()
            # Read the one member we need straight out of the archive instead of
            # extracting to disk, so nothing in the tarball can pick its own path.
            # It lands in the bin dir under a temp name and is swapped in below,
            # so an interrupted install never leaves a half-written executable.
            with tarfile.open(tgz_path) as tf:
                member = tf.getmember("speedtest")
                if not member.isfile():
                    raise RuntimeError("'speedtest' in the archive is not a regular file")
                src = tf.extractfile(member)
                if src is None:
                    raise RuntimeError("could not read 'speedtest' from the archive")
                try:
                    os.remove(staged)  # clear any leftover from an interrupted install
                except OSError:
                    pass
                with src, open(staged, "xb") as out:
                    shutil.copyfileobj(src, out)
                # Owner-only: only the user Dispatcharr runs as needs to execute it.
                os.chmod(staged, 0o700)
        # Make sure it starts on this system before it replaces the working one. If it
        # doesn't, the old binary stays in place.
        try:
            check = subprocess.run([staged, "--version"], capture_output=True, text=True, timeout=20, env=_cli_env())
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"the new CLI would not start ({exc})") from exc
        if check.returncode != 0:
            raise RuntimeError(f"the new CLI failed its startup check (exit code {check.returncode})")
        os.replace(staged, SPEEDTEST_BIN)
        version_tmp = f"{SPEEDTEST_VERSION_FILE}.new.{os.getpid()}"
        with open(version_tmp, "w") as fh:
            fh.write(version)
        os.replace(version_tmp, SPEEDTEST_VERSION_FILE)
    except Exception as exc:
        try:
            os.remove(staged)
        except OSError:
            pass
        hint = "" if isinstance(exc, RuntimeError) else " Check that Dispatcharr can reach install.speedtest.net."
        raise RuntimeError(f"Could not install the Speedtest CLI {version} ({exc}).{hint}") from exc
    logger.info(f"Packet Slapper: installed Ookla CLI {version} (download sha256 {digest})")


def _update_check_due():
    if _cli_update_checked_at and time.time() - _cli_update_checked_at < _UPDATE_CHECK_INTERVAL:
        return False
    try:
        return time.time() - os.path.getmtime(SPEEDTEST_CHECKED_FILE) >= _UPDATE_CHECK_INTERVAL
    except OSError:
        return True


def _mark_update_checked():
    global _cli_update_checked_at
    _cli_update_checked_at = time.time()
    try:
        os.makedirs(BIN_DIR, exist_ok=True)
        tmp = f"{SPEEDTEST_CHECKED_FILE}.new.{os.getpid()}"
        with open(tmp, "w") as fh:
            fh.write(str(int(_cli_update_checked_at)))
        os.replace(tmp, SPEEDTEST_CHECKED_FILE)
    except OSError:
        pass


def _cli_outdated(installed):
    """True when the installed CLI is older than SPEEDTEST_CLI_BASE_VERSION, or its version is unknown."""
    have = _version_tuple(installed) if installed else None
    return not have or have < _version_tuple(SPEEDTEST_CLI_BASE_VERSION)


def _ensure_speedtest_binary(logger, auto_update=True):
    """Make sure the Ookla CLI is installed and, if auto_update is on, at most once a day
    upgrade it to the newest release.

    The newest release is found by probing Ookla's CDN, so a new CLI is picked up with no
    change to the plugin. If the check, the download or the new CLI's startup test fails,
    the binary that's already installed keeps being used. With auto_update off, the CLI is
    only downloaded if it's missing, and always as SPEEDTEST_CLI_BASE_VERSION.
    """
    with _install_lock:  # a background pre-install and a Run Now click mustn't both install
        installed = _installed_cli_version()
        have_binary = os.path.isfile(SPEEDTEST_BIN) and os.access(SPEEDTEST_BIN, os.X_OK)
        # Older than the minimum (or of unknown version): replaced whatever auto_update says.
        outdated = _cli_outdated(installed)
        if have_binary and not outdated and (not auto_update or not _update_check_due()):
            return SPEEDTEST_BIN

        arch = _arch_suffix()
        floor = SPEEDTEST_CLI_BASE_VERSION
        if have_binary and installed and (_version_tuple(installed) or ()) > (_version_tuple(floor) or ()):
            floor = installed

        target = None
        if auto_update:
            try:
                target = _latest_cli_version(floor, arch)
            except Exception as exc:
                logger.warning(f"Packet Slapper: could not check for a newer Speedtest CLI ({exc})")
            _mark_update_checked()  # also on failure: don't hammer the CDN while it's unreachable

        if have_binary and not outdated and (target is None or target == installed):
            return SPEEDTEST_BIN

        attempts = [v for v in (target, floor if (not have_binary or outdated) else None) if v] or [floor]
        last_error = None
        for version in dict.fromkeys(attempts):  # de-duplicated, in order
            try:
                _install_cli(version, arch, logger)
                return SPEEDTEST_BIN
            except RuntimeError as exc:
                last_error = exc
                logger.warning(f"Packet Slapper: {exc}")
        if have_binary:
            if outdated:
                logger.warning(f"Packet Slapper: couldn't update the Speedtest CLI {installed or '(unknown version)'} "
                               f"to {SPEEDTEST_CLI_BASE_VERSION}; using it for now and trying again on the next test")
            else:
                logger.warning(f"Packet Slapper: keeping the installed Speedtest CLI ({installed or 'unknown version'})")
            return SPEEDTEST_BIN
        raise last_error


def _auto_update(settings):
    return bool(settings.get("cli_auto_update", True))


def _prewarm_cli(logger, settings):
    """Install (or update-check) the CLI in the background when the watcher starts, so the
    first Run Now after a restart doesn't hold the web worker through a download.

    A short Redis lock lets just one worker do it; the others find it done on their first run.
    """
    client = _get_redis_client(logger)
    if client is not None:
        try:
            if not client.set(_CLI_CHECK_LOCK_KEY, _instance_id(), nx=True, ex=600):
                return
        except Exception:
            pass
    try:
        _ensure_speedtest_binary(logger, _auto_update(settings))
    except Exception as exc:
        logger.warning(f"Packet Slapper: could not pre-install the Speedtest CLI ({exc}); will retry on the first run")


_CLI_ENV_KEEP = (
    "PATH", "HOME", "LANG", "LANGUAGE", "TZ", "TMPDIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR",
)
_DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


def _cli_env():
    """Only what the CLI needs: the search path, home, language and timezone, and any proxy or
    certificate settings. Dispatcharr's other variables (database password, secret key and the
    like) stay out of a third-party program. The CLI keeps its config under $HOME; it falls
    back to our data dir if HOME isn't writable."""
    env = {k: v for k, v in os.environ.items() if k in _CLI_ENV_KEEP or k.startswith("LC_")}
    env.setdefault("PATH", _DEFAULT_PATH)
    home = env.get("HOME") or os.path.expanduser("~")
    if not (home and os.path.isdir(home) and os.access(home, os.W_OK)):
        home = PLUGIN_DATA_DIR
    env["HOME"] = home
    return env


def _parse_cli_json(stdout):
    """All JSON objects the CLI printed (it can emit several lines, e.g. a log line then a result)."""
    objects = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            objects.append(obj)
    if not objects:
        try:
            whole = json.loads(stdout or "")
            if isinstance(whole, dict):
                objects.append(whole)
        except ValueError:
            pass
    return objects


def _pick_result(objects):
    """Return (result, error_message); at most one is not None."""
    for obj in reversed(objects):
        if obj.get("type") == "result" or ("download" in obj and "upload" in obj):
            return obj, None
    for obj in reversed(objects):
        if obj.get("type") == "error" or obj.get("level") == "error":
            return None, str(obj.get("message") or "Unknown speedtest error")
    return None, None


def _run_speedtest(logger, server_id=None, auto_update=True):
    """Run the CLI and return the parsed result, or raise with a readable message.

    server_id: optional Ookla server ID to pin. None/blank = let the CLI auto-pick.
    """
    binary = _ensure_speedtest_binary(logger, auto_update)
    cmd = [binary, "--accept-license", "--accept-gdpr", "--format=json"]
    if server_id:
        cmd.append(f"--server-id={server_id}")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=SPEEDTEST_TIMEOUT, env=_cli_env())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Speedtest timed out after {SPEEDTEST_TIMEOUT} seconds (is the VPN connection up?)") from None
    except OSError as exc:
        raise RuntimeError(f"Could not run the Speedtest CLI ({exc}). Delete {BIN_DIR} to force a fresh download.") from exc

    result, error = _pick_result(_parse_cli_json(proc.stdout))
    if result is None:
        if error:
            raise RuntimeError(error)
        detail = (proc.stderr or proc.stdout or "").strip()[:200] or f"exit code {proc.returncode}"
        raise RuntimeError(f"Speedtest returned no results ({detail})")
    return result


_SERVER_LIST_TIMEOUT = 30  # seconds
_POPUP_SERVERS = 3          # the popup doesn't grow, so only the nearest few go there


def _list_servers(logger, auto_update=True):
    """The Ookla servers nearest to Dispatcharr's connection, nearest first.

    Uses the same network path as a speedtest, so through a VPN this lists servers near
    the VPN exit, which are the ones a test would actually pick. Uses no real bandwidth.
    """
    binary = _ensure_speedtest_binary(logger, auto_update)
    cmd = [binary, "--accept-license", "--accept-gdpr", "--servers", "--format=json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=_SERVER_LIST_TIMEOUT, env=_cli_env())
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Listing servers timed out after {_SERVER_LIST_TIMEOUT} seconds (is the VPN connection up?)") from None
    except OSError as exc:
        raise RuntimeError(f"Could not run the Speedtest CLI ({exc}).") from exc

    objects = _parse_cli_json(proc.stdout)
    for obj in reversed(objects):
        servers = obj.get("servers")
        if isinstance(servers, list):
            return [srv for srv in servers if isinstance(srv, dict) and srv.get("id") is not None]
    _, error = _pick_result(objects)
    detail = error or (proc.stderr or proc.stdout or "").strip()[:200] or f"exit code {proc.returncode}"
    raise RuntimeError(f"Could not list servers ({detail})")


def _server_label(srv):
    name = str(srv.get("name") or "Unknown").strip()
    location = str(srv.get("location") or "").strip()
    return f"{name}, {location}" if location else name


_MD_SPECIAL = "\\*_~`|[]#"  # < and @ are left alone: allowed_mentions stops any ping
_DISCORD_TEXT_KEYS = ("server_name", "server_location", "server_country", "server_host", "isp",
                      "interface_name", "buffering")


def _md(text):
    """Text from outside Packet Slapper (provider channel names, Ookla's server and ISP names,
    error messages) made safe for Discord: Markdown characters are escaped, so a name can't
    turn into a link or a heading, and line breaks become spaces."""
    text = " ".join(str(text).split("\n")).replace("\r", " ")
    return "".join(f"\\{ch}" if ch in _MD_SPECIAL else ch for ch in text)


def _unmd(text):
    """_md undone, for the few places Discord shows text as is (embed footers)."""
    return re.sub(r"\\([" + re.escape(_MD_SPECIAL) + r"])", r"\1", str(text))


def _discord_safe(s):
    """A copy of a result summary with every outside text escaped for Discord."""
    s = dict(s)
    for key in _DISCORD_TEXT_KEYS:
        if isinstance(s.get(key), str):
            s[key] = _md(s[key])
    return s


def _discord_servers_payload(servers, pinned, style):
    """The full server list for Discord, one server per line, pinned one starred."""
    locations = {str(srv.get("location") or "").strip() for srv in servers}
    shared = locations.pop() if len(locations) == 1 and "" not in locations else None
    lines = []
    for srv in servers:
        name = _md(_clip(str(srv.get("name") or "Unknown").strip(), 60) if shared else _clip(_server_label(srv), 80))
        line = f"`{srv.get('id')}`  {name}"
        if pinned and str(srv.get("id")) == pinned:
            line = f"\u2605 {line} (pinned)"
        lines.append(line)
    title = "Nearest Ookla servers" + (f" ({_md(shared)})" if shared else "")
    hint = "Put an ID in 'Speedtest server ID' to pin it."
    if pinned and not any(str(srv.get("id")) == pinned for srv in servers):
        hint = f"Pinned server {pinned} isn't in this list. " + hint
    if style == "plain":
        return _clip("\n".join([f"**{title}**", *(f"> {line}" for line in lines), hint]), 1990)
    return {"embeds": [{
        "title": title,
        "description": _clip("\n".join(lines), 3900),
        "color": 0x3498DB,
        "footer": {"text": hint},
    }]}


def _describe_servers(settings, logger):
    """Result text for the 'Find servers' button: nearest few in the popup, all of them in
    the log, and in Discord when a webhook is set (the popup has no room for more)."""
    try:
        servers = _list_servers(logger, _auto_update(settings))
    except RuntimeError as exc:
        logger.error(f"Packet Slapper: {exc}")
        return {"status": "error", "message": f"\u274c {exc}"}
    if not servers:
        return {"status": "error", "message": "\u274c Ookla returned no servers. Check that Dispatcharr can reach the internet."}

    try:
        pinned = _clean_server_id(settings.get("server_id"))
    except RuntimeError:
        pinned = ""
    logger.info(f"Packet Slapper: {len(servers)} nearest Ookla servers (put one ID in 'Speedtest server ID'):")
    for srv in servers:
        mark = "  <- pinned" if pinned and str(srv.get("id")) == pinned else ""
        logger.info(f"Packet Slapper:   {srv.get('id')}  {_server_label(srv)}, {srv.get('country') or ''}  ({srv.get('host') or ''}){mark}".rstrip())

    nearest = servers[:_POPUP_SERVERS]
    locations = {str(srv.get("location") or "").strip() for srv in nearest}
    if len(locations) == 1 and "" not in locations:
        # All in one place (the usual case): say where once, then just name (ID).
        shown = f"{locations.pop()}: " + " \u00b7 ".join(
            f"{_clip(str(srv.get('name') or 'Unknown').strip(), 30)} ({srv.get('id')})" for srv in nearest
        )
    else:
        shown = " \u00b7 ".join(f"{_clip(_server_label(srv), 40)} ({srv.get('id')})" for srv in nearest)
    more = len(servers) - _POPUP_SERVERS
    webhook_url = str(settings.get("discord_webhook_url") or "").strip()
    posted = None
    if webhook_url:
        posted = _post_to_discord(webhook_url, _discord_servers_payload(servers, pinned, _discord_style(settings)), logger)
    if posted is True:
        tail = " | Full list posted to Discord"
    elif posted is False:
        tail = " | Discord \u2717 (see log)" + (f" | +{more} more in the log" if more > 0 else "")
    else:
        tail = f" | +{more} more in the log" if more > 0 else ""
    if pinned and not any(str(srv.get("id")) == pinned for srv in servers):
        tail += f" | Pinned {pinned} isn't in this list"
    if not _save_server_list(servers, logger):
        return {"status": "ok", "message": f"{shown}{tail}"}
    # Dispatcharr only builds dropdown choices when it loads a plugin, so ask it to reload
    # Packet Slapper: get_fields() then turns 'Speedtest server' into a list of these servers.
    return {
        "status": "ok",
        "message": f"{shown}{tail} | Pick one under Speedtest server",
        "_dispatcharr": {"refresh": "plugin"},
    }


_AUTO_SERVER = "auto"
_SERVER_LIST_FILE = "servers.json"
_SERVER_LIST_MAX = 20


def _server_list_path(data_dir=None):
    return os.path.join(data_dir or PLUGIN_DATA_DIR, _SERVER_LIST_FILE)


def _save_server_list(servers, logger):
    """Keep what Find servers found, for the 'Speedtest server' dropdown."""
    keep = [
        {k: srv.get(k) for k in ("id", "name", "location", "country", "host")}
        for srv in servers[:_SERVER_LIST_MAX]
    ]
    path = _server_list_path()
    tmp = f"{path}.new.{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"found_at": time.time(), "servers": keep}, fh)
        os.replace(tmp, path)
        return True
    except OSError as exc:
        logger.warning(f"Packet Slapper: could not save the server list ({exc})")
        return False


def _load_server_list(data_dir):
    try:
        with open(_server_list_path(data_dir), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    servers = data.get("servers") if isinstance(data, dict) else None
    return [s for s in servers or [] if isinstance(s, dict) and str(s.get("id") or "").isdigit()]


def _server_field(field, servers, saved):
    """The 'Speedtest server' setting as a dropdown of the servers Find servers found."""
    auto_label = "Automatic (Ookla picks a nearby server each time)"
    options = [{"value": _AUTO_SERVER, "label": auto_label}]
    for srv in servers:
        name = str(srv.get("name") or "Unknown").strip()
        location = str(srv.get("location") or "").strip()
        label = f"{name} \u00b7 {location}" if location else name
        options.append({"value": str(srv["id"]), "label": f"{_clip(label, 60)} ({srv['id']})"})
    if saved and saved not in {o["value"] for o in options}:
        options.append({"value": saved, "label": f"Server {saved} (not in the last Find servers list)"})
    out = {k: v for k, v in field.items() if k not in ("placeholder", "type", "default")}
    out.update({
        "label": "Speedtest server",
        "type": "select",
        "default": _AUTO_SERVER,
        "placeholder": auto_label,
        "options": options,
        "help_text": "Pins tests to one Ookla server so results are comparable from run to run. "
                     "These are the servers found by the last 'Find servers'; run it again after "
                     "changing VPN location. Automatic lets Ookla pick each time.",
    })
    return out


def _clean_server_id(raw):
    """Return a validated server ID string, '' for auto-select; raise on junk."""
    value = str(raw or "").strip()
    if not value or value.lower() == _AUTO_SERVER:
        return ""
    if not (value.isascii() and value.isdigit()):
        raise RuntimeError(f"Server ID must be a number (got '{value}'). Leave it blank to auto-select.")
    return value


def _num(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _fmt_loss(value, sep=""):
    """Packet loss for display; the CLI leaves it out for some servers."""
    return "N/A" if value is None else f"{value:g}{sep}%"


def _clip(text, limit):
    text = str(text)
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _clip_lines(text, limit):
    """Like _clip, but drops whole lines from the end, so no link or bold text is cut in half.
    A single line longer than the limit is cut the usual way."""
    text = str(text)
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit - 2)
    return text[:cut] + "\n\u2026" if cut > 0 else _clip(text, limit)


def _loaded_latency(direction):
    """Loaded latency in ms for one direction, or None if the CLI didn't report it."""
    value = ((direction or {}).get("latency") or {}).get("iqm")
    if value is None:
        return None
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return None


def _fmt_loaded(s, sep=" / "):
    """'↓ 45.2 ms / ↑ 120.4 ms' from whichever directions were reported, or None."""
    parts = []
    if s.get("download_latency_ms") is not None:
        parts.append(f"\u2193 {s['download_latency_ms']:g} ms")
    if s.get("upload_latency_ms") is not None:
        parts.append(f"\u2191 {s['upload_latency_ms']:g} ms")
    return sep.join(parts) or None


# Interface names VPN software uses for its tunnel: OpenVPN (tun/tap), WireGuard (wg),
# PPP-based VPNs, IPsec, and the names some VPN apps give their WireGuard tunnel.
# Bufferbloat grade: how much ping rises while the line is busy (loaded ping minus idle
# ping, the worse of download and upload), on the scale common bufferbloat tests use.
_BLOAT_GRADES = ((5, "A+"), (30, "A"), (60, "B"), (200, "C"), (400, "D"))
_GRADE_ORDER = ("A+", "A", "B", "C", "D", "F")


def _bufferbloat(s):
    """(grade, extra_ms) from a summary, or (None, None) without loaded ping."""
    idle = s.get("latency_ms")
    loaded = [v for v in (s.get("download_latency_ms"), s.get("upload_latency_ms")) if v is not None]
    if idle is None or not loaded:
        return None, None
    extra = max(0.0, max(loaded) - idle)
    for limit, grade in _BLOAT_GRADES:
        if extra <= limit:
            return grade, extra
    return "F", extra


def _fmt_bloat(s):
    """'C (+136 ms)', or None."""
    grade, extra = s.get("bufferbloat_grade"), s.get("bufferbloat_ms")
    if not grade:
        return None
    return f"{grade} (+{extra:.0f} ms)"


_VPN_INTERFACE_PREFIXES = ("tun", "tap", "wg", "ppp", "ipsec", "vti", "nordlynx", "proton", "mullvad")


def _is_vpn_interface(interface):
    """True/False for whether a test went through a VPN tunnel, None when unknown."""
    name = str(interface.get("name") or "").strip().lower()
    if interface.get("isVpn") is True or (name and name.startswith(_VPN_INTERFACE_PREFIXES)):
        return True
    if name or interface.get("isVpn") is False:
        return False
    return None


def _summarize_result(result, tz_name):
    """Pull display-ready values out of the raw Ookla JSON (shared by Discord + UI)."""
    server = result.get("server") or {}
    distance = server.get("distance")

    timestamp_utc = result.get("timestamp")
    time_display = time_local = "Unknown time"
    time_iso = None
    if timestamp_utc:
        try:
            dt_utc = datetime.fromisoformat(str(timestamp_utc).replace("Z", "+00:00"))
        except Exception:
            time_local = time_display = str(timestamp_utc)
        else:
            time_iso = dt_utc.astimezone(timezone.utc).isoformat()
            time_utc_str = dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
            time_local = time_display = time_utc_str
            if ZoneInfo is not None:
                try:
                    dt_local = dt_utc.astimezone(ZoneInfo(tz_name))
                    time_local = f"{dt_local.strftime('%Y-%m-%d %H:%M:%S')} {dt_local.tzname() or tz_name}"
                    utc_short = dt_utc.strftime("%H:%M:%S UTC") if dt_local.date() == dt_utc.date() else time_utc_str
                    time_display = f"{time_local} ({utc_short})"
                except Exception:
                    pass  # unknown timezone name: keep showing UTC

    ping = result.get("ping") or {}
    loss_raw = result.get("packetLoss")
    interface = result.get("interface") or {}
    exit_ip = str(interface.get("externalIp") or "").strip() or None
    result_url = str((result.get("result") or {}).get("url") or "").strip()
    if not re.fullmatch(r"https://(www\.)?speedtest\.net/result/[A-Za-z0-9/._-]+", result_url):
        result_url = None  # only ever link to a real speedtest.net result page
    summary = {
        "download_mbps": round(_num((result.get("download") or {}).get("bandwidth")) / 125000, 2),
        "upload_mbps": round(_num((result.get("upload") or {}).get("bandwidth")) / 125000, 2),
        "latency_ms": round(_num(ping.get("latency")), 2),
        "jitter_ms": round(_num(ping.get("jitter")), 2),
        # Ping while the line is busy downloading / uploading (Ookla's interquartile mean).
        # A big jump over idle ping is bufferbloat, which shows up as IPTV buffering.
        "download_latency_ms": _loaded_latency(result.get("download")),
        "upload_latency_ms": _loaded_latency(result.get("upload")),
        "packet_loss": round(_num(loss_raw), 1) if loss_raw is not None else None,
        "isp": result.get("isp") or "Unknown ISP",
        "server_name": server.get("name") or "Unknown Server",
        "server_location": server.get("location") or "Unknown Location",
        "server_country": server.get("country") or "Unknown Country",
        "server_host": server.get("host") or "Unknown host",
        "distance": f"{distance} km" if distance is not None else "N/A",
        "time_display": time_display,
        "time_iso": time_iso,
        "time_local": time_local,
        # The public IP the test went out through: shows whether the VPN was in use.
        "exit_ip": exit_ip,
        # The result's page on speedtest.net (the CLI shares results by default).
        "result_url": result_url,
        # The network interface the test used (tun0 / wg0 through a VPN, eth0 without one),
        # and whether that's a VPN tunnel. None when the CLI didn't say.
        "interface_name": str(interface.get("name") or "").strip() or None,
        "via_vpn": _is_vpn_interface(interface),
    }
    summary["bufferbloat_grade"], extra = _bufferbloat(summary)
    summary["bufferbloat_ms"] = round(extra, 1) if extra is not None else None
    return summary


def _note_exit_change(summary, logger):
    """Remember this test's exit IP; if it differs from the last test's, record the old one
    in summary["exit_ip_was"]. A new exit IP usually means Gluetun or the VPN picked another
    server, which is the first thing to know when the numbers suddenly change.

    The last exit IP is kept in Redis and in the plugin's data folder. The file matters: a
    new exit IP usually comes with a Gluetun restart, which often restarts Dispatcharr too,
    and Dispatcharr's Redis may start empty after that.
    """
    new = summary.get("exit_ip")
    if not new:
        return
    client = _get_redis_client(logger)
    old = None
    if client is not None:
        try:
            old = _s(client.get(_LAST_EXIT_IP_KEY))
            client.set(_LAST_EXIT_IP_KEY, new)
        except Exception:
            old = None
    old = old or _local_last_exit_ip.get("ip") or _read_last_exit_ip()
    _local_last_exit_ip["ip"] = new
    _write_last_exit_ip(new, logger)
    if old and old != new:
        summary["exit_ip_was"] = old


def _last_exit_ip_path():
    return os.path.join(PLUGIN_DATA_DIR, _LAST_EXIT_IP_FILE)


def _read_last_exit_ip():
    try:
        with open(_last_exit_ip_path(), encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def _write_last_exit_ip(ip, logger):
    path = _last_exit_ip_path()
    tmp = f"{path}.new.{os.getpid()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(ip)
        os.replace(tmp, path)
    except OSError:
        logger.debug("Packet Slapper: could not save the last exit IP", exc_info=True)


def _history_path():
    return os.path.join(PLUGIN_DATA_DIR, _HISTORY_FILE)


def _load_history():
    """Recent tests, oldest first: [{"at", "ok", "down", "up", "ping", "loss"}, ...]."""
    try:
        with open(_history_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [h for h in data if isinstance(h, dict) and isinstance(h.get("at"), (int, float))
            and not isinstance(h.get("at"), bool)]


def _add_to_history(entry, logger):
    path = _history_path()
    tmp = f"{path}.new.{os.getpid()}"
    with _history_lock:
        cutoff = time.time() - _HISTORY_KEEP
        history = [h for h in _load_history() + [entry] if h["at"] >= cutoff][-_HISTORY_MAX:]
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(history, fh)
            os.replace(tmp, path)
        except (OSError, ValueError):
            logger.debug("Packet Slapper: could not save the test history", exc_info=True)


def _history_entry(summary):
    return {
        "at": time.time(), "ok": True,
        "down": summary.get("download_mbps"), "up": summary.get("upload_mbps"),
        "ping": summary.get("latency_ms"), "loss": summary.get("packet_loss"),
    }


def _median(values):
    values = sorted(v for v in values if isinstance(v, (int, float)))
    if not values:
        return None
    mid = len(values) // 2
    return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2


def _usual(history, now=None):
    """Your usual numbers: medians of the good tests from the last 7 days, or None until
    there are at least 5. Medians, so one bad evening doesn't move them."""
    now = now or time.time()
    recent = [h for h in history if now - h["at"] <= _USUAL_WINDOW]
    good = [h for h in recent if h.get("ok")]
    if len(good) < _USUAL_MIN_TESTS:
        return None
    return {
        "tests": len(good),
        "failed": sum(1 for h in recent if h.get("ok") is False),
        "download": _median(h.get("down") for h in good),
        "upload": _median(h.get("up") for h in good),
        "ping": _median(h.get("ping") for h in good),
        "loss": _median(h.get("loss") for h in good),
    }


def _compare_with_usual(s, usual):
    """[(short, detail), ...] for each number far off your usual. Empty when all look normal."""
    out = []
    for key, name, arrow in (("download", "Download", "\u2193"), ("upload", "Upload", "\u2191")):
        value, normal = s.get(f"{key}_mbps"), usual.get(key)
        if value is not None and normal and value < normal * _USUAL_SPEED_SHARE:
            pct = round(100 * value / normal)
            out.append((f"{arrow} {pct}% of usual",
                        f"{name} {value:g} Mbps is {pct}% of your usual {normal:.0f} Mbps."))
    ping, normal = s.get("latency_ms"), usual.get("ping")
    if ping is not None and normal is not None and ping > max(normal * _USUAL_PING_FACTOR, normal + _USUAL_PING_MARGIN):
        out.append((f"Ping {ping:.0f} ms (usual {normal:.0f})",
                    f"Ping {ping:g} ms is far above your usual {normal:.0f} ms, often a far-away or busy server."))
    loss, normal = s.get("packet_loss"), usual.get("loss")
    if loss is not None and loss >= (normal or 0) + _USUAL_LOSS_MARGIN:
        out.append((f"Loss {loss:g}% (usual {normal or 0:g}%)",
                    f"Packet loss {loss:g}% is above your usual {normal or 0:g}%."))
    return out


def _fmt_usual(usual):
    """'↓ 881 · ↑ 37 Mbps · ping 13 ms'"""
    parts = []
    if usual.get("download") is not None and usual.get("upload") is not None:
        parts.append(f"\u2193 {usual['download']:.0f} \u00b7 \u2191 {usual['upload']:.0f} Mbps")
    if usual.get("ping") is not None:
        parts.append(f"ping {usual['ping']:.0f} ms")
    return " \u00b7 ".join(parts)


def _plan(settings, logger):
    """{"download": Mbps, "upload": Mbps} from the Internet download/upload speed settings; either may be missing."""
    plan = {}
    for key in ("download", "upload"):
        value = _threshold(settings, f"plan_{key}_mbps", logger)
        if value is not None:
            plan[key] = value
    return plan


def _pct_of_plan(value, plan_value):
    return round(100 * value / plan_value) if value is not None and plan_value else None


def _fmt_plan_share(s):
    """'↓ 90% · ↑ 108% of plan' for a result (or for usual numbers), or None."""
    plan = s.get("plan") or {}
    parts = []
    for key, arrow in (("download", "\u2193"), ("upload", "\u2191")):
        pct = _pct_of_plan(s.get(f"{key}_mbps", s.get(key)), plan.get(key))
        if pct is not None:
            parts.append(f"{arrow} {pct}%")
    return " \u00b7 ".join(parts) + " of plan" if parts else None


def _note_usual(summary, logger):
    """Add summary["usual"] (your usual numbers, from before this test) and
    summary["vs_usual"] (what's far off them). The test joins the history once its
    alerts are known."""
    usual = _usual(_load_history())
    if usual:
        summary["usual"] = usual
        unusual = _compare_with_usual(summary, usual)
        if unusual:
            summary["vs_usual"] = [list(u) for u in unusual]


def _note_skip(logger, settings=None):
    """A scheduled test skipped because someone was watching, for the weekly summary."""
    entry = {"at": time.time(), "skipped": True}
    if settings is None:
        _add_to_history(entry, logger)
    else:
        _remember(entry, settings, logger)


def _reset_history(logger):
    """The Reset usual numbers action: an empty history, so the usual numbers and the
    weekly summary start again from the next test."""
    path = _history_path()
    tmp = f"{path}.new.{os.getpid()}"
    with _history_lock:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump([], fh)
            os.replace(tmp, path)
        except OSError as exc:
            logger.error(f"Packet Slapper: could not reset the saved results: {exc}")
            return {"status": "error", "message": f"Couldn't reset the saved results: {exc}"}
    logger.info("Packet Slapper: saved results reset; usual numbers start again")
    return {"status": "ok", "message": (
        f"Usual numbers reset. They start again after {_USUAL_MIN_TESTS} new tests, and the "
        f"weekly summary covers tests from now on.")}


def _is_local_ip(raw):
    """True for an address on your own network (private, loopback, link-local). An unknown
    address counts as outside, and so does carrier-grade NAT (100.64/10, as Tailscale uses)."""
    try:
        ip = ipaddress.ip_address(str(_s(raw) or "").strip())
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if ip in ipaddress.ip_network("100.64.0.0/10"):
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _read_counters(client, counters, logger):
    """{key: bytes} for every Redis hash matching the patterns, from the named field.
    With an IP field, hashes for clients on your own network are left out."""
    out = {}
    for pattern, field, ip_field in counters:
        for raw in client.scan_iter(match=pattern, count=200):
            key = _s(raw)
            try:
                value = client.hget(key, field)
                if value is not None and ip_field and _is_local_ip(client.hget(key, ip_field)):
                    continue
            except Exception:
                continue  # not a hash
            if value is None:
                continue
            try:
                out[key] = int(float(_s(value)))
            except ValueError:
                pass
    return out


def _traffic_snapshot(logger):
    """(provider counters, viewer counters, time), or None without Redis."""
    client = _get_redis_client(logger)
    if client is None:
        return None
    try:
        return (_read_counters(client, _PROVIDER_COUNTERS, logger),
                _read_counters(client, _VIEWER_COUNTERS, logger), time.time())
    except Exception:
        logger.debug("Packet Slapper: could not read Dispatcharr's stream counters", exc_info=True)
        return None


def _counter_mbps(before, after, seconds):
    sent = 0
    for key, now in after.items():
        was = before.get(key, 0)
        sent += now - was if now >= was else now  # a counter that went back started over
    return round(sent * 8 / seconds / 1e6, 1)


def _traffic_during(before, after):
    """{"from_providers": Mbps, "to_viewers": Mbps} (viewers outside your network) that
    Dispatcharr itself moved over the internet between two
    snapshots, or None when it was idle or the counters couldn't be read. Viewers who left
    during the test aren't counted, so this can only under-count."""
    if not before or not after or after[2] - before[2] <= 0:
        return None
    seconds = after[2] - before[2]
    traffic = {"from_providers": _counter_mbps(before[0], after[0], seconds),
               "to_viewers": _counter_mbps(before[1], after[1], seconds)}
    return traffic if max(traffic.values()) >= _TRAFFIC_MIN_MBPS else None


def _fmt_traffic(t, short=False):
    """'↓ 8.1 Mbps from providers · ↑ 12.4 Mbps to remote viewers' (or 'Dispatcharr ↓ 8.1 ↑ 12.4 Mbps')."""
    down, up = t.get("from_providers") or 0, t.get("to_viewers") or 0
    if short:
        parts = ([f"\u2193 {down:g}"] if down >= _TRAFFIC_MIN_MBPS else []) + \
                ([f"\u2191 {up:g}"] if up >= _TRAFFIC_MIN_MBPS else [])
        return "Dispatcharr " + " ".join(parts) + " Mbps"
    parts = ([f"\u2193 {down:g} Mbps from providers"] if down >= _TRAFFIC_MIN_MBPS else []) + \
            ([f"\u2191 {up:g} Mbps to remote viewers"] if up >= _TRAFFIC_MIN_MBPS else [])
    return " \u00b7 ".join(parts)


# When is it slow? Results grouped into four parts of the day, in your timezone.
_DAY_PARTS = (  # (first hour, "slowest ..." wording, its hours)
    (0, "overnight", "midnight to 6 AM"),
    (6, "in the morning", "6 AM to noon"),
    (12, "in the afternoon", "noon to 6 PM"),
    (18, "in the evening", "6 PM to midnight"),
)
_SLOW_SHARE = 0.8         # a part of the day this far below the best one counts as slow
_SLOW_MIN_TESTS = 3       # tests needed in a part of the day before it counts
_SLOW_WINDOW = 14 * 86400
_SPARK = "\u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"
_TREND_TESTS = 24


def _day_part(epoch, tz):
    hour = datetime.fromtimestamp(epoch, tz).hour
    return [part for part in _DAY_PARTS if part[0] <= hour][-1]


def _slow_times(history, tz, start=None, end=None):
    """Where download or upload is clearly slower at one time of day than another:
    [{"key", "slow": (part, avg), "best": (part, avg)}], [] when no time stands out,
    or None when there aren't enough tests in at least two parts of the day yet."""
    end = end or time.time()
    start = start if start is not None else end - _SLOW_WINDOW
    good = [h for h in history if h.get("ok") and start <= h["at"] < end]
    by_part = {}
    for h in good:
        by_part.setdefault(_day_part(h["at"], tz), []).append(h)
    parts = {p: hs for p, hs in by_part.items() if len(hs) >= _SLOW_MIN_TESTS}
    if len(parts) < 2:
        return None
    found = []
    for key in ("down", "up"):
        avgs = {}
        for part, hs in parts.items():
            values = [h[key] for h in hs if isinstance(h.get(key), (int, float))]
            if len(values) >= _SLOW_MIN_TESTS:
                avgs[part] = sum(values) / len(values)
        if len(avgs) < 2:
            continue
        slow = min(avgs, key=avgs.get)
        best = max(avgs, key=avgs.get)
        if avgs[best] > 0 and avgs[slow] < avgs[best] * _SLOW_SHARE:
            found.append({"key": key, "slow": (slow, avgs[slow]), "best": (best, avgs[best])})
    return found


def _fmt_slow(item):
    """'↑ Upload is slowest in the evening (6 PM to midnight): 19 Mbps, against 36 Mbps overnight'"""
    arrow, name = ("\u2193", "Download") if item["key"] == "down" else ("\u2191", "Upload")
    (_, where, hours), slow = item["slow"]
    (_, best_where, _), best = item["best"]
    return f"{arrow} {name} is slowest {where} ({hours}): {slow:.0f} Mbps, against {best:.0f} Mbps {best_where}"


def _sparkline(values):
    """'▇▇▆▇▂▂▇' from 0 up to the highest value, so a dip shows as a short bar."""
    top = max(values) if values else 0
    if top <= 0:
        return ""
    return "".join(_SPARK[min(7, int(v / top * 7 + 0.5))] for v in values)


def _trend_text(history):
    """'Last 24 tests ↓ ▇▇▇▆ ↑ ▇▇▂▂', or None with fewer than 4 good tests."""
    good = [h for h in history if h.get("ok")][-_TREND_TESTS:]
    downs = [h["down"] for h in good if isinstance(h.get("down"), (int, float))]
    ups = [h["up"] for h in good if isinstance(h.get("up"), (int, float))]
    if len(downs) < 4 or len(ups) < 4:
        return None
    return f"Last {len(good)} tests \u2193 {_sparkline(downs)} \u2191 {_sparkline(ups)}"


# Weekly summary: posted on Monday morning, about the Monday-to-Sunday week before.
_WEEKLY_HOUR = 9
_WEEKLY_SENT_KEY = "packet_slapper:weekly_sent"
_WEEKLY_TRY_KEY = "packet_slapper:weekly_try"
_WEEKLY_SENT_FILE = "weekly_sent"
_WEEKLY_RETRY_SECONDS = 3600     # a failed post is tried again at most once an hour
_local_weekly = {}


def _week_start(epoch, tz):
    """Midnight on the Monday of the week holding `epoch`, in tz."""
    from datetime import timedelta
    local = datetime.fromtimestamp(epoch, tz)
    return (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


def _week_stats(history, start, end):
    """Numbers for the tests in [start, end), epoch seconds."""
    period = [h for h in history if start <= h["at"] < end]
    good = [h for h in period if h.get("ok")]
    stats = {"tests": len(good), "skipped": sum(1 for h in period if h.get("skipped")),
             "failed": sum(1 for h in period if h.get("ok") is False)}
    for key in ("down", "up", "ping", "loss"):
        values = [h[key] for h in good if isinstance(h.get(key), (int, float))]
        if values:
            stats[key] = {"avg": sum(values) / len(values), "low": min(values), "high": max(values)}
    alerted = [h for h in period if h.get("alerts")]
    names = {}
    for h in alerted:
        for name in h["alerts"]:
            names[name] = names.get(name, 0) + 1
    stats["alert_tests"] = len(alerted)
    stats["alert_names"] = sorted(names.items(), key=lambda kv: -kv[1])
    return stats


def _pct_change(new, old):
    return round(100 * (new - old) / old) if old else None


def _weekly_summary(history, tz, week_start):
    """Everything the weekly post shows, for the week starting at week_start (a datetime)."""
    from datetime import timedelta
    start = week_start.timestamp()
    end = (week_start + timedelta(days=7)).timestamp()
    before = (week_start - timedelta(days=7)).timestamp()
    this, prev = _week_stats(history, start, end), _week_stats(history, before, start)
    change = None
    if this.get("down") and prev.get("down"):
        change = {"down": _pct_change(this["down"]["avg"], prev["down"]["avg"]),
                  "up": _pct_change(this["up"]["avg"], prev["up"]["avg"]) if this.get("up") and prev.get("up") else None,
                  "ping": (this["ping"]["avg"] - prev["ping"]["avg"]) if this.get("ping") and prev.get("ping") else None}
    last_day = week_start + timedelta(days=6)
    return {"this": this, "change": change, "slow": _slow_times(history, tz, before, end),
            "outages": _outage_stats(_load_outages(), start, end),
            "start_label": f"{week_start.strftime('%a %b')} {week_start.day}",
            "end_label": f"{last_day.strftime('%a %b')} {last_day.day}",
            "week_label": f"{week_start.strftime('%b')} {week_start.day}"}


def _fmt_change(change):
    """'↓ −1% · ↑ −48% · ping +2 ms'"""
    def signed(v, unit):
        if round(v) == 0:
            return "\u00b10" + unit
        sign = "+" if v > 0 else "\u2212"
        return f"{sign}{abs(round(v))}{unit}"
    parts = []
    if change.get("down") is not None:
        parts.append(f"\u2193 {signed(change['down'], '%')}")
    if change.get("up") is not None:
        parts.append(f"\u2191 {signed(change['up'], '%')}")
    if change.get("ping") is not None:
        parts.append(f"ping {signed(change['ping'], ' ms')}")
    return " \u00b7 ".join(parts)


_ALERT_WORDS = (  # an alert's short form, as saved in the history, spelled out for the weekly summary
    (r"^[\u2b07\u2193]<(.+)$", "download below {} Mbps"),
    (r"^[\u2b06\u2191]<(.+)$", "upload below {} Mbps"),
    (r"^Loss>(.+)%$", "packet loss above {}%"),
    (r"^Loaded>(.+)ms$", "loaded ping above {} ms"),
    (r"^Bloat (.+)$", "bufferbloat grade {}"),
)


def _readable_alert(short):
    """'⬆<30' -> 'upload below 30 Mbps'. Anything else is shown as it is."""
    import re
    for pattern, words in _ALERT_WORDS:
        match = re.match(pattern, short)
        if match:
            return words.format(match.group(1))
    return short


def _weekly_payload(w, style, plan=None, settings=None):
    """The weekly summary post, in the same style as a result card."""
    t = w["this"]
    settings = settings or {}
    outages = (_fmt_outage_stats(w["outages"], settings)
               if w.get("outages") is not None and _watch_outages(settings) else None)
    cap = _capacity(t["down"]["avg"] if t.get("down") else None, t["up"]["avg"] if t.get("up") else None,
                    _stream_mbps(settings, logging.getLogger("plugins.packet_slapper")))
    period = f"{w['start_label']} to {w['end_label']}"
    if not t["tests"] and not t["failed"]:
        text = "No tests ran last week."
        if style == "plain":
            return f"**Weekly summary** ({period})\n{text}"
        return {"embeds": [{"title": "Weekly summary", "description": f"{period}\n{text}", "color": 0x3498DB,
                            "footer": {"text": f"Week of {w['week_label']}"}}]}

    def speed(key, plan_key):
        v = t.get(key)
        if not v:
            return "No results"
        text = f"avg {v['avg']:.0f} Mbps\nlow {v['low']:.0f} \u00b7 high {v['high']:.0f}"
        pct = _pct_of_plan(v["avg"], (plan or {}).get(plan_key))
        if pct is not None:
            text += f"\n{_plan_bar(pct)}\n{pct}% of plan"
        return text
    ping = t.get("ping")
    loss = t.get("loss")
    tests = f"{t['tests']} run"
    extra = [f"{t['skipped']} skipped" if t["skipped"] else "", f"{t['failed']} failed" if t["failed"] else ""]
    extra = " \u00b7 ".join(x for x in extra if x)
    alerts = "None"
    if t["alert_tests"]:
        names = ", ".join(f"{_readable_alert(n)} \u00d7{c}" for n, c in t["alert_names"][:3])
        alerts = f"{t['alert_tests']} test{'s' if t['alert_tests'] != 1 else ''}\n{names}"
    change = _fmt_change(w["change"]) if w["change"] else "No tests the week before"
    if w["slow"] is None:
        slow = None
    else:
        slow = "\n".join(_fmt_slow(i) for i in w["slow"]) or "No time of day stands out"

    if style == "plain":
        lines = [f"**Weekly summary** ({period})",
                 f"> Download: {speed('down', 'download').replace(chr(10), ' · ')}",
                 f"> Upload: {speed('up', 'upload').replace(chr(10), ' · ')}"]
        if ping:
            lines.append(f"> Ping: avg {ping['avg']:.1f} ms (low {ping['low']:.0f}, high {ping['high']:.0f})")
        if loss:
            lines.append(f"> Packet loss: avg {loss['avg']:.1f}%")
        lines.append(f"> Tests: {tests}" + (f" ({extra})" if extra else ""))
        lines.append(f"> Alerts: {alerts.replace(chr(10), ': ')}")
        lines.append(f"> Compared with the week before: {change}")
        if outages:
            lines.append(f"> Outages: {outages}")
        if cap:
            lines.append(f"> Room for: {_fmt_capacity(cap)}")
        if slow:
            lines.append(f"> When it's slowest: {slow.replace(chr(10), '; ')}")
        return _clip("\n".join(lines), 1990)

    fields = [
        {"name": _label("download", "Download"), "value": speed("down", "download"), "inline": True},
        {"name": _label("upload", "Upload"), "value": speed("up", "upload"), "inline": True},
        {"name": _label("ping", "Ping"),
         "value": f"avg {ping['avg']:.1f} ms\nlow {ping['low']:.0f} \u00b7 high {ping['high']:.0f}" if ping else "No results",
         "inline": True},
        {"name": _label("loss", "Packet loss"), "value": f"avg {loss['avg']:.1f}%" if loss else "Not reported", "inline": True},
        {"name": _label("tests", "Tests"), "value": tests + (f"\n{extra}" if extra else ""), "inline": True},
        {"name": _label("alerts", "Alerts"), "value": _clip(alerts, 300), "inline": True},
    ]
    for field in fields:
        field["value"] += "\n\u200b"
    fields.append({"name": _label("usual", "Compared with the week before"), "value": change, "inline": False})
    if outages:
        fields.append({"name": _label("outage", "Outages"), "value": outages, "inline": False})
    if cap:
        fields.append({"name": _label("capacity", "Room for"), "value": _fmt_capacity(cap, "\n"), "inline": False})
    if slow:
        fields.append({"name": _label("slowest", "When it's slowest"), "value": _clip(slow, 900), "inline": False})
    return {"embeds": [{"title": "Weekly summary", "description": period, "color": 0x3498DB, "fields": fields,
                        "footer": {"text": f"Week of {w['week_label']}"}}]}


def _weekly_sent_path():
    return os.path.join(PLUGIN_DATA_DIR, _WEEKLY_SENT_FILE)


def _weekly_sent(client):
    """The Monday (YYYY-MM-DD) of the last week whose summary was posted."""
    if client is not None:
        try:
            value = _s(client.get(_WEEKLY_SENT_KEY))
            if value:
                return value
        except Exception:
            pass
    try:
        with open(_weekly_sent_path(), encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return _local_weekly.get("sent")


def _mark_weekly_sent(client, marker, logger):
    _local_weekly["sent"] = marker
    if client is not None:
        try:
            client.set(_WEEKLY_SENT_KEY, marker)
        except Exception:
            pass
    path = _weekly_sent_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(f"{path}.new", "w", encoding="utf-8") as fh:
            fh.write(marker)
        os.replace(f"{path}.new", path)
    except OSError:
        logger.debug("Packet Slapper: could not save the weekly summary marker", exc_info=True)


def _next_weekly(settings, now=None):
    """When the next weekly summary is due (a datetime in the display timezone)."""
    from datetime import timedelta
    tz = _tz(settings)
    now = now or time.time()
    due = _week_start(now, tz) + timedelta(hours=_WEEKLY_HOUR)
    return due if due.timestamp() > now else due + timedelta(days=7)


def _weekly_tick(settings, logger, client, now=None):
    """Post last week's summary once it's due: Monday from 09:00, once per week. Returns
    True when it posted. A failed post is tried again at most once an hour."""
    from datetime import timedelta
    if not settings.get("weekly_summary", False):
        return False
    if not _anywhere_to_post(settings):
        return False
    tz = _tz(settings)
    now = now or time.time()
    this_week = _week_start(now, tz)
    if now < (this_week + timedelta(hours=_WEEKLY_HOUR)).timestamp():
        return False
    last_week = this_week - timedelta(days=7)
    marker = last_week.date().isoformat()
    if _weekly_sent(client) == marker:
        return False
    if client is not None:
        try:
            if not client.set(_WEEKLY_TRY_KEY, marker, nx=True, ex=_WEEKLY_RETRY_SECONDS):
                return False  # tried within the hour, or another process is posting it
        except Exception:
            pass
    elif now - _local_weekly.get("tried", 0) < _WEEKLY_RETRY_SECONDS:
        return False
    _local_weekly["tried"] = now
    summary = _weekly_summary(_load_history(), tz, last_week)
    payload = _weekly_payload(summary, _discord_style(settings), _plan(settings, logger), settings)
    text = _weekly_payload(summary, "plain", _plan(settings, logger), settings)
    if _post_everywhere(settings, payload, logger, "weekly_summary", text, summary):
        _mark_weekly_sent(client, marker, logger)
        logger.info(f"Packet Slapper: posted the weekly summary for the week of {summary['week_label']}")
        return True
    logger.warning("Packet Slapper: couldn't post the weekly summary; trying again within the hour")
    return False


# Generic "posted once per period" markers, shared by the weekly summary and the monthly report.
def _sent_marker(client, key, filename, local):
    if client is not None:
        try:
            value = _s(client.get(key))
            if value:
                return value
        except Exception:
            pass
    try:
        with open(os.path.join(PLUGIN_DATA_DIR, filename), encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return local.get("sent")


def _mark_sent(client, key, filename, local, marker, logger):
    local["sent"] = marker
    if client is not None:
        try:
            client.set(key, marker)
        except Exception:
            pass
    path = os.path.join(PLUGIN_DATA_DIR, filename)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(f"{path}.new", "w", encoding="utf-8") as fh:
            fh.write(marker)
        os.replace(f"{path}.new", path)
    except OSError:
        logger.debug(f"Packet Slapper: could not save {filename}", exc_info=True)


def _claim_try(client, key, marker, local, now, retry_seconds):
    """True when this process may try the post now: at most once per retry_seconds, and
    only one process at a time."""
    if client is not None:
        try:
            if not client.set(key, marker, nx=True, ex=retry_seconds):
                return False
        except Exception:
            pass
    elif now - local.get("tried", 0) < retry_seconds:
        return False
    local["tried"] = now
    return True


def _read_json_file(name, default):
    try:
        with open(os.path.join(PLUGIN_DATA_DIR, name), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


def _write_json_file(name, data, logger):
    path = os.path.join(PLUGIN_DATA_DIR, name)
    tmp = f"{path}.new.{os.getpid()}.{threading.get_ident()}"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
        return True
    except (OSError, ValueError):
        logger.debug(f"Packet Slapper: could not save {name}", exc_info=True)
        return False


# Room for: how many streams the connection carries at a typical bitrate, keeping some spare.
_STREAM_MBPS_DEFAULT = 8.0
_CAPACITY_SHARE = 0.8      # leave 20% spare for everything else on the connection


def _stream_mbps(settings, logger):
    """The 'Stream bitrate' setting: blank means 8 Mbps, 0 turns 'Room for' off."""
    raw = settings.get("stream_mbps")
    if raw in (None, ""):
        return _STREAM_MBPS_DEFAULT
    try:
        value = float(str(raw).strip())
    except ValueError:
        logger.warning(f"Packet Slapper: ignoring stream_mbps={raw!r} (not a number)")
        return _STREAM_MBPS_DEFAULT
    return value if value > 0 else None


def _capacity(down, up, per_stream):
    """{"viewers": remote viewers the upload carries, "streams": provider streams the
    download carries, "per": Mbps each}, or None without the numbers."""
    if not per_stream or not isinstance(down, (int, float)) or not isinstance(up, (int, float)):
        return None
    return {"viewers": int(up * _CAPACITY_SHARE // per_stream),
            "streams": int(down * _CAPACITY_SHARE // per_stream), "per": per_stream}


def _plural(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _fmt_capacity(c, sep=" "):
    """'↑ 3 remote viewers · ↓ 85 provider streams' + sep + 'at 8 Mbps each, keeping 20% spare':
    remote viewers use the upload, provider streams the download."""
    return (f"\u2191 {_plural(c['viewers'], 'remote viewer')} \u00b7 \u2193 {_plural(c['streams'], 'provider stream')}"
            f"{sep}at {c['per']:g} Mbps each, keeping {round(100 * (1 - _CAPACITY_SHARE))}% spare")


# Quiet hours: at night, posts go out without a notification, or alerts wait for the morning.
_HELD_FILE = "held_alerts.json"
_HELD_MAX = 50
_HELD_RETRY_SECONDS = 600
_SILENT = 4096                 # Discord's SUPPRESS_NOTIFICATIONS message flag
_held_lock = threading.Lock()
_local_held = {}


def _quiet_window(settings):
    """((start h, m), (end h, m)) from 'Quiet hours', None when blank, or "bad" when it can't be read."""
    raw = str(settings.get("quiet_hours") or "").strip()
    if not raw:
        return None
    parts = raw.replace("\u2013", "-").replace(" to ", "-").split("-")
    if len(parts) != 2 or not all(p.strip() for p in parts):
        return "bad"
    start, bad_start = _run_times({"run_at_times": parts[0]})
    end, bad_end = _run_times({"run_at_times": parts[1]})
    if bad_start or bad_end or len(start) != 1 or len(end) != 1 or start == end:
        return "bad"
    return start[0], end[0]


def _quiet_mode(settings):
    return "hold" if str(settings.get("quiet_mode") or "silent").lower() == "hold" else "silent"


def _in_quiet(settings, now=None):
    window = _quiet_window(settings)
    if not window or window == "bad":
        return False
    local = datetime.fromtimestamp(now or time.time(), _tz(settings))
    minute = local.hour * 60 + local.minute
    start = window[0][0] * 60 + window[0][1]
    end = window[1][0] * 60 + window[1][1]
    return start <= minute < end if start < end else (minute >= start or minute < end)


def _load_held():
    held = _read_json_file(_HELD_FILE, [])
    return [h for h in held if isinstance(h, dict) and isinstance(h.get("at"), (int, float))]


def _change_held(change, logger):
    """Read the held alerts, apply change(list) in place, and save them."""
    with _held_lock:
        held = _load_held()
        change(held)
        _write_json_file(_HELD_FILE, held[-_HELD_MAX:], logger)


def _hold(items, logger):
    """Keep alerts for the morning post. Each item: {"kind", "text", "codes"?}."""
    now = time.time()
    _change_held(lambda held: held.extend(dict(i, at=now) for i in items), logger)
    logger.info(f"Packet Slapper: quiet hours; holding {len(items)} alert(s) for the morning post")


def _hold_cleared(cleared, logger):
    """Mark held alerts as cleared, and hold a 'back to normal' line for any that started
    before quiet hours (so the morning post says they're over)."""
    now = time.time()

    def change(held):
        open_codes = set()
        for h in held:
            if h.get("kind") == "alert" and not h.get("cleared_at"):
                if any(code in cleared for code in h.get("codes") or []):
                    h["cleared_at"] = now
                    open_codes.update(h.get("codes") or [])
        rest = {c: v for c, v in cleared.items() if c not in open_codes}
        if rest:
            held.append({"at": now, "kind": "cleared",
                         "text": f"Back to normal ({', '.join(short for short, _ in rest.values())})"})
    _change_held(change, logger)


def _send(settings, payload, logger, alert=False, manual=False, held=None, cleared=None):
    """Post to Discord, minding quiet hours. Returns what _post_to_discord does, or "held".

    Outside quiet hours, and for anything you started yourself, it's an ordinary post. During
    quiet hours everything goes out without a notification, except alerts when 'During quiet
    hours' is 'Hold alerts until morning': those (held, cleared) wait for the morning post."""
    webhook_url = str(settings.get("discord_webhook_url") or "").strip()
    if manual or not _in_quiet(settings):
        return _post_to_discord(webhook_url, payload, logger)
    if alert and _quiet_mode(settings) == "hold":
        if not webhook_url:
            return None
        if held:
            _hold(held, logger)
        if cleared:
            _hold_cleared(cleared, logger)
        return "held"
    return _post_to_discord(webhook_url, payload, logger, silent=True)


def _held_line(h, settings, active_codes):
    when = _short_time(h["at"], settings)
    if h.get("kind") == "outage":
        return f"{_SYM['outage']} {h['text']}"
    if h.get("kind") == "cleared":
        return f"\u2705 {when} \u00b7 {_md(h['text'])}"
    status = ""
    if h.get("kind") == "alert" and h.get("codes"):
        if h.get("cleared_at"):
            status = f" (cleared by {_short_time(h['cleared_at'], settings)})"
        elif any(code in active_codes for code in h["codes"]):
            status = " (still happening)"
        else:
            status = " (cleared)"
    return f"\u26a0 {when} \u00b7 {_md(h['text'])}{status}"


def _held_payload(held, settings, active_codes, style):
    lines = [_held_line(h, settings, active_codes) for h in held]
    alerts = sum(1 for h in held if h.get("kind") in ("alert", "outage", "event"))
    title = f"While quiet hours were on: {_plural(alerts, 'alert')}" if alerts else "While quiet hours were on"
    if style == "plain":
        return _clip(f"**{title}**\n" + "\n".join(f"> {line}" for line in lines), 1990)
    return {"embeds": [{"title": title, "description": _clip("\n".join(lines), 4000), "color": 0xF39C12}]}


def _quiet_tick(settings, logger, client, now=None):
    """Post the held alerts once quiet hours are over. Returns True when it posted."""
    now = now or time.time()
    if _in_quiet(settings, now):
        return False
    held = _load_held()
    if not held:
        return False
    if not _claim_try(client, "packet_slapper:held_try", "1", _local_held, now, _HELD_RETRY_SECONDS):
        return False
    active = set((_load_alert_state(logger).get("alerts") or {}).keys())
    webhook_url = str(settings.get("discord_webhook_url") or "").strip()
    posted = _post_to_discord(webhook_url, _held_payload(held, settings, active, _discord_style(settings)), logger)
    if posted is False:
        logger.warning("Packet Slapper: couldn't post the held alerts; trying again in 10 minutes")
        return False
    sent = {h["at"] for h in held}
    _change_held(lambda current: current.__setitem__(slice(None), [h for h in current if h["at"] not in sent]), logger)
    if posted:
        logger.info(f"Packet Slapper: posted {len(held)} held alert(s) now that quiet hours are over")
    return bool(posted)


def _describe_quiet(settings):
    window = _quiet_window(settings)
    if window is None:
        return None
    if window == "bad":
        return f"Quiet hours: couldn't read {str(settings.get('quiet_hours')).strip()!r} (use 22:00-07:00)"
    span = f"{_fmt_run_times([window[0]])}\u2013{_fmt_run_times([window[1]])}"
    if _quiet_mode(settings) == "hold":
        held = sum(1 for h in _load_held() if h.get("kind") != "cleared")
        how = f"holding alerts, {held} held" if held else "holding alerts until morning"
    else:
        how = "posts without notifications"
    now = " (now)" if _in_quiet(settings) else ""
    return f"Quiet hours {span}{now}: {how}"


# Outages: a tiny connection to a few well-known addresses every minute; no test traffic.
_OUTAGE_TARGETS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))
_OUTAGE_CHECK_SECONDS = 60
_OUTAGE_CONFIRM = 2              # failed checks in a row before it counts as an outage
_OUTAGE_TIMEOUT = 3.0
_OUTAGE_FILE = "outages.json"
_OUTAGE_NOW_FILE = "outage_now.json"
_OUTAGE_KEEP = 92 * 86400
_OUTAGE_GAP = 3 * 60             # checks further apart than this mean nobody was watching in between
_outage_lock = threading.Lock()
_outage_seen_up = {}             # this process has seen the connection work at least once


def _online(targets=_OUTAGE_TARGETS, timeout=_OUTAGE_TIMEOUT):
    """True when any target accepts a TCP connection. Built with socket.socket, which
    Dispatcharr checks against the plugin's permissions, not a convenience helper."""
    for host, port in targets:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(timeout)
            sock.connect((host, port))
            return True
        except OSError:
            continue
        finally:
            sock.close()
    return False


def _outage_now():
    """The outage in progress: {"start", "fails"}, or {} when the connection is fine."""
    return _read_json_file(_OUTAGE_NOW_FILE, {})


def _load_outages():
    """Finished outages, oldest first: [{"start", "end"}, ...]."""
    return [o for o in _read_json_file(_OUTAGE_FILE, [])
            if isinstance(o, dict) and isinstance(o.get("start"), (int, float)) and isinstance(o.get("end"), (int, float))]


def _watch_outages(settings):
    return bool(settings.get("watch_outages", False))


def _fmt_outage(o, settings):
    """'Connection down 02:04 to 02:19 (15m)'"""
    return (f"Connection down {_short_time(o['start'], settings)} to {_short_time(o['end'], settings)} "
            f"({_fmt_duration(o['end'] - o['start'])})")


def _outage_tick(settings, logger, online=None, now=None):
    """One outage check. Returns "down" when an outage starts, the finished outage when it
    ends, or None. online is for tests."""
    if not _watch_outages(settings):
        if _outage_now():
            with _outage_lock:
                _write_json_file(_OUTAGE_NOW_FILE, {}, logger)  # turned off: forget any outage in progress
        return None
    now = now or time.time()
    up = _online() if online is None else online
    with _outage_lock:
        state = _outage_now()
        if state and now - state.get("last", state.get("start", now)) > _OUTAGE_GAP:
            # Nothing was checked for a while (Dispatcharr stopped, or the check was off), so
            # what happened in between is unknown: the outage ends at the last check that saw it.
            _close_outage(state, state.get("last", state["start"]) + _OUTAGE_CHECK_SECONDS, logger)
            state = {}
        if up:
            _outage_seen_up["yes"] = True
            if not state:
                return None
            _write_json_file(_OUTAGE_NOW_FILE, {}, logger)
            outage = _close_outage(state, now, logger)
            if outage is None:
                return None  # a blip, not an outage
        else:
            if not _outage_seen_up.get("yes") and not state:
                return None  # never seen it work: a firewall, not an outage
            state = {"start": state.get("start") or now, "fails": state.get("fails", 0) + 1, "last": now}
            _write_json_file(_OUTAGE_NOW_FILE, state, logger)
            if state["fails"] == _OUTAGE_CONFIRM:
                logger.warning(f"Packet Slapper: the connection looks down (since {_short_time(state['start'], settings)})")
                _publish_outage(settings, logger)
                return "down"
            return None
    text = _fmt_outage(outage, settings)
    logger.warning(f"Packet Slapper: connection is back. {text}")
    _publish_outage(settings, logger)
    style = _discord_style(settings)
    if style == "plain":
        payload = f"\u2705 **Connection is back.** {text}"
    else:
        payload = {"embeds": [{"title": "\u2705 Connection is back", "description": text, "color": 0x2ECC71}]}
    _send(settings, payload, logger, alert=True, held=[{"kind": "outage", "text": text}])
    _notify_json(settings, "outage", logger, text=f"Connection is back. {text}",
                 data=dict(outage, seconds=round(outage["end"] - outage["start"])))
    return outage


def _close_outage(state, end, logger):
    """Record a finished outage and clear the one in progress. Returns it, or None for a blip."""
    _write_json_file(_OUTAGE_NOW_FILE, {}, logger)
    if state.get("fails", 0) < _OUTAGE_CONFIRM:
        return None
    outage = {"start": state["start"], "end": max(end, state["start"])}
    outages = [o for o in _load_outages() if outage["end"] - o["end"] <= _OUTAGE_KEEP] + [outage]
    _write_json_file(_OUTAGE_FILE, outages, logger)
    return outage


def _outage_stats(outages, start, end):
    """{"count", "total", "longest": outage or None} for outages that started in [start, end)."""
    period = [o for o in outages if start <= o["start"] < end]
    longest = max(period, key=lambda o: o["end"] - o["start"]) if period else None
    return {"count": len(period), "total": sum(o["end"] - o["start"] for o in period), "longest": longest}


def _fmt_outage_stats(stats, settings):
    """'2 \u00b7 25m in all \u00b7 longest 15m (Dec 14 02:04)', or 'None'."""
    if not stats["count"]:
        return "None"
    longest = stats["longest"]
    text = f"{stats['count']} \u00b7 {_fmt_duration(stats['total'])} in all"
    if stats["count"] > 1:
        text += f" \u00b7 longest {_fmt_duration(longest['end'] - longest['start'])}"
    return text + f" ({_short_time(longest['start'], settings)})" if stats["count"] == 1 else text


def _describe_outages(settings):
    if not _watch_outages(settings):
        return None
    state = _outage_now()
    if state.get("fails", 0) >= _OUTAGE_CONFIRM:
        return f"\u26a0 Connection down since {_short_time(state['start'], settings)}"
    now = time.time()
    week = [o for o in _load_outages() if now - o["start"] <= 7 * 86400]
    if not week:
        return "No outages in 7 days"
    last = week[-1]
    return (f"{_plural(len(week), 'outage')} in 7 days; last {_short_time(last['start'], settings)} "
            f"({_fmt_duration(last['end'] - last['start'])})")


# Daily summaries, kept 92 days, for the monthly report (the test history keeps 15 days).
_DAILY_FILE = "daily.json"
_DAILY_KEEP_DAYS = 92
_PLAN_MET_SHARE = 0.8      # a test 'meets the plan' at 80% of it or more


def _record_day(entry, settings, logger):
    """Add one test (or a skip or failure) to its day's totals, in your timezone."""
    tz = _tz(settings)
    day = datetime.fromtimestamp(entry["at"], tz).date().isoformat()
    plan = _plan(settings, logger)
    with _history_lock:
        days = _read_json_file(_DAILY_FILE, {})
        d = days.setdefault(day, {})
        if entry.get("skipped"):
            d["skipped"] = d.get("skipped", 0) + 1
        elif not entry.get("ok"):
            d["failed"] = d.get("failed", 0) + 1
        else:
            d["tests"] = d.get("tests", 0) + 1
            if entry.get("alerts"):
                d["alerts"] = d.get("alerts", 0) + 1
            for key in ("down", "up", "ping", "loss"):
                v = entry.get(key)
                if isinstance(v, (int, float)):
                    s = d.setdefault(key, [0, 0.0, v, v])   # count, sum, low, high
                    s[0] += 1
                    s[1] += v
                    s[2] = min(s[2], v)
                    s[3] = max(s[3], v)
            for key, plan_key in (("down", "download"), ("up", "upload")):
                v = entry.get(key)
                if plan.get(plan_key) and isinstance(v, (int, float)):
                    met = d.setdefault(f"{key}_met", [0, 0])  # tests, tests at 80% of plan or more
                    met[0] += 1
                    met[1] += 1 if v >= plan[plan_key] * _PLAN_MET_SHARE else 0
            part = str(_day_part(entry["at"], tz)[0])
            p = d.setdefault("parts", {}).setdefault(part, [0, 0.0, 0.0])
            if isinstance(entry.get("down"), (int, float)) and isinstance(entry.get("up"), (int, float)):
                p[0] += 1
                p[1] += entry["down"]
                p[2] += entry["up"]
        keep = sorted(days)[-_DAILY_KEEP_DAYS:]
        _write_json_file(_DAILY_FILE, {k: days[k] for k in keep}, logger)


def _remember(entry, settings, logger):
    """Save a test to the history and to its day's totals."""
    _add_to_history(entry, logger)
    try:
        _record_day(entry, settings, logger)
    except Exception:
        logger.debug("Packet Slapper: could not update the daily summary", exc_info=True)


def _month_start(epoch, tz):
    local = datetime.fromtimestamp(epoch, tz)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _prev_month(month_start):
    from datetime import timedelta
    return (month_start - timedelta(days=1)).replace(day=1)


def _next_month(month_start):
    from datetime import timedelta
    return (month_start + timedelta(days=32)).replace(day=1)


def _monthly_summary(days, outages, month_start):
    """Everything the monthly report shows, for the month starting at month_start (a datetime)."""
    end = _next_month(month_start)
    prefix = month_start.strftime("%Y-%m-")
    month = [d for day, d in days.items() if day.startswith(prefix)]
    m = {"tests": sum(d.get("tests", 0) for d in month), "failed": sum(d.get("failed", 0) for d in month),
         "skipped": sum(d.get("skipped", 0) for d in month), "alerts": sum(d.get("alerts", 0) for d in month),
         "days": len(month), "label": month_start.strftime("%B %Y")}
    for key in ("down", "up", "ping", "loss"):
        stats = [d[key] for d in month if key in d]
        n = sum(s[0] for s in stats)
        if n:
            m[key] = {"avg": sum(s[1] for s in stats) / n, "low": min(s[2] for s in stats),
                      "high": max(s[3] for s in stats)}
    for key in ("down", "up"):
        met = [d[f"{key}_met"] for d in month if f"{key}_met" in d]
        n = sum(x[0] for x in met)
        if n:
            m[f"{key}_met"] = round(100 * sum(x[1] for x in met) / n)
    parts = {}
    for d in month:
        for part, (n, down, up) in (d.get("parts") or {}).items():
            p = parts.setdefault(int(part), [0, 0.0, 0.0])
            p[0] += n
            p[1] += down
            p[2] += up
    slow = None
    usable = {part: p for part, p in parts.items() if p[0] >= _SLOW_MIN_TESTS}
    if len(usable) >= 2:
        slow = []
        for i, key in ((1, "down"), (2, "up")):
            avgs = {part: p[i] / p[0] for part, p in usable.items()}
            low, best = min(avgs, key=avgs.get), max(avgs, key=avgs.get)
            if avgs[best] > 0 and avgs[low] < avgs[best] * _SLOW_SHARE:
                by_hour = {p[0]: p for p in _DAY_PARTS}
                slow.append({"key": key, "slow": (by_hour[low], avgs[low]), "best": (by_hour[best], avgs[best])})
    m["slow"] = slow
    m["outages"] = _outage_stats(outages, month_start.timestamp(), end.timestamp())
    return m


def _monthly_payload(m, style, settings, logger):
    """The monthly report post."""
    title = f"Monthly report \u00b7 {m['label']}"
    if not m["tests"] and not m["failed"]:
        text = "No tests ran last month."
        if style == "plain":
            return f"**{title}**\n{text}"
        return {"embeds": [{"title": title, "description": text, "color": 0x9B59B6}]}

    def speed(key, plan_key):
        v = m.get(key)
        if not v:
            return "No results"
        text = f"avg {v['avg']:.0f} Mbps\nlow {v['low']:.0f} \u00b7 high {v['high']:.0f}"
        if m.get(f"{key}_met") is not None:
            text += f"\n{_plan_bar(m[f'{key}_met'])}\n{round(100 * _PLAN_MET_SHARE)}% of plan in {m[f'{key}_met']}% of tests"
        return text
    ping, loss = m.get("ping"), m.get("loss")
    tests = f"{m['tests']} run"
    extra = " \u00b7 ".join(x for x in (f"{m['skipped']} skipped" if m["skipped"] else "",
                                        f"{m['failed']} failed" if m["failed"] else "") if x)
    alerts = f"{_plural(m['alerts'], 'test')} with alerts" if m["alerts"] else "None"
    outages = _fmt_outage_stats(m["outages"], settings) if _watch_outages(settings) else None
    slow = None if m["slow"] is None else ("\n".join(_fmt_slow(i) for i in m["slow"]) or "No time of day stands out")
    cap = _capacity(m["down"]["avg"] if m.get("down") else None, m["up"]["avg"] if m.get("up") else None,
                    _stream_mbps(settings, logger))

    if style == "plain":
        lines = [f"**{title}**",
                 f"> Download: {speed('down', 'download').replace(chr(10), ' · ')}",
                 f"> Upload: {speed('up', 'upload').replace(chr(10), ' · ')}"]
        if ping:
            lines.append(f"> Ping: avg {ping['avg']:.1f} ms (low {ping['low']:.0f}, high {ping['high']:.0f})")
        if loss:
            lines.append(f"> Packet loss: avg {loss['avg']:.1f}%")
        lines.append(f"> Tests: {tests}" + (f" ({extra})" if extra else ""))
        lines.append(f"> Alerts: {alerts}")
        if outages:
            lines.append(f"> Outages: {outages}")
        if cap:
            lines.append(f"> Room for: {_fmt_capacity(cap)}")
        if slow:
            lines.append(f"> When it's slowest: {slow.replace(chr(10), '; ')}")
        return _clip("\n".join(lines), 1990)

    fields = [
        {"name": _label("download", "Download"), "value": speed("down", "download"), "inline": True},
        {"name": _label("upload", "Upload"), "value": speed("up", "upload"), "inline": True},
        {"name": _label("ping", "Ping"),
         "value": f"avg {ping['avg']:.1f} ms\nlow {ping['low']:.0f} \u00b7 high {ping['high']:.0f}" if ping else "No results",
         "inline": True},
        {"name": _label("loss", "Packet loss"), "value": f"avg {loss['avg']:.1f}%" if loss else "Not reported", "inline": True},
        {"name": _label("tests", "Tests"), "value": tests + (f"\n{extra}" if extra else ""), "inline": True},
        {"name": _label("alerts", "Alerts"), "value": alerts, "inline": True},
    ]
    for field in fields:
        field["value"] += "\n\u200b"
    if outages:
        fields.append({"name": _label("outage", "Outages"), "value": outages, "inline": False})
    if cap:
        fields.append({"name": _label("capacity", "Room for"), "value": _fmt_capacity(cap, "\n"), "inline": False})
    if slow:
        fields.append({"name": _label("slowest", "When it's slowest"), "value": _clip(slow, 900), "inline": False})
    return {"embeds": [{"title": title, "color": 0x9B59B6, "fields": fields,
                        "footer": {"text": m["label"]}}]}


_MONTHLY_SENT_KEY = "packet_slapper:monthly_sent"
_MONTHLY_TRY_KEY = "packet_slapper:monthly_try"
_MONTHLY_SENT_FILE = "monthly_sent"
_local_monthly = {}


def _next_monthly(settings, now=None):
    from datetime import timedelta
    now = now or time.time()
    due = _month_start(now, _tz(settings)) + timedelta(hours=_WEEKLY_HOUR)
    return due if due.timestamp() > now else _next_month(due.replace(hour=0)) + timedelta(hours=_WEEKLY_HOUR)


def _monthly_tick(settings, logger, client, now=None):
    """Post last month's report on the 1st from 09:00, once. A failed post is tried again
    at most once an hour."""
    from datetime import timedelta
    if not settings.get("monthly_report", False):
        return False
    if not _anywhere_to_post(settings):
        return False
    tz = _tz(settings)
    now = now or time.time()
    this_month = _month_start(now, tz)
    if now < (this_month + timedelta(hours=_WEEKLY_HOUR)).timestamp():
        return False
    last_month = _prev_month(this_month)
    marker = last_month.strftime("%Y-%m")
    if _sent_marker(client, _MONTHLY_SENT_KEY, _MONTHLY_SENT_FILE, _local_monthly) == marker:
        return False
    if not _claim_try(client, _MONTHLY_TRY_KEY, marker, _local_monthly, now, _WEEKLY_RETRY_SECONDS):
        return False
    summary = _monthly_summary(_read_json_file(_DAILY_FILE, {}), _load_outages(), last_month)
    payload = _monthly_payload(summary, _discord_style(settings), settings, logger)
    text = _monthly_payload(summary, "plain", settings, logger)
    if _post_everywhere(settings, payload, logger, "monthly_report", text, summary):
        _mark_sent(client, _MONTHLY_SENT_KEY, _MONTHLY_SENT_FILE, _local_monthly, marker, logger)
        logger.info(f"Packet Slapper: posted the monthly report for {summary['label']}")
        return True
    logger.warning("Packet Slapper: couldn't post the monthly report; trying again within the hour")
    return False


def _get_recheck(logger):
    client = _get_redis_client(logger)
    if client is not None:
        pending = _redis_get_json(client, _RECHECK_KEY)
        if isinstance(pending, dict):
            return pending
    return dict(_local_recheck) or None


def _set_recheck(logger, pending):
    _local_recheck.clear()
    if pending:
        _local_recheck.update(pending)
    client = _get_redis_client(logger)
    if client is None:
        return
    try:
        if pending:
            client.set(_RECHECK_KEY, json.dumps(pending), ex=_RECHECK_TTL)
        else:
            client.delete(_RECHECK_KEY)
    except Exception:
        logger.debug("Packet Slapper: could not save the pending recheck", exc_info=True)


def _format_popup_message(s):
    """Short one-line summary for the Dispatcharr notification popup.

    The popup doesn't grow to fit, so it only carries what you need at a glance;
    the full details are in the Discord post and in the log line from
    _format_ui_message.
    """
    parts = [
        f"\u2193 {s['download_mbps']} Mbps",
        f"\u2191 {s['upload_mbps']} Mbps",
        f"Ping {s['latency_ms']} ms",
        f"Loss {_fmt_loss(s['packet_loss'])}",
        f"Jitter {s['jitter_ms']} ms",
    ]
    down, up = s.get("download_latency_ms"), s.get("upload_latency_ms")
    if down is not None and up is not None:
        parts.append(f"Loaded {down:.0f}/{up:.0f} ms")  # download/upload, rounded to fit the popup
    elif down is not None or up is not None:
        arrow, value = ("\u2193", down) if down is not None else ("\u2191", up)
        parts.append(f"Loaded {arrow} {value:.0f} ms")
    if s.get("bufferbloat_grade"):
        parts.append(f"Bloat {s['bufferbloat_grade']}")
    if s.get("server_location") and s["server_location"] != "Unknown Location":
        parts.append(f"Host: {s['server_location']}")
    if s.get("exit_ip"):
        parts.append(f"Source: {s['exit_ip']}")  # the public IP the test went out through
    if s.get("exit_ip_was"):
        parts.append(f"New exit IP (was {s['exit_ip_was']})")
    if s.get("buffering"):
        parts.append(f"Buffering {s['buffering'].split(' (')[0]}")  # count only: the popup is short
    if s.get("vs_usual"):
        parts.append("Unusual: " + ", ".join(short for short, _ in s["vs_usual"]))
    if _fmt_plan_share(s):
        parts.append(_fmt_plan_share(s))
    if s.get("dispatcharr_traffic"):
        parts.append(_fmt_traffic(s["dispatcharr_traffic"], short=True))
    return " | ".join(parts)


def _format_ui_message(s):
    """Full one-line summary, written to the Dispatcharr log for every run.

    Fields are separated with ' | ' and the numbers you care about come first.
    """
    parts = [
        f"\u2193 {s['download_mbps']} Mbps{_plan_suffix(s, 'download')}",
        f"\u2191 {s['upload_mbps']} Mbps{_plan_suffix(s, 'upload')}",
        f"Ping {s['latency_ms']} ms (jitter {s['jitter_ms']} ms)",
    ]
    loaded = _fmt_loaded(s)
    if loaded:
        parts.append(f"Loaded ping {loaded}")
    if _fmt_bloat(s):
        parts.append(f"Bufferbloat {_fmt_bloat(s)}")
    parts += [
        f"Loss {_fmt_loss(s['packet_loss'])}",
        f"{s['server_name']}, {s['server_location']}",
        f"ISP: {s['isp']}",
    ]
    if s.get("exit_ip"):
        parts.append(f"Exit IP {s['exit_ip']}" + (f" (was {s['exit_ip_was']})" if s.get("exit_ip_was") else ""))
    if s["distance"] != "N/A":
        parts.append(s["distance"])
    if s.get("buffering"):
        parts.append(f"Buffering {s['buffering']}")
    if s.get("dispatcharr_traffic"):
        parts.append(f"Dispatcharr during this test: {_fmt_traffic(s['dispatcharr_traffic'])}")
    if s.get("usual"):
        unusual = "; ".join(short for short, _ in s.get("vs_usual") or [])
        parts.append(f"Usual {_fmt_usual(s['usual'])}" + (f" ({unusual})" if unusual else ""))
    if s.get("capacity"):
        parts.append(f"Room for {_fmt_capacity(s['capacity'])}")
    parts.append(s["time_local"])
    if s.get("result_url"):
        parts.append(s["result_url"])
    return " | ".join(parts)


def _plan_suffix(s, key):
    """' (90% of plan)', or '' without a plan figure."""
    pct = _pct_of_plan(s.get(f"{key}_mbps"), (s.get("plan") or {}).get(key))
    return f" ({pct}% of plan)" if pct is not None else ""


def _discord_style(settings):
    return "plain" if str(settings.get("discord_style") or "embed").lower() == "plain" else "embed"


def _format_discord_message(s, include_ip=False):
    """Classic plain-text Discord message."""
    lines = [
        "**Packet Slapper speedtest**",
        f"> Server: {s['server_name']} ({s['server_location']}, {s['server_country']})",
        f"> Host: {s['server_host']}",
        f"> ISP: {s['isp']}" + (f" (`{s['exit_ip']}`)" if include_ip and s.get("exit_ip") else "")
        + (f" \u2014 {_exit_change_text(s, include_ip)}" if s.get("exit_ip_was") else ""),
        f"> Time: {s['time_display']}",
        f"> Latency: `{s['latency_ms']} ms` (Jitter: {s['jitter_ms']} ms)"
        + (f"\n> Loaded latency: {_fmt_loaded(s)}" if _fmt_loaded(s) else "")
        + (f"\n> Bufferbloat: {_grade_dot(s['bufferbloat_grade'])} {_fmt_bloat(s)}" if _fmt_bloat(s) else ""),
        f"> Download: `{s['download_mbps']} Mbps`{_plan_suffix(s, 'download')}",
        f"> Upload: `{s['upload_mbps']} Mbps`{_plan_suffix(s, 'upload')}",
        f"> Packet Loss: `{_fmt_loss(s['packet_loss'], ' ')}`",
    ]
    if s["distance"] != "N/A":
        lines.append(f"> Distance: {s['distance']}")
    if s.get("buffering"):
        lines.append(f"> Buffering: {s['buffering']}")
    if s.get("dispatcharr_traffic"):
        lines.append(f"> Dispatcharr during this test: {_fmt_traffic(s['dispatcharr_traffic'])}")
    if s.get("capacity"):
        lines.append(f"> Room for: {_fmt_capacity(s['capacity'])}")
    if s.get("usual"):
        lines.append(f"> Compared with usual: {_usual_text(s, ' · ')}")
    if s.get("result_url"):
        lines.append(f"> Result: <{s['result_url']}>")  # <...> stops Discord adding a preview card
    return "\n".join(lines)


def _plan_line(s, key):
    """'90% of plan' on its own line under a speed in a narrow embed field, or ''."""
    pct = _pct_of_plan(s.get(f"{key}_mbps"), (s.get("plan") or {}).get(key))
    return f"\n{_plan_bar(pct)}\n{pct}% of plan" if pct is not None else ""


def _loaded_short(s):
    """'↓ 108 · ↑ 17 ms' (whole ms, for a narrow field), or None."""
    down, up = s.get("download_latency_ms"), s.get("upload_latency_ms")
    parts = []
    if down is not None:
        parts.append(f"\u2193 {down:.0f}")
    if up is not None:
        parts.append(f"\u2191 {up:.0f}")
    return " \u00b7 ".join(parts) + " ms" if parts else None


# Labels in Discord posts. Plain text symbols that Discord shows as text, not as colored
# emoji (checked in a real post), so the card looks like one set of line icons.
_SYM = {
    "download": "\u2193", "upload": "\u2191", "ping": "\u25f7", "jitter": "\u223f",
    "loss": "\u2298", "loaded": "\u29d6", "bloat": "\u224b", "server": "\u2316",
    "isp": "\u2295", "new_ip": "\u21bb", "buffering": "\u25d4", "traffic": "\u21f5",
    "usual": "\u25a4", "result": "\u2197", "tests": "\u2261", "alerts": "\u25ce", "slowest": "\u2299",
    "outage": "\u2297", "capacity": "\u229e",
}
# Discord turns these into colored emoji; in posts they become plain arrows like the rest.
_DISCORD_ARROWS = str.maketrans({"\u2b07": "\u2193", "\u2b06": "\u2191"})
_DISCORD_MAX_CONTENT = 2000
_LOGO_URL = "https://raw.githubusercontent.com/write-erase/packet-slapper/main/logo.png"
_PLAN_BAR_CELLS = 10


def _label(key, text):
    """'↓ Download': the symbol, a wider space (Discord keeps it) and the label."""
    return f"{_SYM[key]}\u2002{text}"


def _grade_dot(grade):
    """Green for A+ to B, yellow for C, red for D and F."""
    if grade in ("A+", "A", "B"):
        return "\U0001f7e2"
    return "\U0001f7e1" if grade == "C" else "\U0001f534"


def _plan_bar(pct):
    """'▰▰▰▰▰▰▰▰▰▱' for 90% (full at 100% or more)."""
    filled = max(0, min(_PLAN_BAR_CELLS, round(pct / 100 * _PLAN_BAR_CELLS)))
    return "\u25b0" * filled + "\u25b1" * (_PLAN_BAR_CELLS - filled)


def _dress_for_discord(payload):
    """Every Discord post goes out as Packet Slapper, with its logo: as the poster's
    picture, and on embeds as the author line, a thumbnail and the footer icon, with the
    version in the footer and a timestamp Discord shows in each reader's own time. Emoji
    arrows become plain ones to match the other symbols."""
    version = _MANIFEST.get("version", "")
    body = {"content": payload} if isinstance(payload, str) else json.loads(json.dumps(payload))
    body.setdefault("username", "Packet Slapper")
    body.setdefault("avatar_url", _LOGO_URL)
    body["allowed_mentions"] = {"parse": []}  # nothing in a post can ping anyone
    if isinstance(body.get("content"), str):
        # Discord rejects a message over 2,000 characters, so a long one is shortened instead.
        body["content"] = _clip_lines(body["content"].translate(_DISCORD_ARROWS), _DISCORD_MAX_CONTENT)
    for embed in body.get("embeds") or []:
        for key in ("title", "description"):
            if isinstance(embed.get(key), str):
                embed[key] = embed[key].translate(_DISCORD_ARROWS)
        for field in embed.get("fields") or []:
            field["name"] = str(field.get("name", "")).translate(_DISCORD_ARROWS)
            field["value"] = str(field.get("value", "")).translate(_DISCORD_ARROWS)
        embed.setdefault("author", {"name": "Packet Slapper", "icon_url": _LOGO_URL})
        embed.setdefault("thumbnail", {"url": _LOGO_URL})
        footer = dict(embed.get("footer") or {})
        brand = f"Packet Slapper {version}".strip()
        text = str(footer.get("text") or "").translate(_DISCORD_ARROWS)
        footer["text"] = _clip(f"{brand} \u00b7 {text}" if text else brand, 2000)
        footer["icon_url"] = _LOGO_URL
        embed["footer"] = footer
        embed.setdefault("timestamp", datetime.now(timezone.utc).isoformat())
    return body


def _discord_embed(s, include_ip=False):
    """Discord embed. Every inline field holds one short value so the rows line up
    (speeds and ping, then jitter, loss and loaded ping); server, ISP and the result
    link get full-width lines below, where longer text has room."""
    fields = [
        {"name": _label("download", "Download"), "value": f"{s['download_mbps']} Mbps{_plan_line(s, 'download')}", "inline": True},
        {"name": _label("upload", "Upload"), "value": f"{s['upload_mbps']} Mbps{_plan_line(s, 'upload')}", "inline": True},
        {"name": _label("ping", "Ping"), "value": f"{s['latency_ms']} ms", "inline": True},
        {"name": _label("jitter", "Jitter"), "value": f"{s['jitter_ms']} ms", "inline": True},
        {"name": _label("loss", "Packet loss"), "value": _fmt_loss(s['packet_loss'], ' '), "inline": True},
    ]
    loaded = _loaded_short(s)
    if loaded:
        fields.append({"name": _label("loaded", "Loaded ping"), "value": loaded, "inline": True})
    for field in fields:
        field["value"] += "\n\u200b"  # a blank line under each row of columns, for breathing room
    if s.get("bufferbloat_grade"):
        fields.append({"name": _label("bloat", "Bufferbloat"),
                       "value": f"{_grade_dot(s['bufferbloat_grade'])} {s['bufferbloat_grade']} \u00b7 "
                                f"ping rises {s['bufferbloat_ms']:.0f} ms under load",
                       "inline": False})

    where = f"{s['server_location']}, {s['server_country']}"
    server = f"{_clip(s['server_name'], 100)} \u00b7 {_clip(where, 120)}"
    if s["distance"] != "N/A":
        server += f" \u00b7 {s['distance']}"
    if s.get("server_host") and s["server_host"] != "Unknown host":
        server += f"\n{_clip(s['server_host'], 120)}"  # plain text, so it wraps instead of breaking mid-word
    fields.append({"name": _label("server", "Server"), "value": server, "inline": False})

    isp = _clip(s["isp"], 200)
    if include_ip and s.get("exit_ip"):
        isp += f" \u00b7 `{_clip(s['exit_ip'], 60)}`"
    if s.get("exit_ip_was"):
        isp += f"\n{_SYM['new_ip']} {_exit_change_text(s, include_ip)}"
    fields.append({"name": _label("isp", "ISP"), "value": isp, "inline": False})
    if s.get("buffering"):
        fields.append({"name": _label("buffering", "Buffering"), "value": _clip(s["buffering"], 300), "inline": False})
    if s.get("dispatcharr_traffic"):
        fields.append({"name": _label("traffic", "Dispatcharr during this test"),
                       "value": _fmt_traffic(s["dispatcharr_traffic"]), "inline": False})
    if s.get("capacity"):
        fields.append({"name": _label("capacity", "Room for"), "value": _fmt_capacity(s["capacity"], "\n"), "inline": False})
    if s.get("usual"):
        fields.append({"name": _label("usual", "Compared with usual"), "value": _clip(_usual_text(s, "\n"), 500), "inline": False})

    where = _unmd(str(s.get("server_location") or "").split(",")[0].strip())
    footer = f"{_clip(_unmd(s.get('server_name') or ''), 60)}" + (f", {_clip(where, 60)}" if where else "")
    embed = {
        "title": "Speedtest result",
        "color": 0x2ECC71,
        "fields": fields,
        "footer": {"text": footer.strip(", ")},
    }
    if s.get("time_iso"):
        embed["timestamp"] = s["time_iso"]  # Discord shows it in each reader's own time
    if s.get("result_url"):
        embed["url"] = s["result_url"]  # the title links to the result page too
        fields.append({"name": _label("result", "Result"), "value": f"[View on speedtest.net]({s['result_url']})", "inline": False})
    return {"embeds": [embed]}


def _usual_text(s, sep):
    """'Normal · usual ↓ 881 · ↑ 37 Mbps · ping 13 ms', or what's off, then the usual numbers."""
    usual = f"usual {_fmt_usual(s['usual'])}"
    if not s.get("vs_usual"):
        return f"Normal \u00b7 {usual}"
    return sep.join([f"\u26a0 {short}" for short, _ in s["vs_usual"]] + [usual[0].upper() + usual[1:]])


def _exit_change_text(s, include_ip):
    """'New exit IP since the last test' (with the old IP only if IPs may be posted)."""
    if include_ip:
        return f"new exit IP since the last test (was `{_clip(s['exit_ip_was'], 60)}`)"
    return "new exit IP since the last test"


def _discord_include_ip(settings):
    return bool(settings.get("discord_include_exit_ip", False))


def _discord_result_payload(s, style, include_ip=False):
    s = _discord_safe(s)
    return _format_discord_message(s, include_ip) if style == "plain" else _discord_embed(s, include_ip)


def _discord_error_payload(message, style):
    message = _md(message)
    if style == "plain":
        return f"\u274c Speedtest failed: {_clip(message, 1900)}"
    return {"embeds": [{"title": "\u274c Speedtest failed", "description": _clip(message, 1500), "color": 0xE74C3C}]}


def _discord_test_payload(style):
    if style == "plain":
        return "\u2705 Packet Slapper: test message."
    return {"embeds": [{"title": "\u2705 Test message", "description": "Your webhook works.", "color": 0x2ECC71}]}


def _post_to_discord(webhook_url, payload, logger, silent=False):
    """payload: plain string or a Discord webhook JSON dict. silent: no notification
    (Discord's @silent), for quiet hours.

    Returns True if posted, False if the post failed, None if no webhook is set.
    """
    webhook_url = (webhook_url or "").strip()
    if not webhook_url:
        logger.debug("Packet Slapper: no Discord webhook set (optional), skipping post")
        return None
    if not webhook_url.lower().startswith("https://"):
        logger.error("Packet Slapper: the Discord webhook URL must start with https://")
        return False

    body = _dress_for_discord(payload)
    if silent:
        body["flags"] = _SILENT
    req = urllib.request.Request(
        webhook_url,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "User-Agent": _user_agent(),  # Discord's CDN rejects the default Python UA
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - user-supplied webhook, by design
            if _redirected(webhook_url, resp, "Discord webhook", logger):
                return False
        return True
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            _redirected(webhook_url, exc, "Discord webhook", logger)
            return False
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:
            detail = ""
        logger.error(f"Packet Slapper: Discord rejected the post (HTTP {exc.code}) {detail}")
        return False
    except Exception as exc:
        logger.error(f"Packet Slapper: failed to post to Discord: {exc}")
        return False


# JSON webhook: every event as JSON, for Home Assistant, n8n and similar tools. It gets every
# result whatever 'Discord posts' says, and nothing is held back in quiet hours: the body says
# whether it's quiet hours, so the automation can decide.
_JSON_TIMEOUT = 10
_JSON_PRIVATE = ("exit_ip", "exit_ip_was")


def _json_webhook_url(settings):
    return str(settings.get("json_webhook_url") or "").strip()


def _strip_md(text):
    """Discord's plain-text formatting removed: '**bold**', '> ' quotes, `code` and <links>."""
    lines = []
    for line in str(text).split("\n"):
        line = line[2:] if line.startswith("> ") else line
        line = re.sub(r"<(https?://[^>]+)>", r"\1", line.replace("**", "").replace("`", ""))
        lines.append(line)
    return "\n".join(lines)


def _post_json(url, body, logger, secret=""):
    """POST body as JSON. Returns True if it was accepted, False if not, None without a URL."""
    if not url:
        return None
    if not url.lower().startswith(("http://", "https://")):
        logger.error("Packet Slapper: the JSON webhook URL must start with http:// or https://")
        return False
    headers = {"Content-Type": "application/json", "User-Agent": _user_agent()}
    req = urllib.request.Request(url, data=json.dumps(body, default=str).encode("utf-8"),
                                 headers=headers, method="POST")
    if secret:
        # An unredirected header is never passed on to the address a redirect points to.
        req.add_unredirected_header("Authorization", f"Bearer {secret}")
    try:
        with urllib.request.urlopen(req, timeout=_JSON_TIMEOUT) as resp:  # noqa: S310 - user-supplied webhook, by design
            if _redirected(url, resp, "JSON webhook", logger):
                return False
        return True
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            _redirected(url, exc, "JSON webhook", logger)
            return False
        logger.error(f"Packet Slapper: the JSON webhook rejected the post (HTTP {exc.code})")
        return False
    except Exception as exc:
        logger.error(f"Packet Slapper: failed to post to the JSON webhook: {exc}")
        return False


def _redirected(url, resp, what, logger):
    """True, with an error in the log, when a webhook post was redirected somewhere else.
    Python follows a redirect by asking the new address with no body and no secret, so
    nothing was delivered; the URL needs updating to the address it now points to."""
    final = resp.geturl() if hasattr(resp, "geturl") else url
    code = getattr(resp, "code", None) or getattr(resp, "status", None)
    if final == url and not (isinstance(code, int) and 300 <= code < 400):
        return False
    target = urllib.parse.urlsplit(final).hostname or "another address"
    where = "" if final == url else f" to {target}"
    logger.error(f"Packet Slapper: the {what} URL redirects{where}, so nothing was delivered and no secret "
                 "was passed on. Update the URL to the address it redirects to.")
    return True


def _alert_list(alerts):
    return [{"code": code, "short": short, "detail": detail} for code, (short, detail) in (alerts or {}).items()]


def _notify_json(settings, event, logger, text="", data=None, alerts=None, cleared=None):
    """Send one event to the JSON webhook, if one is set. Returns what _post_json does."""
    url = _json_webhook_url(settings)
    if not url:
        return None
    data = json.loads(json.dumps(data or {}, default=str))
    if not _discord_include_ip(settings):
        for key in _JSON_PRIVATE:
            data.pop(key, None)
    body = {
        "source": "packet_slapper",
        "version": _MANIFEST.get("version", ""),
        "event": event,
        "time": datetime.now(timezone.utc).isoformat(),
        "quiet_hours": _in_quiet(settings),
        "text": _strip_md(text),
        "alerts": _alert_list(alerts),
        "cleared": _alert_list(cleared),
        "data": data,
    }
    return _post_json(url, body, logger, str(settings.get("json_webhook_secret") or "").strip())


def _send_test_messages(settings, logger):
    """The Send test message button: a test post to Discord and to the JSON webhook."""
    webhook_url = settings.get("discord_webhook_url", "")
    discord = _post_to_discord(webhook_url, _discord_test_payload(_discord_style(settings)), logger)
    sent = _notify_json(settings, "test_message", logger, text="Packet Slapper: test message.")
    if discord is None and sent is None:
        return {"status": "ok", "message": "No Discord or JSON webhook set. They're optional; results still show in Dispatcharr."}
    if sent is None:
        if discord:
            return {"status": "ok", "message": "Test message sent to Discord"}
        return {"status": "error", "message": "Discord post failed (check the webhook URL; see the Dispatcharr log)"}
    if discord is None:
        if sent:
            return {"status": "ok", "message": "Test message sent to the JSON webhook"}
        return {"status": "error", "message": "JSON webhook post failed (check the URL; see the Dispatcharr log)"}
    if discord and sent:
        return {"status": "ok", "message": "Test message sent to Discord and the JSON webhook"}
    if discord or sent:
        good, bad = ("Discord", "the JSON webhook") if discord else ("the JSON webhook", "Discord")
        return {"status": "partial", "message": f"Test message sent to {good}; {bad} failed (see the Dispatcharr log)"}
    return {"status": "error", "message": "Discord and JSON webhook posts failed (see the Dispatcharr log)"}


def _anywhere_to_post(settings):
    return bool(str(settings.get("discord_webhook_url") or "").strip() or _json_webhook_url(settings))


def _post_everywhere(settings, payload, logger, event, text, data):
    """A summary to Discord and the JSON webhook. True when it reached Discord, or the JSON
    webhook when there's no Discord webhook, so a retry never posts to Discord twice."""
    discord = _send(settings, payload, logger)
    sent = _notify_json(settings, event, logger, text=text, data=data)
    return discord is True or (discord is None and sent is True)


def _get_redis_client(logger):
    """Dispatcharr's shared Redis client, or None if it isn't available."""
    try:
        from core.utils import RedisClient  # type: ignore
        return RedisClient.get_client()
    except Exception:
        logger.debug("Packet Slapper: Dispatcharr's Redis client is unavailable", exc_info=True)
        return None


# The Redis keys Dispatcharr itself uses to track who is connected (the same ones its
# stream-limit check reads in apps/proxy/utils.py), so a viewer counts exactly as long as
# Dispatcharr considers them connected.
# Live TV and catch-up: one set per channel holding the IDs of its connected clients.
# ts_proxy is the module's name in older Dispatcharr versions, live_proxy in newer ones.
_LIVE_PATTERNS = ("live:channel:*:clients", "ts_proxy:channel:*:clients")
_CATCHUP_PATTERNS = ("timeshift:channel:*:clients",)
# VOD: one hash per playback session. It stays around for a while after playback stops
# (so a seek or quick resume can reuse it), so only its active_streams count says whether
# anyone is actually watching. (vod_session_user:* is only a login mapping that expires
# 5 minutes after a session starts, whether or not it's still playing.)
_VOD_PATTERNS = ("vod_persistent_connection:*",)
# DVR recordings in progress, or starting within this many seconds: a speedtest takes up to
# a minute, so one that starts just before a recording could disrupt its first moments.
_RECORDING_LEAD_SECONDS = 180
_RECORDING_DONE = {"completed", "interrupted", "cancelled", "stopped", "failed"}
# Open connections per provider profile. Covers every session type, so it acts as a
# catch-all if a future Dispatcharr version moves the keys above.
_PROVIDER_COUNTER_PATTERNS = ("profile_connections:*",)


def _instance_id():
    """Unique per process, even if workers are forked after this module was imported."""
    return f"{os.getpid()}-{_PROCESS_TOKEN}"


def _s(value):
    return value.decode() if isinstance(value, bytes) else value


def _key_size(client, key):
    """How many entries a session/client key holds (1 for a plain string key)."""
    key_type = _s(client.type(key))
    size_fn = {
        "set": client.scard,
        "hash": client.hlen,
        "list": client.llen,
        "zset": client.zcard,
    }.get(key_type)
    if size_fn:
        return size_fn(key)
    return 1 if key_type == "string" else 0


def _vod_active_streams(client, key):
    """How many streams are actually playing in a VOD session hash (0 when it's idle)."""
    if _s(client.type(key)) != "hash":
        return 0
    try:
        return int(_s(client.hget(key, "active_streams")) or 0)
    except (TypeError, ValueError):
        return 0


def _counter_value(client, key):
    try:
        return int(_s(client.get(key)) or 0)
    except (TypeError, ValueError):
        return 0


def _active_recordings(logger, now=None):
    """IDs of DVR recordings in progress or about to start, from Dispatcharr's schedule.

    A recording also shows up as a live viewer (it streams through Dispatcharr's proxy),
    but only once it has started; this also covers the few minutes before it begins.
    Returns [] if the schedule can't be read.
    """
    try:
        from datetime import timedelta

        from apps.channels.models import Recording  # type: ignore
        from django.utils import timezone as dj_timezone  # type: ignore
    except Exception:
        return []
    try:
        current = now or dj_timezone.now()
        rows = Recording.objects.filter(
            start_time__lte=current + timedelta(seconds=_RECORDING_LEAD_SECONDS),
            end_time__gte=current,
        ).values("id", "custom_properties")
        return [
            row["id"] for row in rows
            if str((row.get("custom_properties") or {}).get("status") or "").lower() not in _RECORDING_DONE
        ]
    except Exception:
        logger.debug("Packet Slapper: could not read the DVR schedule", exc_info=True)
        return []
    finally:
        try:
            from django.db import close_old_connections
            close_old_connections()
        except Exception:
            pass


def _recent_buffering(logger, window=_BUFFERING_WINDOW, now=None):
    """Buffering Dispatcharr logged in the last `window` seconds, from its own event log
    (the 'channel_buffering' system events): (total, [(channel, count), ...] most first),
    or None if the log can't be read.

    Dispatcharr keeps a limited number of recent events (its "max system events" setting),
    so a busy server may only have the last part of the hour; the counts are a floor.
    """
    try:
        from datetime import timedelta

        from core.models import SystemEvent  # type: ignore
        from django.utils import timezone as dj_timezone  # type: ignore
    except Exception:
        return None
    try:
        since = (now or dj_timezone.now()) - timedelta(seconds=window)
        names = list(
            SystemEvent.objects.filter(event_type="channel_buffering", timestamp__gte=since)
            .values_list("channel_name", flat=True)[:_BUFFERING_MAX_EVENTS]
        )
    except Exception:
        logger.debug("Packet Slapper: could not read Dispatcharr's buffering events", exc_info=True)
        return None
    finally:
        try:
            from django.db import close_old_connections
            close_old_connections()
        except Exception:
            pass
    counts = {}
    for name in names:
        key = str(name or "").strip() or "Unknown channel"
        counts[key] = counts.get(key, 0) + 1
    return len(names), sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def _fmt_buffering(total, channels, limit=3):
    """'3× in the last hour (ESPN 2, CNN 1)'."""
    top = ", ".join(f"{_clip(name, 30)} {count}" for name, count in channels[:limit])
    more = f", +{len(channels) - limit} more" if len(channels) > limit else ""
    return f"{total}\u00d7 in the last hour ({top}{more})"


def _check_buffering_alert(settings, logger, client):
    """If Dispatcharr logged at least 'Alert: buffering per hour' buffering events in the
    last hour, log it and post to Discord with the latest speedtest, at most once an hour.
    Returns True if an alert went out."""
    limit = _threshold(settings, "alert_buffering_per_hour", logger)
    if limit is None:
        return False
    buffering = _recent_buffering(logger)
    if not buffering or buffering[0] < limit:
        return False
    now = time.time()
    if client is not None:
        try:
            if not client.set(_BUFFERING_ALERT_KEY, str(now), nx=True, ex=_BUFFERING_WINDOW):
                return False  # already alerted within the hour
        except Exception:
            return False
    total, channels = buffering
    what = _fmt_buffering(total, channels, limit=5)
    what_md = _fmt_buffering(total, [(_md(name), count) for name, count in channels], limit=5)
    last = _load_last_run(logger) or {}
    if last.get("at"):
        age = now - last["at"]
        test = (f"Last speedtest {_short_time(last['at'], settings)} ({_fmt_duration(age)} ago): "
                f"{last.get('detail')}")
        if age > _BUFFERING_WINDOW:
            test += ". That's over an hour old; Run speedtest now checks the connection as it is now."
    else:
        test = "No speedtest yet; Run speedtest now checks the connection."
    logger.warning(f"Packet Slapper: buffering {what} | {test}")
    if _discord_style(settings) == "plain":
        payload = f"\u26a0 **Buffering in Dispatcharr:** {what_md}\n{test}"
    else:
        payload = {"embeds": [{
            "title": "\u26a0 Buffering in Dispatcharr",
            "description": _clip(f"{what_md}\n\n{test}", 1500),
            "color": 0xF39C12,
        }]}
    _send(settings, payload, logger, alert=True, held=[{"kind": "event", "text": f"Buffering in Dispatcharr: {what}"}])
    _notify_json(settings, "buffering", logger, text=f"Buffering in Dispatcharr: {what}\n{test}",
                 data={"count": total, "channels": [{"name": n, "count": c} for n, c in channels],
                       "limit": limit, "last_test": last or None})
    return True


def _detect_activity(logger):
    """
    Return {category: {redis_key: count}} for everything that looks like an
    active viewer, or None if Redis could not be read.

    Reads Redis (shared by all Dispatcharr workers) rather than in-process
    state, so it gives the same answer no matter which worker runs the plugin,
    and it doesn't depend on the ts_proxy -> live_proxy module rename.
    """
    client = _get_redis_client(logger)
    if client is None:
        return None

    claimed = set()

    def collect(patterns, size_fn):
        found = {}
        for pattern in patterns:
            for raw_key in client.scan_iter(match=pattern, count=200):
                key = _s(raw_key)
                if key in claimed:
                    continue
                try:
                    count = size_fn(key)
                except Exception:
                    logger.debug(f"Packet Slapper: could not size Redis key {key}", exc_info=True)
                    continue  # one odd key shouldn't disable detection
                if count > 0:
                    found[key] = count
                    claimed.add(key)
        return found

    try:
        return {
            "live": collect(_LIVE_PATTERNS, lambda k: _key_size(client, k)),
            "vod": collect(_VOD_PATTERNS, lambda k: _vod_active_streams(client, k)),
            "catch-up": collect(_CATCHUP_PATTERNS, lambda k: _key_size(client, k)),
            "provider connections": collect(_PROVIDER_COUNTER_PATTERNS, lambda k: _counter_value(client, k)),
            "recording": {f"recording:{rid}": 1 for rid in _active_recordings(logger)},
        }
    except Exception:
        logger.exception("Packet Slapper: failed reading viewer activity from Redis")
        return None


def _viewer_count(activity):
    """Live + VOD + catch-up sessions in a _detect_activity() result (provider counters and
    recordings excluded: a recording also counts as a live session while it runs)."""
    if not activity:
        return 0
    return sum(sum(keys.values()) for category, keys in activity.items()
               if category not in ("provider connections", "recording"))


def _any_active_streams(logger):
    """True if live, VOD or catch-up playback is in progress.

    If viewers can't be determined, assume idle (and warn) rather than skipping
    every scheduled run forever.
    """
    activity = _detect_activity(logger)
    if activity is None:
        logger.warning("Packet Slapper: could not determine active streams; assuming idle")
        return False
    busy = {category: keys for category, keys in activity.items() if keys}
    if busy:
        logger.info(f"Packet Slapper: active viewers detected: {busy}")
    return bool(busy)


def _log_related_keys(logger, limit=60):
    """Debug aid: log Redis keys that could relate to playback, with type and TTL.

    Only runs with debug logging on: it's six extra keyspace scans and up to 60 log lines.
    """
    try:
        if not logger.isEnabledFor(logging.DEBUG):
            return
    except Exception:
        return
    client = _get_redis_client(logger)
    if client is None:
        return
    seen = set()
    try:
        for pattern in ("*vod*", "*timeshift*", "*catch*", "*client*", "*connection*", "*session*"):
            for raw_key in client.scan_iter(match=pattern, count=200):
                key = _s(raw_key)
                if key in seen:
                    continue
                seen.add(key)
                if len(seen) > limit:
                    logger.debug(f"Packet Slapper: [debug] more than {limit} related keys, stopping list")
                    return
                logger.debug(
                    f"Packet Slapper: [debug] redis key {key} "
                    f"type={_s(client.type(key))} ttl={client.ttl(key)}"
                )
        if not seen:
            logger.debug("Packet Slapper: [debug] no playback-related Redis keys found")
    except Exception:
        logger.exception("Packet Slapper: failed listing related Redis keys")


_CATEGORY_LABELS = {"live": "live", "vod": "VOD", "catch-up": "catch-up"}
# Marks "someone was watching" notes. Not ⚠, which only ever means an alert. The
# trailing U+FE0E asks for the plain text symbol rather than an emoji where fonts allow.
_PLAYING = "\u25b6\ufe0e"
_RECORDING = "\u25cf"  # ● marks DVR recordings


def _describe_active_streams(logger):
    """Result text for the 'Check active streams' button.

    Short enough for the popup; the Redis keys that matched go to the log.
    """
    activity = _detect_activity(logger)
    if activity is None:
        return "Could not read viewer info from Redis; scheduled runs will treat this as idle. See the Dispatcharr log."

    busy = {category: keys for category, keys in activity.items() if keys}
    if busy:
        logger.info(f"Packet Slapper: Check Active Streams matched: {busy}")
    else:
        logger.info("Packet Slapper: Check Active Streams found no active sessions")
    _log_related_keys(logger)

    if not busy:
        return "\u2713 No active sessions | Scheduled tests would run"
    n = _viewer_count(activity)
    parts = []
    if n:
        kinds = [
            f"{sum(busy[c].values())} {label}"
            for c, label in _CATEGORY_LABELS.items() if c in busy
        ]
        parts.append(f"{_PLAYING} {n} active session{'s' if n != 1 else ''} ({', '.join(kinds)})")
    recordings = len(busy.get("recording") or {})
    if recordings:
        parts.append(f"{_RECORDING} {recordings} recording{'s' if recordings != 1 else ''} now or starting soon")
    if not parts:
        parts.append(f"{_PLAYING} Provider connections in use")
    return " | ".join(parts) + " | Scheduled tests would be skipped"


# ---------------------------------------------------------------------------
# Alerts: VPN leak and thresholds
# ---------------------------------------------------------------------------

def _threshold(settings, key, logger):
    """A positive number from an alert setting, or None when it's blank, zero or not a number."""
    raw = settings.get(key)
    if raw in (None, ""):
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        logger.warning(f"Packet Slapper: ignoring alert setting {key}={raw!r} (not a number)")
        return None
    return value if value > 0 else None


def _vpn_check_mode(settings):
    mode = str(settings.get("vpn_check") or "auto").strip().lower()
    return mode if mode in ("auto", "always", "off") else "auto"


def _vpn_seen(logger):
    """What VPN check 'Auto' remembers: {'interface': 'tun0', 'at': ...} once a test used a tunnel."""
    client = _get_redis_client(logger)
    if client is not None:
        seen = _redis_get_json(client, _VPN_SEEN_KEY)
        if isinstance(seen, dict):
            return seen
    return dict(_local_vpn_seen) or None


def _set_vpn_seen(logger, seen):
    _local_vpn_seen.clear()
    if seen:
        _local_vpn_seen.update(seen)
    client = _get_redis_client(logger)
    if client is None:
        return
    try:
        if seen:
            client.set(_VPN_SEEN_KEY, json.dumps(seen))  # no TTL: remembered across restarts
        else:
            client.delete(_VPN_SEEN_KEY)
    except Exception:
        logger.debug("Packet Slapper: could not save the VPN check state", exc_info=True)


def _check_vpn(summary, settings, logger):
    """Return (short, detail) if this test should have gone through a VPN and didn't, else None.

    Auto: once any test has gone through a VPN tunnel, every later test is expected to.
    Always: every test is expected to. Off: never checked (and Auto's memory is cleared).
    A test that doesn't say which interface it used is never an alert.
    """
    mode = _vpn_check_mode(settings)
    via = summary.get("via_vpn")
    if mode == "off":
        if _vpn_seen(logger):
            _set_vpn_seen(logger, None)
        return None
    if via is True:
        _set_vpn_seen(logger, {"interface": summary.get("interface_name"), "at": time.time()})
        return None
    if via is None:
        return None
    seen = _vpn_seen(logger)
    if mode == "auto" and not seen:
        return None  # no VPN so far: nothing to compare against
    used = summary.get("interface_name") or "a regular network connection"
    before = f" Earlier tests went through {seen.get('interface') or 'a VPN tunnel'}." if seen else ""
    return ("VPN off", f"VPN not in use: this test went out through {used}, not a VPN tunnel.{before}")


def _evaluate_alerts(summary, settings, logger):
    """Return {code: (short, detail)} for every alert this result trips, in a fixed order."""
    alerts = {}
    vpn = _check_vpn(summary, settings, logger)
    if vpn:
        alerts["vpn"] = vpn

    def low(code, key, value, short, label, unit):
        limit = _threshold(settings, key, logger)
        if limit is not None and value is not None and value < limit:
            alerts[code] = (f"{short}<{limit:g}", f"{label} {value:g} {unit} is below your {limit:g} {unit} alert.")

    def high(code, key, value, short, label, unit, extra=""):
        limit = _threshold(settings, key, logger)
        if limit is not None and value is not None and value > limit:
            alerts[code] = (f"{short}>{limit:g}{unit}",
                            f"{label} {value:g}{'' if unit == '%' else ' '}{unit} is above your {limit:g}{'' if unit == '%' else ' '}{unit} alert{extra}.")

    low("download", "alert_min_download_mbps", summary.get("download_mbps"), "\u2193", "Download", "Mbps")
    low("upload", "alert_min_upload_mbps", summary.get("upload_mbps"), "\u2191", "Upload", "Mbps")
    high("loss", "alert_max_loss_pct", summary.get("packet_loss"), "Loss", "Packet loss", "%")
    high("loaded", "alert_max_loaded_latency_ms", summary.get("download_latency_ms"), "Loaded", "Loaded ping \u2193", "ms",
         " (bufferbloat, a common cause of buffering)")
    worst = str(settings.get("alert_bufferbloat_worse_than") or "off").strip().upper()
    grade = summary.get("bufferbloat_grade")
    if worst in _GRADE_ORDER and grade in _GRADE_ORDER and _GRADE_ORDER.index(grade) > _GRADE_ORDER.index(worst):
        alerts["bloat"] = (f"Bloat {grade}",
                           f"Bufferbloat grade {grade} (+{summary['bufferbloat_ms']:.0f} ms under load) is worse than "
                           f"your {worst} alert. Smart Queue / SQM on the router usually fixes this.")
    if settings.get("alert_vs_usual", False) and summary.get("vs_usual"):
        alerts["usual"] = (", ".join(short for short, _ in summary["vs_usual"]),
                           " ".join(detail for _, detail in summary["vs_usual"]))
    return alerts


def _load_alert_state(logger):
    client = _get_redis_client(logger)
    if client is not None:
        state = _redis_get_json(client, _ALERT_STATE_KEY)
        if isinstance(state, dict):
            return state
    return dict(_local_alert_state)


def _save_alert_state(logger, alerts, previous):
    """Remember which alerts are active. 'since' is kept while the same alerts continue."""
    if alerts:
        since = previous.get("since") if previous.get("alerts") else None
        state = {"alerts": {code: list(v) for code, v in alerts.items()}, "since": since or time.time()}
    else:
        state = {}
    _local_alert_state.clear()
    _local_alert_state.update(state)
    client = _get_redis_client(logger)
    if client is not None:
        try:
            if state:
                client.set(_ALERT_STATE_KEY, json.dumps(state))
            else:
                client.delete(_ALERT_STATE_KEY)
        except Exception:
            logger.debug("Packet Slapper: could not save the alert state", exc_info=True)


def _discord_post_mode(settings):
    return "alerts" if str(settings.get("discord_post_mode") or "every").lower() == "alerts" else "every"


def _alert_payload(payload, alerts, cleared, style, notes=(), escape=True):
    """Mark a result post as an alert (or a recovery), with any notes (about a recheck) below.
    Returns the payload unchanged when there's nothing to add. escape: Discord Markdown."""
    if not alerts and not cleared and not notes:
        return payload
    md = _md if escape else str
    lines = []
    if alerts:
        lines += [f"\u26a0 {md(detail)}" for _, detail in alerts.values()]
    if cleared:
        names = ", ".join(short for short, _ in cleared.values())  # our own short names
        lines.append(f"\u2705 Back to normal ({names})" if not alerts else f"\u2705 Cleared: {names}")
    lines += list(notes)
    if style == "plain":
        return "\n".join(lines) + "\n" + payload
    embed = dict(payload["embeds"][0])
    if alerts:
        embed["title"] = "\u26a0 Speedtest result"
        embed["color"] = 0xE74C3C if "vpn" in alerts else 0xF39C12  # red for a leak, amber otherwise
    elif cleared:
        embed["title"] = "\u2705 Speedtest result"
    embed["description"] = _clip("\n".join(lines), 1500)
    return {"embeds": [embed]}


def _alert_popup_suffix(alerts, cleared):
    if alerts:
        return " | \u26a0 " + ", ".join(short for short, _ in alerts.values())
    if cleared:
        return " | \u2705 Back to normal"
    return ""


def _apply_recheck(alerts, previous_alerts, settings, logger, manual):
    """Hold back new alerts from a scheduled test until a second test confirms them.

    Returns (alerts to report now, notes for the Discord post, a note for the popup).
    A scheduled test that trips a new alert (other than a VPN leak) starts a recheck in
    5 minutes instead of alerting. The next scheduled test, normally that recheck, reports
    whatever it finds, with a note saying whether it confirmed the first result.
    Run speedtest now always reports at once and leaves a pending recheck alone.
    """
    if manual:
        return alerts, [], ""
    minutes = _RECHECK_DELAY // 60
    pending = _get_recheck(logger)
    if pending:
        _set_recheck(logger, None)
        held = pending.get("codes") or []
        names = ", ".join(pending.get("names") or held)
        if any(code in alerts for code in held):
            logger.info(f"Packet Slapper: recheck confirmed {names}")
            return alerts, [f"\U0001f501 Confirmed by a second test {minutes} minutes after the first"], ""
        logger.info(f"Packet Slapper: recheck looks fine; not alerting on {names}")
        return alerts, [f"\U0001f501 Rechecked: the earlier {names} was a blip"], ""
    if not settings.get("recheck_before_alerting", True):
        return alerts, [], ""
    new = {c: v for c, v in alerts.items() if c not in previous_alerts}
    if not new or not all(code in _RECHECKABLE for code in new):
        return alerts, [], ""
    names = ", ".join(v[0] for v in new.values())
    _set_recheck(logger, {"at": time.time() + _RECHECK_DELAY, "codes": list(new),
                          "names": [v[0] for v in new.values()]})
    logger.info(f"Packet Slapper: {names} on this test; testing again in {minutes} minutes before alerting")
    kept = {c: v for c, v in alerts.items() if c not in new}
    return (kept, [f"\U0001f501 {names} on this test; testing again in {minutes} minutes before alerting"],
            f" | \U0001f501 Rechecking in {minutes} min: {names}")


def _execute_run(settings, logger, manual=False, progress=None):
    progress = progress or (lambda percent, message=None: None)
    prometheus = bool(settings.get("prometheus_enabled", False))
    if not manual and settings.get("skip_if_streaming", True) and _any_active_streams(logger):
        logger.info("Packet Slapper: skipping scheduled run, active streams detected")
        if prometheus:
            _publish_skip(logger)
        _note_skip(logger, settings)
        if _get_recheck(logger):
            _set_recheck(logger, None)
            logger.info("Packet Slapper: recheck skipped (someone is watching); the alert was not sent")
        return {"status": "skipped", "message": "Active streams detected; run skipped"}

    watching_note = ""
    if manual:
        # Run Now isn't skipped, but the user should know a viewer may have noticed, and
        # that the numbers were measured while sharing the connection with them.
        try:
            activity = _detect_activity(logger)
        except Exception:
            activity = None
        if activity and any(activity.values()):
            n = _viewer_count(activity)
            who = f"{n} active session{'s' if n != 1 else ''}" if n else "active provider connections"
            watching_note = f" | {_PLAYING} {who}"

    tz_name = str(settings.get("display_timezone") or _DEFAULT_TIMEZONE).strip()
    style = _discord_style(settings)

    try:
        server_id = _clean_server_id(settings.get("server_id"))
        progress(15, "Testing ping, download and upload (about 30 seconds)")
        before = _traffic_snapshot(logger)
        result = _run_speedtest(logger, server_id, _auto_update(settings))
        traffic = _traffic_during(before, _traffic_snapshot(logger))
        summary = _summarize_result(result, tz_name)
        if traffic:
            summary["dispatcharr_traffic"] = traffic
        _note_exit_change(summary, logger)
        _note_usual(summary, logger)
        plan = _plan(settings, logger)
        if plan:
            summary["plan"] = plan
        capacity = _capacity(summary.get("download_mbps"), summary.get("upload_mbps"), _stream_mbps(settings, logger))
        if capacity:
            summary["capacity"] = capacity
    except Exception as exc:
        logger.error(f"Packet Slapper: speedtest failed: {exc}", exc_info=not isinstance(exc, RuntimeError))
        previous = _load_alert_state(logger)
        previous_alerts = {c: tuple(v) for c, v in (previous.get("alerts") or {}).items()}
        # A failed test can't tell whether the other alerts still apply, so they're kept as they were.
        alerts = dict(previous_alerts)
        alerts["failed"] = ("Test failed", f"Speedtest failed: {_clip(str(exc), 300)}")
        _remember({"at": time.time(), "ok": False}, settings, logger)
        if not manual and _get_recheck(logger):
            _set_recheck(logger, None)  # the failure is reported instead
        if _discord_post_mode(settings) == "every" or "failed" not in previous_alerts:
            held = [] if "failed" in previous_alerts else [{"kind": "alert", "codes": ["failed"], "text": alerts["failed"][1]}]
            _send(settings, _discord_error_payload(str(exc), style), logger, alert=bool(held), manual=manual, held=held)
        _save_alert_state(logger, alerts, previous)
        _notify_json(settings, "test_failed", logger, text=f"Speedtest failed: {_clip(str(exc), 1900)}",
                     data={"error": str(exc), "manual": manual}, alerts=alerts)
        if prometheus:
            _publish_metrics(logger, ok=False, alerts=alerts, settings=settings)
        return {"status": "error", "message": f"\u274c Speedtest failed: {exc}"}

    progress(90, "Checking alerts and sending results")
    buffering = _recent_buffering(logger)
    if buffering and buffering[0]:
        summary["buffering"] = _fmt_buffering(*buffering)
    log_line = _format_ui_message(summary)
    if watching_note:
        log_line += f"{watching_note} during this test, so results may be low and playback may have stuttered"
    logger.info(f"Packet Slapper: {log_line}")  # every run, scheduled or not, lands in the log
    previous = _load_alert_state(logger)
    previous_alerts = {c: tuple(v) for c, v in (previous.get("alerts") or {}).items()}
    alerts = _evaluate_alerts(summary, settings, logger)
    alerts, notes, recheck_note = _apply_recheck(alerts, previous_alerts, settings, logger, manual)
    cleared = {c: v for c, v in previous_alerts.items() if c not in alerts}
    for _, detail in alerts.values():
        logger.warning(f"Packet Slapper: alert: {detail}")
    if cleared and not alerts:
        logger.info("Packet Slapper: all alerts cleared")
    ui_message = (_format_popup_message(summary) + _alert_popup_suffix(alerts, cleared)
                  + recheck_note + watching_note)
    alert_names = [name for name, _ in alerts.values()]
    _remember(dict(_history_entry(summary), alerts=alert_names) if alert_names else _history_entry(summary),
              settings, logger)

    if _discord_post_mode(settings) == "every":
        post = True
    else:
        # Alerts only: once when a problem starts or changes, once when it clears.
        post = (bool(alerts) and set(alerts) != set(previous_alerts)) or (not alerts and bool(previous_alerts))
    posted = None
    if post:
        payload = _discord_result_payload(summary, style, _discord_include_ip(settings))
        new = {c: v for c, v in alerts.items() if c not in previous_alerts}
        held = [{"kind": "alert", "codes": [c], "text": v[1]} for c, v in new.items()]
        posted = _send(settings, _alert_payload(payload, alerts, cleared, style, notes), logger,
                       alert=bool(new or cleared), manual=manual, held=held, cleared=cleared)
    _save_alert_state(logger, alerts, previous)
    plain = _format_discord_message(summary, _discord_include_ip(settings))
    _notify_json(settings, "result", logger, text=_alert_payload(plain, alerts, cleared, "plain", notes, escape=False),
                 data=dict(summary, manual=manual), alerts=alerts, cleared=cleared)
    if posted == "held":
        ui_message += " | Discord: held for the morning (quiet hours)"
    elif posted is True:
        ui_message += " | Discord \u2713"
    elif posted is False:
        ui_message += " | Discord \u2717 (see log)"

    if prometheus and not _publish_metrics(logger, ok=True, summary=summary, alerts=alerts, settings=settings):
        # The test itself worked, so this isn't retried early: that would spend bandwidth on a
        # new test every minute for as long as Redis is down.
        return {"status": "publish_error", "message": ui_message + " | Prometheus \u2717 (see log)",
                "result": summary, "alerts": alert_names}

    # "message" is what Dispatcharr shows in the popup; "result" carries the raw numbers.
    return {"status": "ok", "message": ui_message, "result": summary, "alerts": alert_names}


# Compare-and-act scripts, so a lease is only renewed or removed by the holder that set it,
# even if it expired and someone else took it in between the check and the action.
_REFRESH_IF_OWNER = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_DELETE_IF_OWNER = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _refresh_if_owner(client, key, owner, ttl):
    """Renew `key`'s TTL if `owner` still holds it. True if renewed."""
    try:
        return bool(client.eval(_REFRESH_IF_OWNER, 1, key, owner, int(ttl)))
    except Exception:
        pass
    try:  # Redis without EVAL (rare): non-atomic fallback
        if _s(client.get(key)) == owner:
            client.expire(key, int(ttl))
            return True
    except Exception:
        pass
    return False


def _delete_if_owner(client, key, owner):
    """Delete `key` if `owner` still holds it. True if deleted."""
    try:
        return bool(client.eval(_DELETE_IF_OWNER, 1, key, owner))
    except Exception:
        pass
    try:
        if _s(client.get(key)) == owner:
            client.delete(key)
            return True
    except Exception:
        pass
    return False


class _LeaseKeeper:
    """While a speedtest runs, renew the 'a test is running' slot, so a slow CLI download
    plus a slow test can't outlive it and let a second test start in another process."""

    def __init__(self, client, leader_id=None):
        self.client = client
        self.leader_id = leader_id
        self.owner = _instance_id()
        self._stop = threading.Event()
        self._thread = None

    def _renew(self):
        if _refresh_if_owner(self.client, _RUNNING_KEY, self.owner, _RUN_TTL):
            try:
                self.client.expire(_CURRENT_RUN_KEY, _RUN_TTL)
            except Exception:
                pass
        if self.leader_id and _refresh_if_owner(self.client, _LEADER_KEY, self.leader_id, _LEADER_TTL):
            try:
                self.client.expire(_STATE_KEY, _STATE_TTL)  # keep Status showing "test in progress"
            except Exception:
                pass

    def _loop(self):
        while not self._stop.wait(_KEEPALIVE_SECONDS):
            self._renew()

    def __enter__(self):
        if self.client is not None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="packet-slapper-keepalive")
            self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        return False


def _begin_run(logger, manual=False):
    """Claim the single 'a speedtest is running' slot. Returns (claimed, redis_client)."""
    if not _run_lock.acquire(blocking=False):
        return False, None
    client = _get_redis_client(logger)
    if client is not None:
        try:
            if not client.set(_RUNNING_KEY, _instance_id(), nx=True, ex=_RUN_TTL):
                _run_lock.release()
                return False, None
        except Exception:
            pass  # Redis hiccup: the in-process lock still protects this worker
    current = {"manual": bool(manual), "at": time.time()}
    _local_current_run.clear()
    _local_current_run.update(current)
    _redis_set(client, _CURRENT_RUN_KEY, json.dumps(current), _RUN_TTL)
    return True, client


def _end_run(client):
    _local_current_run.clear()
    if client is not None:
        try:
            client.delete(_CURRENT_RUN_KEY)
        except Exception:
            pass
        _delete_if_owner(client, _RUNNING_KEY, _instance_id())
    _run_lock.release()


def _do_one_run(settings, logger, manual=False, progress=None, leader_id=None):
    """Run (or skip) one speedtest and remember the outcome for Status.

    Blocks for the length of the speedtest (up to SPEEDTEST_TIMEOUT seconds). Called by the
    scheduler service, and by Run speedtest now, which Dispatcharr runs as a background task.
    progress: Dispatcharr's report_progress(percent, message) for Run speedtest now, or None.
    leader_id: for a scheduled run, the scheduler lock to keep renewed while it runs.
    """
    claimed, client = _begin_run(logger, manual)
    if not claimed:
        logger.info("Packet Slapper: a speedtest is already running; not starting another")
        return dict(_BUSY)
    try:
        with _LeaseKeeper(client, leader_id):
            outcome = _execute_run(settings, logger, manual, progress)
    finally:
        _end_run(client)
        try:
            from django.db import close_old_connections
            close_old_connections()
        except Exception:
            pass
    try:
        _record_last_run(logger, outcome, manual)
    except Exception:
        logger.debug("Packet Slapper: could not record last run", exc_info=True)
    return outcome


_BUSY = {"status": "busy", "message": "A speedtest is already running. Try again in a minute."}


def _task_result(outcome):
    """Turn a run's outcome into what Dispatcharr's task popup and run history expect.

    Dispatcharr knows three outcomes: ok (green), partial (yellow) and error (red). A test
    that tripped an alert, couldn't update Prometheus, or found another test running is
    partial; the original outcome stays in "outcome" for the run history's JSON download.
    """
    result = dict(outcome)
    status = outcome.get("status")
    result["outcome"] = status
    if status == "error":
        result["status"] = "error"
    elif status in ("busy", "publish_error") or outcome.get("alerts"):
        result["status"] = "partial"
    else:
        result["status"] = "ok"
    return result


def _run_now(settings, logger, progress, manual=True):
    """Run speedtest now. Dispatcharr runs this as a background task (the action is async),
    shows progress while it runs, and pops up the message when it's done.

    The scheduler queues the same action for scheduled tests (manual=False), so they show
    up in the plugin's run history too, marked as scheduled.
    """
    progress(5, "Starting the speedtest")
    outcome = _do_one_run(settings, logger, manual=manual, progress=progress)
    progress(100, "Done")
    return _task_result(outcome)


def _load_current_run(logger):
    client = _get_redis_client(logger)
    if client is not None:
        current = _redis_get_json(client, _CURRENT_RUN_KEY)
        if isinstance(current, dict):
            return current
    return dict(_local_current_run) or None


def _record_last_run(logger, outcome, manual):
    """Remember the outcome for the Status button.

    Real results (ok / error) are the "last run". A skipped run doesn't replace them:
    it only extends a separate "skipped N times in a row" streak, which a real run resets.
    """
    status = outcome.get("status")
    client = _get_redis_client(logger)
    if status == "skipped":
        previous = _load_skip_streak(logger) or {}
        record = {"at": time.time(), "count": int(previous.get("count") or 0) + 1}
        _local_last_skip.clear()
        _local_last_skip.update(record)
        _redis_set(client, _LAST_SKIP_KEY, json.dumps(record))  # no TTL: survives a stop
        return
    if status in ("ok", "publish_error"):
        r = outcome.get("result") or {}
        detail = f"\u2193 {r.get('download_mbps')} / \u2191 {r.get('upload_mbps')} Mbps"
        if r.get("bufferbloat_grade"):
            detail += f" \u00b7 bloat {r['bufferbloat_grade']}"
        if status == "publish_error":
            detail += " (Prometheus metrics NOT updated)"
    else:
        detail = str(outcome.get("message", ""))[:120]
    record = {"at": time.time(), "status": status, "manual": bool(manual), "detail": detail}
    _local_last_run.clear()
    _local_last_run.update(record)
    _redis_set(client, _LAST_RUN_KEY, json.dumps(record))  # no TTL: survives a stop
    _local_last_skip.clear()  # a real run ends any skip streak
    if client is not None:
        try:
            client.delete(_LAST_SKIP_KEY)
        except Exception:
            logger.debug("Packet Slapper: could not clear the skip streak", exc_info=True)


def _load_skip_streak(logger):
    client = _get_redis_client(logger)
    if client is not None:
        try:
            raw = client.get(_LAST_SKIP_KEY)
            return json.loads(_s(raw)) if raw else None
        except Exception:
            pass
    return dict(_local_last_skip) or None


def _redis_set(client, key, value, ttl=None):
    if client is None:
        return False
    try:
        client.set(key, value, ex=ttl)
        return True
    except Exception:
        return False


def _redis_get_json(client, key):
    if client is None:
        return None
    try:
        raw = client.get(key)
        return json.loads(_s(raw)) if raw else None
    except Exception:
        return None


# Kept out of the Prometheus key: the exit IP travels further there than in the Dispatcharr
# UI, and the rest isn't a single number.
_NOT_IN_METRICS = ("exit_ip", "exit_ip_was", "buffering", "usual", "vs_usual", "plan", "dispatcharr_traffic",
                   "time_iso", "capacity")


_ALERT_CODES = ("vpn", "download", "upload", "loss", "loaded", "bloat", "usual", "failed")


def _outage_metrics(settings):
    """The outage fields for Prometheus, or None when Alert: outages is off."""
    if not _watch_outages(settings):
        return None
    now = time.time()
    state = _outage_now()
    active = state.get("fails", 0) >= _OUTAGE_CONFIRM
    outages = _load_outages()
    last = outages[-1] if outages else None
    return {
        "active": 1 if active else 0,
        "since_timestamp_seconds": state["start"] if active else None,
        "last_7d": sum(1 for o in outages if now - o["start"] <= 7 * 86400),
        "last_duration_seconds": round(last["end"] - last["start"]) if last else None,
        "last_end_timestamp_seconds": last["end"] if last else None,
    }


def _apply_outage_metrics(state, settings):
    outage = _outage_metrics(settings) if settings is not None else None
    if outage is None:
        state.pop("outage", None)
    else:
        state["outage"] = outage


def _publish_outage(settings, logger):
    """Update the outage fields in the Prometheus key when an outage starts or ends. Best effort."""
    if not settings.get("prometheus_enabled", False):
        return
    try:
        client = _get_redis_client(logger)
        if client is None:
            return
        state = _redis_get_json(client, _METRICS_KEY) or {}
        if not isinstance(state, dict):
            state = {}
        _apply_outage_metrics(state, settings)
        client.set(_METRICS_KEY, json.dumps(state, allow_nan=False))
    except Exception as exc:
        logger.debug(f"Packet Slapper: could not publish the outage for Prometheus: {exc}")


def _publish_metrics(logger, ok, summary=None, alerts=None, settings=None):
    """Write this run to the key the Dispatcharr Exporter reads. Returns True once Redis confirms it.

    A failed run only updates the attempt fields, so the last good numbers stay visible
    next to last_attempt_success=0. Retries a couple of times, since the scheduler thread
    is long-lived and its pooled connection can go stale.
    """
    for attempt in range(1, _METRICS_ATTEMPTS + 1):
        try:
            client = _get_redis_client(logger)  # fresh lookup each attempt
            if client is None:
                raise RuntimeError("Redis is unavailable")
            raw = client.get(_METRICS_KEY)  # not _redis_get_json: a failed read must not wipe the last result
            try:
                state = json.loads(_s(raw)) if raw else {}
            except ValueError:
                state = {}  # unreadable leftover: start over rather than fail every run
            if not isinstance(state, dict):
                state = {}
            now = time.time()
            state["last_attempt_timestamp_seconds"] = now
            state["last_attempt_success"] = 1 if ok else 0
            if ok and summary is not None:
                state["last_success_timestamp_seconds"] = now
                # The exit IP stays out of the metrics key: Prometheus data tends to travel
                # further (Grafana, shared dashboards) than the Dispatcharr UI does.
                state["result"] = {k: v for k, v in summary.items() if k not in _NOT_IN_METRICS}
                capacity = summary.get("capacity")
                if capacity:
                    state["result"]["capacity_viewers"] = capacity["viewers"]
                    state["result"]["capacity_streams"] = capacity["streams"]
            if alerts is not None:
                state["alerts"] = {code: 1 if code in alerts else 0 for code in _ALERT_CODES}
            _apply_outage_metrics(state, settings)
            try:
                payload = json.dumps(state, allow_nan=False)
            except ValueError as exc:  # bad data, retrying can't fix it
                logger.warning(f"Packet Slapper: Prometheus metrics not published, result is not JSON-safe: {exc}")
                return False
            client.set(_METRICS_KEY, payload)
            if _redis_get_json(client, _METRICS_KEY) != state:
                raise RuntimeError("read-back did not match what was written")
            return True
        except Exception as exc:
            logger.warning(f"Packet Slapper: could not publish Prometheus metrics (attempt {attempt}/{_METRICS_ATTEMPTS}): {exc}")
            if attempt < _METRICS_ATTEMPTS:
                time.sleep(1)
    return False


def _publish_skip(logger):
    """Record a skipped scheduled run (someone was watching) in the Prometheus key, so alerts can
    tell "not tested because the box was busy" from "tests are failing". Best effort, one try."""
    try:
        client = _get_redis_client(logger)
        if client is None:
            return
        raw = client.get(_METRICS_KEY)
        try:
            state = json.loads(_s(raw)) if raw else {}
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        state["last_skip_timestamp_seconds"] = time.time()
        client.set(_METRICS_KEY, json.dumps(state, allow_nan=False))
    except Exception as exc:
        logger.debug(f"Packet Slapper: could not record the skip for Prometheus: {exc}")


def _publish_state(client, state):
    state["heartbeat_at"] = time.time()
    _redis_set(client, _STATE_KEY, json.dumps(state), _STATE_TTL)


def _acquire_leadership(client, leader_id):
    """True if this scheduler holds (or just took) the scheduler lock."""
    if client is None:
        return True  # can't coordinate without Redis; assume a single process
    try:
        if client.set(_LEADER_KEY, leader_id, nx=True, ex=_LEADER_TTL):
            return True
    except Exception:
        return False
    return _refresh_if_owner(client, _LEADER_KEY, leader_id, _LEADER_TTL)


def _clear_schedule(client, sched, logger):
    """The scheduler was turned off in settings: forget the shared schedule."""
    sched.state.clear()
    if client is not None and _delete_if_owner(client, _LEADER_KEY, sched.leader_id):
        try:
            client.delete(_STATE_KEY)
        except Exception:
            pass
    logger.info("Packet Slapper: scheduler stopped")


def _interval_minutes(settings):
    """Minutes between scheduled runs, or None when the scheduler is off.

    Reads the "Scheduler" dropdown. Installs that saved the older toggle + number
    settings (and haven't touched the dropdown) keep working via the legacy keys.
    """
    choice = settings.get("scheduler_interval")
    if choice in (None, ""):
        if not bool(settings.get("scheduler_enabled", False)):
            return None
        minutes = _num(settings.get("interval_minutes"), _DEFAULT_INTERVAL_MINUTES)
        return max(minutes if minutes > 0 else _DEFAULT_INTERVAL_MINUTES, 1.0)
    if str(choice).strip().lower() == "off":
        return None
    minutes = _num(choice, -1)
    if minutes <= 0:
        return None  # unrecognized value: fail safe (off), don't silently start a schedule
    return max(minutes, 1.0)


_CATCH_UP_SECONDS = 3600  # a set time missed by less than this (e.g. a restart) still runs once


def _run_times(settings):
    """Parse 'Run at' into (sorted [(hour, minute)], [entries that couldn't be read])."""
    times, bad = set(), []
    for part in str(settings.get("run_at_times") or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        hh, _, mm = part.partition(":")
        try:
            h, m = int(hh), int(mm or 0)
        except ValueError:
            bad.append(part)
            continue
        if not (hh.strip().isdigit() and (not mm or mm.strip().isdigit()) and 0 <= h <= 23 and 0 <= m <= 59):
            bad.append(part)
            continue
        times.add((h, m))
    return sorted(times), bad


def _fmt_run_times(times):
    return ", ".join(f"{h:02d}:{m:02d}" for h, m in times)


def _schedule(settings):
    """('every', minutes), ('at', [(h, m), ...]) or None when the scheduler is off."""
    if str(settings.get("scheduler_interval") or "").strip().lower() == "times":
        times, _ = _run_times(settings)
        return ("at", times) if times else None
    minutes = _interval_minutes(settings)
    return ("every", minutes) if minutes is not None else None


def _tz(settings):
    name = str(settings.get("display_timezone") or _DEFAULT_TIMEZONE).strip()
    if ZoneInfo is not None:
        try:
            return ZoneInfo(name)
        except Exception:
            pass
    return timezone.utc


def _slots(times, tz, now):
    """Epoch seconds of every listed time from yesterday to two days ahead, in order."""
    from datetime import timedelta
    today = datetime.fromtimestamp(now, tz).date()
    out = []
    for offset in (-1, 0, 1, 2):
        day = today + timedelta(days=offset)
        for h, m in times:
            out.append(datetime(day.year, day.month, day.day, h, m, tzinfo=tz).timestamp())
    return sorted(out)


def _next_slot(times, tz, now):
    return next(t for t in _slots(times, tz, now) if t > now)


def _prev_slot(times, tz, now):
    past = [t for t in _slots(times, tz, now) if t <= now]
    return past[-1] if past else None


def _test_running(client):
    """True if a speedtest is running in this process or (per Redis) in any other."""
    if _run_lock.locked():
        return True
    if client is not None:
        try:
            return bool(client.get(_RUNNING_KEY))
        except Exception:
            pass
    return False


def _scheduled_run(sched, client, settings, logger, recheck=False):
    """Start one scheduled test. Returns "skipped", "busy", "queued", or a finished run's status.

    The scheduler checks whether anyone is watching (or recording) and whether a test is
    already running, then hands the test to Dispatcharr's task queue as the 'Run speedtest
    now' action, marked scheduled. That puts every scheduled test in the plugin's run history
    next to the manual ones. If the queue can't be used, the test runs right here instead.
    """
    if _watch_outages(settings) and _outage_now().get("fails", 0) >= _OUTAGE_CONFIRM:
        logger.info("Packet Slapper: skipping scheduled run, the connection is down")
        if recheck:
            _set_recheck(logger, None)
        return "down"
    if settings.get("skip_if_streaming", True) and _any_active_streams(logger):
        logger.info("Packet Slapper: skipping scheduled run, active streams detected")
        if settings.get("prometheus_enabled", False):
            _publish_skip(logger)
        _note_skip(logger, settings)
        _record_last_run(logger, {"status": "skipped"}, manual=False)
        if recheck:
            _set_recheck(logger, None)
            logger.info("Packet Slapper: recheck skipped (someone is watching); the alert was not sent")
        return "skipped"
    if _test_running(client):
        logger.info("Packet Slapper: a speedtest is already running; trying again shortly")
        return "busy"
    if sched.dispatch is not None:
        try:
            sched.dispatch("run_now", {"scheduled": True, "recheck": True} if recheck else {"scheduled": True})
            return "queued"
        except Exception as exc:
            logger.warning(f"Packet Slapper: couldn't queue the scheduled test ({exc}); running it here instead")
    outcome = _do_one_run(settings, logger, manual=False, leader_id=sched.leader_id)
    return outcome.get("status") if isinstance(outcome, dict) else None


def _scheduler_tick_at(sched, client, settings, logger, times):
    """One pass of an 'At set times' schedule.

    slot_next is the next set time; it only moves on once that time has been handled, so a
    tick that lands a moment after it can't skip it. pending_at is an earlier one-off run:
    a catch-up after a restart, or a retry after a skip (every 30 minutes) or a busy slot
    (every minute), never later than the next set time.
    """
    state = sched.state
    tz = _tz(settings)
    now = time.time()
    label = f"{_fmt_run_times(times)}|{getattr(tz, 'key', 'UTC')}"
    state.pop("interval_minutes", None)
    state["run_at"] = _fmt_run_times(times)
    if state.get("at_label") != label or not state.get("slot_next"):
        state["slot_next"] = _next_slot(times, tz, now)  # times or timezone changed
        state["at_label"] = label
    slot_next = state["slot_next"]
    pending = state.get("pending_at")
    next_at = min(pending, slot_next) if pending else slot_next

    if next_at <= now:
        state["next_run_at"] = None  # shows "test in progress"
        _publish_state(client, state)
        run_status = None
        try:
            run_status = _scheduled_run(sched, client, settings, logger)
        except Exception:
            logger.exception("Packet Slapper: unhandled error in scheduled run")
        after = time.time()
        state["slot_next"] = _next_slot(times, tz, after)
        if run_status == "busy":
            state["pending_at"] = min(after + _BUSY_RETRY_SECONDS, state["slot_next"])
        elif run_status == "skipped":
            state["pending_at"] = min(after + _SKIP_RETRY_SECONDS, state["slot_next"])
        else:
            state.pop("pending_at", None)
        pending = state.get("pending_at")
        next_at = min(pending, state["slot_next"]) if pending else state["slot_next"]

    state["next_run_at"] = next_at
    _publish_state(client, state)
    return True


def _scheduler_tick(sched, client, settings, logger, holding):
    """One pass of the schedule.

    holding=False on the first pass after this process became the leader (or after the
    scheduler was turned back on): it picks up the schedule a previous leader left in Redis.
    """
    state = sched.state
    kind, value = _schedule(settings) or ("every", _DEFAULT_INTERVAL_MINUTES)

    if not holding:
        # Just became active: pick up the shared schedule if a previous leader left one.
        shared = _redis_get_json(client, _STATE_KEY) or {}
        state.clear()
        state.update({
            "started_at": shared.get("started_at") or time.time(),
            "next_run_at": shared.get("next_run_at"),
            "pid": os.getpid(),
        })
        for key in ("slot_next", "pending_at", "at_label"):
            if shared.get(key) is not None:
                state[key] = shared[key]
        if kind == "at" and not shared:
            # Fresh start: if a set time passed recently and nothing has run since, catch up once.
            now = time.time()
            prev = _prev_slot(value, _tz(settings), now)
            last = _load_last_run(logger) or {}
            if prev is not None and now - prev <= _CATCH_UP_SECONDS and (last.get("at") or 0) < prev:
                state["pending_at"] = now
        what = f"at {_fmt_run_times(value)}" if kind == "at" else f"every {value:g} min"
        logger.info(f"Packet Slapper: scheduler started ({what})")

    if kind == "at":
        return _scheduler_tick_at(sched, client, settings, logger, value)
    for key in ("slot_next", "pending_at", "at_label", "run_at"):
        state.pop(key, None)
    interval_seconds = value * 60
    state["interval_minutes"] = interval_seconds / 60
    now = time.time()
    next_at = state.get("next_run_at")
    if next_at and next_at - now > interval_seconds:  # interval was shortened
        next_at = state["next_run_at"] = now + interval_seconds

    if not next_at or next_at <= now:
        state["next_run_at"] = None  # shows "test in progress"
        _publish_state(client, state)
        run_status = None
        try:
            run_status = _scheduled_run(sched, client, settings, logger)
        except Exception:
            logger.exception("Packet Slapper: unhandled error in scheduled run")
        if run_status == "busy":
            delay = min(_BUSY_RETRY_SECONDS, interval_seconds)
        elif run_status == "skipped":
            delay = min(_SKIP_RETRY_SECONDS, interval_seconds)  # don't lose a whole interval to one evening of TV
        else:
            delay = interval_seconds
        state["next_run_at"] = time.time() + delay

    _publish_state(client, state)
    return True


def _recheck_tick(sched, client, settings, logger):
    """Start a pending recheck once it's due. It's marked started so it's queued only once;
    the test itself clears it when it reports."""
    pending = _get_recheck(logger)
    if not pending or pending.get("started") or (pending.get("at") or 0) > time.time():
        return
    if _test_running(client):
        return  # try again next tick
    _set_recheck(logger, dict(pending, started=time.time()))
    try:
        _scheduled_run(sched, client, settings, logger, recheck=True)
    except Exception:
        logger.exception("Packet Slapper: unhandled error in recheck")


class _Scheduler:
    """The schedule, run as this plugin's persistent service.

    Dispatcharr calls on_leader_acquired in one process and runs serve() on a thread it
    owns. It sets stop_event when the plugin is disabled, reloaded or updated, when
    Dispatcharr shuts down, or when this process loses leadership. Another process then
    becomes the leader and carries on from the schedule kept in Redis.
    """

    def __init__(self, get_settings, logger, dispatch=None):
        self.get_settings = get_settings
        self.logger = logger
        # Dispatcharr's dispatch_scheduled_task: queues a scheduled test as a background task.
        self.dispatch = dispatch
        self.state = {}
        self.running = False
        self.leader_id = f"{_instance_id()}-{uuid.uuid4().hex[:6]}"

    def _read_settings(self):
        try:
            return self.get_settings()
        except Exception:
            self.logger.debug("Packet Slapper: could not read the saved settings", exc_info=True)
            return None

    def serve(self, stop_event):
        logger = self.logger
        logger.info(f"Packet Slapper: scheduler service started (process {os.getpid()})")
        self.running = True
        client = None
        holding = False
        settings = None
        warned = False
        fail_since = None  # a failed settings read only warns if it keeps failing
        prewarmed = False
        standing_by = False
        last_buffering_check = 0.0
        last_outage_check = 0.0
        stop_event.wait(_STARTUP_DELAY)
        try:
            while not stop_event.is_set():
                try:
                    if client is None:
                        client = _get_redis_client(logger)
                    fresh = self._read_settings()
                    if fresh is None:
                        fail_since = fail_since or time.time()
                        if not warned and time.time() - fail_since >= _DB_WARN_AFTER_SECONDS:
                            logger.warning(
                                "Packet Slapper: couldn't read this plugin's saved settings for over "
                                f"{_DB_WARN_AFTER_SECONDS} seconds (is the database reachable?); "
                                "carrying on with the last settings it read"
                            )
                            warned = True
                        if settings is None:
                            stop_event.wait(_TICK_SECONDS)  # nothing to go on yet
                            continue
                    else:
                        settings, fail_since, warned = fresh, None, False

                    if time.time() - last_buffering_check >= _BUFFERING_CHECK_SECONDS:
                        last_buffering_check = time.time()
                        _check_buffering_alert(settings, logger, client)
                        _weekly_tick(settings, logger, client)
                        _monthly_tick(settings, logger, client)
                        _quiet_tick(settings, logger, client)
                    if time.time() - last_outage_check >= _OUTAGE_CHECK_SECONDS:
                        last_outage_check = time.time()
                        _outage_tick(settings, logger)

                    if not prewarmed:
                        prewarmed = True
                        _prewarm_cli(logger, settings)
                        if stop_event.is_set():
                            break

                    if _schedule(settings) is None:
                        if holding:
                            _clear_schedule(client, self, logger)
                            holding = False
                    elif _acquire_leadership(client, self.leader_id):
                        _scheduler_tick(self, client, settings, logger, holding)
                        holding = True
                        _recheck_tick(self, client, settings, logger)
                    elif holding or not standing_by:
                        # Another scheduler holds the lock: leave the schedule to it.
                        self.state.clear()
                        holding, standing_by = False, True
                        logger.info(f"Packet Slapper: another process runs the schedule; "
                                    f"standing by (process {os.getpid()})")
                except Exception:
                    logger.exception("Packet Slapper: scheduler error")
                stop_event.wait(_TICK_SECONDS)
        finally:
            self.running = False
            # Hand the lock over but keep the schedule in Redis, so whoever runs it next
            # carries on from it instead of testing again at once. If nobody does, the state
            # key just expires.
            if holding and client is not None:
                _delete_if_owner(client, _LEADER_KEY, self.leader_id)
            logger.info(f"Packet Slapper: scheduler service stopped (process {os.getpid()})")


def _load_scheduler_state(logger):
    """Return (state or None, shared). shared=False means Redis was unavailable."""
    client = _get_redis_client(logger)
    if client is not None:
        try:
            raw = client.get(_STATE_KEY)
            return (json.loads(_s(raw)) if raw else None), True
        except Exception:
            logger.debug("Packet Slapper: could not read scheduler state from Redis", exc_info=True)
    sched = _active_scheduler
    alive = bool(sched is not None and sched.running and sched.state)
    return (dict(sched.state) if alive else None), False


def _load_last_run(logger):
    client = _get_redis_client(logger)
    if client is not None:
        try:
            raw = client.get(_LAST_RUN_KEY)
            if raw:
                return json.loads(_s(raw))
        except Exception:
            pass
    return dict(_local_last_run) or None


def _fmt_time(epoch, tz_name):
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    try:
        if ZoneInfo is not None:
            dt = dt.astimezone(ZoneInfo(tz_name))
    except Exception:
        pass
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def _fmt_duration(seconds):
    seconds = max(int(seconds), 0)
    hours, rem = divmod(seconds, 3600)
    minutes = rem // 60
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


_LAST_RUN_ICONS = {"ok": "\u2705", "skipped": "\u23ed", "error": "\u274c", "publish_error": "\u26a0"}


def _short_time(epoch, settings):
    """'14:19' for today, 'Nov 13 14:19' for another day, in the display timezone."""
    tz = _tz(settings)
    dt = datetime.fromtimestamp(epoch, tz)
    if dt.date() == datetime.now(tz).date():
        return dt.strftime("%H:%M")
    return f"{dt.strftime('%b')} {dt.day} {dt.strftime('%H:%M')}"


def _every_label(minutes):
    if minutes == 60:
        return "Every hour"
    if minutes > 60 and minutes % 60 == 0:
        return f"Every {minutes / 60:g} h"
    return f"Every {minutes:g} min"


def _describe_scheduler(settings, logger):
    """One short line for the Status popup (which doesn't grow to fit)."""
    enabled = _schedule(settings) is not None
    state, shared = _load_scheduler_state(logger)
    timed = str(settings.get("scheduler_interval") or "").strip().lower() == "times"
    now = time.time()

    parts = []
    if state and enabled:
        if state.get("run_at"):
            what = f"At {state['run_at']}"
        else:
            what = _every_label(state.get("interval_minutes") or _DEFAULT_INTERVAL_MINUTES)
        next_at = state.get("next_run_at")
        if not next_at:
            when = "test in progress"
        elif next_at <= now:
            when = "next run due now"
        else:
            when = f"next {_short_time(next_at, settings)} (in {_fmt_duration(next_at - now)})"
        parts.append(f"{what} \u00b7 {when}")
    elif state:
        parts.append("Scheduler stopping")
    elif enabled:
        parts.append("Scheduler starting")
    elif timed:
        parts.append("Scheduler off ('Run at' has no valid times)")
    else:
        parts.append("Scheduler off")
    if timed:
        _, bad = _run_times(settings)
        if bad:
            parts.append(f"Run at: couldn't read {', '.join(repr(b) for b in bad)} (use 15:00)")

    current = _load_current_run(logger)
    if current:
        kind = "Manual" if current.get("manual") else "Scheduled"
        parts.append(f"{kind} test in progress (started {_short_time(current['at'], settings)})")

    last = _load_last_run(logger)
    if last:
        kind = "manual" if last.get("manual") else "scheduled"
        icon = _LAST_RUN_ICONS.get(last.get("status"), "")
        parts.append(f"Last run {_short_time(last['at'], settings)} ({kind}) {icon} {last.get('detail')}".replace("  ", " "))
    else:
        # The last-run record lives in Redis, which a Dispatcharr restart clears; the history doesn't.
        tested = [h for h in _load_history() if not h.get("skipped")]
        if tested:
            h = tested[-1]
            if h.get("ok") and isinstance(h.get("down"), (int, float)) and isinstance(h.get("up"), (int, float)):
                detail = f"{_LAST_RUN_ICONS['ok']} \u2193 {h['down']:.1f} Mbps / \u2191 {h['up']:.1f} Mbps"
            else:
                detail = _LAST_RUN_ICONS["error"] + " failed"
            parts.append(f"Last test {_short_time(h['at'], settings)} {detail}")
        else:
            parts.append("No runs yet")

    usual = _usual(_load_history())
    if usual:
        failed = f", {usual['failed']} failed" if usual["failed"] else ""
        share = _fmt_plan_share(dict(usual, plan=_plan(settings, logger)))
        share = f", {share}" if share else ""
        parts.append(f"Usual {_fmt_usual(usual)} ({usual['tests']} tests in 7 days{failed}{share})")
        cap = _capacity(usual.get("download"), usual.get("upload"), _stream_mbps(settings, logger))
        if cap:
            parts.append(f"Room for {_fmt_capacity(cap)}")
    else:
        good = sum(1 for h in _load_history() if h.get("ok") and time.time() - h["at"] <= _USUAL_WINDOW)
        parts.append(f"Usual numbers after {_USUAL_MIN_TESTS} tests in 7 days ({good} so far)")

    history = _load_history()
    trend = _trend_text(history)
    if trend:
        parts.append(trend)
    slow = _slow_times(history, _tz(settings))
    if slow is not None:
        parts.append("; ".join(_fmt_slow(i) for i in slow) if slow else "No time of day stands out")
    if settings.get("weekly_summary", False):
        due = _next_weekly(settings)
        parts.append(f"Weekly summary {due.strftime('%a %b')} {due.day} {due.strftime('%H:%M')}")
    if settings.get("monthly_report", False):
        due = _next_monthly(settings)
        parts.append(f"Monthly report {due.strftime('%a %b')} {due.day} {due.strftime('%H:%M')}")
    outages = _describe_outages(settings)
    if outages:
        parts.append(outages)
    quiet = _describe_quiet(settings)
    if quiet:
        parts.append(quiet)

    mtu = _load_mtu(logger)
    if mtu:
        ok = mtu.get("mtu", 0) >= mtu.get("route_mtu", 0)
        mark = "\u2705" if ok else f"\u26a0 set to {mtu.get('suggested') or mtu.get('mtu')}"
        parts.append(f"MTU {mtu.get('route_mtu')} {mark} (checked {_short_time(mtu['at'], settings)})")

    pending = _get_recheck(logger)
    if pending:
        names = ", ".join(pending.get("names") or [])
        when = "running" if pending.get("started") else f"at {_short_time(pending['at'], settings)}"
        parts.append(f"\U0001f501 Recheck {when} ({names})")

    buffering = _recent_buffering(logger)
    if buffering is not None:
        parts.append(f"Buffering {_fmt_buffering(*buffering)}" if buffering[0] else "No buffering in the last hour")

    alert_state = _load_alert_state(logger)
    if alert_state.get("alerts"):
        names = ", ".join(v[0] for v in alert_state["alerts"].values())
        since = f" since {_short_time(alert_state['since'], settings)}" if alert_state.get("since") else ""
        parts.append(f"\u26a0 {names}{since}")

    skips = _load_skip_streak(logger)
    if skips and skips.get("count"):
        n = int(skips["count"])
        parts.append(f"Skipped {n}\u00d7 (someone watching)")

    cli = _installed_cli_version()
    if cli:
        note = f" (updating to {SPEEDTEST_CLI_BASE_VERSION})" if _cli_outdated(cli) else ""
        parts.append(f"Speedtest CLI {cli}{note}")

    if not shared:
        parts.append("(this worker only: Redis unavailable)")
    return " | ".join(parts)


def _icmp_checksum(data):
    if len(data) % 2:
        data += b"\0"
    total = sum(struct.unpack(f"!{len(data) // 2}H", data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return ~total & 0xFFFF


class _PingBlocked(Exception):
    """This container doesn't allow ping sockets."""


def _route_mtu(target):
    """The MTU Linux uses for the route to target: the VPN tunnel's (tun0, wg0) when the
    traffic goes through one. Connecting a UDP socket sends nothing."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((target, 9))
        return int(sock.getsockopt(socket.IPPROTO_IP, _IP_MTU))
    finally:
        sock.close()


def _ping_df(target, size, seq):
    """Send one "don't fragment" ping of `size` bytes (the whole IP packet) and wait for its
    reply. Returns "ok", "lost" or "too_big" (the kernel already knows it can't go)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_ICMP)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EPROTONOSUPPORT):
            raise _PingBlocked() from exc
        raise
    try:
        sock.setsockopt(socket.IPPROTO_IP, _IP_MTU_DISCOVER, _IP_PMTUDISC_DO)
        sock.settimeout(_MTU_TIMEOUT)
        payload = bytes(range(256)) * ((size // 256) + 1)
        payload = payload[: size - _IP_ICMP_HEADERS]
        header = struct.pack("!BBHHH", 8, 0, 0, 0, seq)
        packet = struct.pack("!BBHHH", 8, 0, _icmp_checksum(header + payload), 0, seq) + payload
        try:
            sock.sendto(packet, (target, 0))
        except OSError as exc:
            if exc.errno == errno.EMSGSIZE:
                return "too_big"
            if exc.errno in (errno.EPERM, errno.EACCES):
                return "lost"  # a firewall on this host dropped it
            raise
        deadline = time.time() + _MTU_TIMEOUT
        while time.time() < deadline:
            try:
                reply = sock.recv(65535)
            except socket.timeout:
                return "lost"
            except OSError as exc:
                if exc.errno == errno.EMSGSIZE:
                    return "too_big"  # "fragmentation needed" came back
                raise
            # Ping sockets hand back the ICMP part only: type 0 is an echo reply.
            if len(reply) >= 8 and reply[0] == 0 and struct.unpack("!H", reply[6:8])[0] == seq:
                return "ok"
        return "lost"
    finally:
        sock.close()


def _gets_through(ping, target, size, seq):
    """True if any of a few pings of this size gets an answer. 'too_big' ends it at once."""
    for _ in range(_MTU_TRIES):
        seq[0] = (seq[0] + 1) & 0xFFFF
        outcome = ping(target, size, seq[0])
        if outcome == "ok":
            return True
        if outcome == "too_big":
            return False
    return False


def _find_mtu(target, route_mtu, ping=None, progress=None):
    """The largest packet (bytes, IP headers included) that reaches target and comes back,
    by binary search between _MTU_FLOOR and the route's MTU. None if even the smallest fails."""
    ping = ping or _ping_df
    progress = progress or (lambda percent, message=None: None)
    seq = [0]
    if _gets_through(ping, target, route_mtu, seq):
        return route_mtu  # the usual case: what's configured gets through
    if not _gets_through(ping, target, _MTU_FLOOR, seq):
        return None
    low, high = _MTU_FLOOR, route_mtu - 1  # low gets through; anything above high doesn't
    steps = max(1, (high - low).bit_length())
    done = 0
    while low < high:
        mid = (low + high + 1) // 2
        if _gets_through(ping, target, mid, seq):
            low = mid
        else:
            high = mid - 1
        done += 1
        progress(min(90, 20 + 70 * done // steps), f"Trying {mid}-byte packets")
    return low


def _suggested_mtu(limit):
    """The MTU to set when packets over `limit` are dropped: a little below it, because
    the path can shift (a new VPN server, a new route) and a few bytes too many brings the
    stalls back, while a few bytes fewer costs almost nothing. 1380 -> 1360."""
    suggested = (limit - _MTU_MARGIN) // 10 * 10
    if suggested < _MTU_MIN_SUGGESTED <= limit:
        suggested = _MTU_MIN_SUGGESTED  # 1280 still fits, and IPv6 needs it
    return suggested


def _run_find_mtu(settings, logger, progress=None):
    """The Find MTU action: tries each target until one answers pings, then reports."""
    progress = progress or (lambda percent, message=None: None)
    progress(5, "Checking the connection's MTU")
    for target in _MTU_TARGETS:
        try:
            route_mtu = _route_mtu(target)
        except OSError as exc:
            return {"status": "error", "message": f"Couldn't check the MTU: no route to the internet ({exc})."}
        try:
            progress(10, f"Pinging {target} without fragmenting")
            mtu = _find_mtu(target, route_mtu, progress=progress)
        except _PingBlocked:
            return {"status": "error", "message": (
                "Couldn't check the MTU: this container doesn't allow ping. Docker allows it by "
                "default; check net.ipv4.ping_group_range if you changed it.")}
        except OSError as exc:
            logger.warning(f"Packet Slapper: Find MTU against {target} failed: {exc}")
            continue
        if mtu is not None:
            break
    else:
        return {"status": "error", "message": (
            "Couldn't check the MTU: pings to "
            + " and ".join(_MTU_TARGETS) + " got no answer. Ping may be blocked on the way.")}

    progress(95, "Done")
    if mtu >= route_mtu:
        status, message = "ok", (
            f"\u2705 Largest packet through: {mtu} bytes, the same as this connection's MTU "
            f"({route_mtu}). Nothing to change.")
    else:
        suggested = _suggested_mtu(mtu)
        status, message = "partial", (
            f"\u26a0 Packets over {mtu} bytes are dropped, but this connection's MTU is {route_mtu}. "
            f"Set it to {suggested}, a little below the limit in case the path changes. "
            f"With Gluetun and WireGuard, that's WIREGUARD_MTU={suggested}.")
    logger.info(f"Packet Slapper: Find MTU: {message} (pinged {target})")
    record = {"at": time.time(), "mtu": mtu, "route_mtu": route_mtu}
    if mtu < route_mtu:
        record["suggested"] = _suggested_mtu(mtu)
    _redis_set(_get_redis_client(logger), _MTU_KEY, json.dumps(record))
    _local_mtu.clear()
    _local_mtu.update(record)
    return dict(record, status=status, message=message, target=target)


def _load_mtu(logger):
    client = _get_redis_client(logger)
    if client is not None:
        record = _redis_get_json(client, _MTU_KEY)
        if isinstance(record, dict):
            return record
    return dict(_local_mtu) or None


def _manifest():
    """plugin.json is the single source of truth for name, version and description."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "plugin.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_MANIFEST = _manifest()


_OLD_DISPATCHARR = (
    "Packet Slapper 2.x needs Dispatcharr 0.34.0 or newer. Update Dispatcharr, "
    "or install Packet Slapper 1.3.0, the last version for older Dispatcharr."
)


class Plugin:
    # Read from plugin.json so the two can't drift apart (the cause of the 1.0.3 fix).
    name = _MANIFEST.get("name", "Packet Slapper")
    version = _MANIFEST.get("version", "0.0.0")
    description = _MANIFEST.get("description", "")

    fields = []  # defined in plugin.json; kept here only if you drop the manifest

    # Nothing is started in __init__: Dispatcharr creates this class in every one of its
    # processes. The scheduler starts in on_leader_acquired, in the one process it picks.

    def get_fields(self, context):
        """Settings for Dispatcharr's page. The same as plugin.json, except that once
        'Find servers' has run, 'Speedtest server' becomes a dropdown of what it found.

        Dispatcharr calls this when it loads the plugin (at startup, and on the reload that
        Find servers asks for), so the choices follow the latest search.
        """
        fields = [dict(f) for f in (_MANIFEST.get("fields") or [])]
        try:
            servers = _load_server_list(context.get("data_dir"))
            if not servers:
                return fields
            try:
                saved = _clean_server_id((context.get("settings") or {}).get("server_id"))
            except RuntimeError:
                saved = ""
            return [_server_field(f, servers, saved) if f.get("id") == "server_id" else f for f in fields]
        except Exception:
            return fields  # never let a bad cache file hide the settings

    def on_leader_acquired(self, context):
        """Dispatcharr picked this process to run the schedule (needs persistent_service)."""
        global _active_scheduler
        logger = context.get("logger") or logging.getLogger("plugins.packet_slapper")
        _use_data_dir(context, logger)
        get_settings = context.get("get_settings") or (lambda: dict(context.get("settings") or {}))
        sched = _Scheduler(get_settings, logger, context.get("dispatch_scheduled_task"))
        _active_scheduler = sched
        context["start_service"](sched.serve, name="scheduler")

    def on_leader_lost(self, context):
        """Called after Dispatcharr has stopped the scheduler service in this process."""
        logger = context.get("logger") or logging.getLogger("plugins.packet_slapper")
        logger.info("Packet Slapper: this process no longer runs the schedule")

    def run(self, action: str, params: dict, context: dict):
        settings = context.get("settings", {}) or {}
        logger = context.get("logger") or logging.getLogger("plugins.packet_slapper")
        if "data_dir" not in context:
            # Dispatcharr 0.34 added data_dir along with the scheduler service and async
            # actions this version relies on. Without them the scheduler would never start.
            return {"status": "error", "message": _OLD_DISPATCHARR}
        _use_data_dir(context, logger)

        if action == "run_now":
            progress = context.get("report_progress") or (lambda percent, message=None: None)
            scheduled = bool((params or {}).get("scheduled"))  # queued by the scheduler
            return _run_now(settings, logger, progress, manual=not scheduled)

        if action == "scheduler_status":
            return {"status": "ok", "message": _describe_scheduler(settings, logger)}

        if action == "check_streams":
            return {"status": "ok", "message": _describe_active_streams(logger)}

        if action == "find_servers":
            return _describe_servers(settings, logger)

        if action == "reset_history":
            return _reset_history(logger)

        if action == "find_mtu":
            progress = context.get("report_progress") or (lambda percent, message=None: None)
            return _run_find_mtu(settings, logger, progress)

        if action == "test_webhook":
            return _send_test_messages(settings, logger)

        return {"status": "error", "message": f"Unknown action: {action}"}
