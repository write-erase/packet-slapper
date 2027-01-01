# Changelog

## 2.7.1

- Speedtest CLI 1.3.0 is now the minimum. Ookla released it in December 2026 as the first update since 1.2.0 in 2022, with updated built-in libraries (mbed TLS, libcurl and zlib). Any install on an older CLI, or on one of unknown version, is updated to 1.3.0, even with Keep the Speedtest CLI up to date turned off, and 1.2.0 is no longer downloaded. If the update fails, the old CLI is used until it succeeds on a later test. Every downloaded CLI must now pass a startup check before it replaces the current one.
- Status shows the Speedtest CLI version.
- Fixed: after a Dispatcharr restart, Status said "No runs yet" even when there were tests in the history. It now shows the latest test from the history.
- Status now says "Usual numbers after 5 tests in 7 days", since only tests from the last 7 days count.

## 2.7.0

- More for Prometheus: with Publish results for Prometheus on, Packet Slapper now also stores which alerts are active, the Room for estimate (remote viewers and provider streams), and, with Alert: outages on, whether an outage is in progress, when it started, the outages in the last 7 days and the last one's length. Outage changes are stored as they happen, not only after a test. The Dispatcharr Exporter serves these as metrics once it supports them.

## 2.6.4

- Fixed: a plain-text Discord post longer than Discord's 2,000-character limit was rejected and never appeared. This could happen to a result with several alerts at once. Long posts are now shortened at the last whole line.
- Fixed: the title of the post sent when quiet hours end didn't count buffering alerts. It now counts every alert in the post.

## 2.6.3

- Fixed: with Discord posts set to every result and Hold alerts until morning, results during quiet hours were not posted at all while an alert from earlier was still active. They are now posted silently, as described. Repeated failed tests at night are handled the same way.
- Fixed: an outage could be reported as lasting days if Alert: outages was turned off and on again during it, or if Dispatcharr was stopped during it. Turning the setting off now forgets an outage in progress, and after a gap in the checks, an outage ends at the last check that saw it.

## 2.6.2

- Discord posts can no longer ping anyone: text from outside Packet Slapper, such as a provider's channel name, an Ookla server or ISP name or an error message, could have contained @everyone, @here or a role mention.
- Text from outside Packet Slapper is shown in Discord exactly as written, so it can't add links or formatting to a post. The result link only ever points to a speedtest.net result page.
- The Speedtest CLI now gets only the environment variables it needs (search path, home, language, timezone, and proxy and certificate settings), so Dispatcharr's other variables, such as database passwords and secret keys, stay out of it.
- The JSON webhook secret is never passed on when the webhook URL redirects. A redirected Discord or JSON webhook post now counts as failed, and the log asks you to update the URL.

## 2.6.1

- The outage check now opens its connection with the socket call that Dispatcharr checks against the plugin's permissions, so the plugin catalog's security scan passes. It works exactly as before.

## 2.6.0

- Room for: each result, Status, the weekly summary and the monthly report estimate how many streams the connection can carry, for example "↑ 4 remote viewers · ↓ 91 provider streams at 8 Mbps each, keeping 20% spare". New Stream bitrate (Mbps) setting under Alerts (8 by default; 0 hides it).
- Outages (off by default; turn on Alert: outages under Alerts): every minute Packet Slapper makes a quick connection to 1.1.1.1, 8.8.8.8 and 9.9.9.9 (no test traffic). When none answer for 2 minutes, it records an outage, skips scheduled tests until the connection is back, and then posts "Connection is back" to Discord with how long it was down. Status, the weekly summary and the monthly report show outages.
- New monthly report in Discord (off by default; turn on Monthly report under Discord): on the 1st at 09:00 in your timezone, the past month's averages, lows and highs, how often download and upload reached at least 80% of your plan, outages, failed tests, tests with alerts and when your connection is slowest. Built from daily totals kept for 92 days.
- Quiet hours: new Quiet hours and During quiet hours settings under Discord. During quiet hours, posts go out without a notification, or alerts are held and sent in one post when quiet hours end, showing which have cleared and which are still happening. Tests you start yourself always post normally.
- New JSON webhook (under JSON webhook): sends every event as JSON to Home Assistant, n8n or a similar tool: each result with all its numbers, failed tests, buffering, outages, the weekly summary and the monthly report, plus Send test message. It gets every result whatever Discord posts is set to, nothing is held back during quiet hours, and an optional secret is sent as a Bearer token. The exit IP follows Include exit IP in Discord posts.

## 2.5.0

- Plain arrows (↓ ↑) everywhere: Status, the popup, the log and alerts now use the same arrows as the Discord posts, instead of emoji arrows that some systems draw as colored icons.
- A new look for Discord posts: they appear as Packet Slapper with its logo, and the result card uses a matching set of line symbols instead of emoji (↓ Download, ↑ Upload, ◷ Ping and so on). The bufferbloat grade gets a colored dot (green for A+ to B, yellow for C, red for D and F), and with your plan speeds filled in, each speed gets a bar showing its share of your plan. The footer shows the Packet Slapper version and the server, and Discord shows the test time in each reader's own timezone.
- Tidier action buttons in Dispatcharr: colored by what they do (green to run a test, blue to show information, purple for the diagnostic tools, gray for the Discord test), the same width, and in that order, with shorter descriptions. Status's button is now Show, and Send test message's is now Send.
- New weekly summary in Discord (off by default; turn on Weekly summary under Discord): every Monday at 09:00 in your timezone, the past week's average, lowest and highest download, upload and ping, packet loss, tests run, skipped and failed, alerts, the change from the week before, and when your connection is slowest.
- When it's slowest: Status and the weekly summary point out a time of day when download or upload is at least 20% below the best, such as "Upload is slowest in the evening (6 PM to midnight): 19 Mbps, against 36 Mbps overnight".
- Status shows a trend of the last 24 tests as small bar charts for download and upload.
- New Reset usual numbers button, with a confirmation, to start your usual numbers fresh after changing your plan, ISP or VPN provider.
- Results are now kept for 15 days instead of the last 100 tests, so the weekly summary can compare with the week before.
- Corrected descriptions inside Dispatcharr: Status and Check active streams now describe everything they show, and the Speedtest server and bufferbloat help texts match how the plugin works.

## 2.4.0

- New Find MTU button: finds the largest packet that gets through Dispatcharr's connection (through the VPN, if it uses one) with "don't fragment" pings, and compares it with the connection's MTU. If big packets are being dropped, it suggests an MTU a little below the limit (20 bytes, rounded down), such as WIREGUARD_MTU=1360 for Gluetun when 1380 gets through. Status shows the last result. No new permissions.

## 2.3.0

- Compared with usual: Packet Slapper keeps your last 100 results in its data folder and compares each test with your usual numbers (the median of your good tests from the last 7 days, once there are 5). Anything far off shows in the popup ("Unusual: ⬆ 43% of usual"), in a new Discord line ("📊 Compared with usual"), in the log, and Status shows your usual numbers. New "Alert: far off your usual numbers" setting (off by default). The usual numbers stay out of the Prometheus metrics.
- Compared with your plan: new optional "Internet download speed" and "Internet upload speed" settings (what your plan promises). Each result then shows its share of your plan ("51% of plan") in Discord, the popup and the log, and Status shows your usual numbers as a share of plan.
- Dispatcharr's own traffic during a test: when Dispatcharr was streaming while a test ran, the result shows how much it pulled from providers and sent to viewers outside your network meanwhile ("⬇ 8.1 Mbps from providers · ⬆ 12.4 Mbps to remote viewers"; viewers on your own network don't use your internet connection and aren't counted), in the popup, Discord and the log, so a low result can be told apart from a slow line. Read from Dispatcharr's own stream counters; it stays out of the Prometheus metrics.
- Recheck before alerting (new setting, on by default): when a scheduled test trips a new alert, Packet Slapper tests again 5 minutes later and alerts only if the second test trips it too. The Discord post says whether it was confirmed or a blip, and Status shows a pending recheck. VPN alerts and failed tests are never held back, and Run speedtest now always reports at once.

## 2.2.1

- The "New exit IP" note now also works across a Dispatcharr restart. The last exit IP is kept in the plugin's data folder as well as in Redis, because a new exit IP usually comes with a Gluetun restart, which often restarts Dispatcharr and starts its Redis empty.

## 2.2.0

- New bufferbloat grade, A+ to F, from how much ping rises while the line is busy (the worse of download and upload): A+ up to 5 ms, A up to 30, B up to 60, C up to 200, D up to 400, F above. It shows in the popup ("Bloat C"), the log, Status ("bloat C") and a new Discord line ("🚦 Bufferbloat: C · ping rises 136 ms under load"), and it's included in the Prometheus result. New "Alert: bufferbloat grade worse than" setting.
- Why is it buffering? Packet Slapper now reads Dispatcharr's own log of buffering events. Status and every result show the buffering in the last hour ("Buffering 3× in the last hour (ESPN 2, CNN 1)"), next to the speed numbers, so you can tell whether buffering lines up with your connection. New "Alert: buffering per hour" setting posts to Discord, with the latest speedtest, when buffering keeps happening, at most once an hour. The buffering count stays out of the Prometheus metrics.

## 2.1.0

- Scheduled tests now show up in the plugin's run history, marked as scheduled, next to the Run speedtest now ones, with the full result as a JSON download. The scheduler still decides when to test; the test itself runs on Dispatcharr's task queue. If the queue can't be used, the scheduler runs the test itself as before.
- Scheduled tests also skip while a DVR recording is running or starts within 3 minutes, so a test can't disrupt the start of a recording. Check active streams shows recordings separately ("● 1 recording now or starting soon"), and Status shows "Scheduled test in progress" while one runs.
- When the exit IP differs from the last test's (usually a new VPN server), the result says so: "New exit IP (was …)" in the popup and the log, and "new exit IP since the last test" in Discord. Discord only shows the old IP if "Include exit IP in Discord posts" is on. It's left out of the Prometheus metrics, like the exit IP itself.

## 2.0.1

- Declares the `proxy_internals` capability ("Use live proxy internals"). Packet Slapper has always read Dispatcharr's live-proxy viewer keys in Redis to skip scheduled tests while someone is watching; Dispatcharr now lists that among the permissions you approve. Nothing else changes. Updating asks you to approve this one new item.

## 2.0.0

Needs Dispatcharr 0.34.0 or newer. 1.3.0 is the final release for older Dispatcharr; it stays installable but won't be updated.

After updating from 1.x, restart Dispatcharr once. 1.x ran a scheduler thread in every Dispatcharr process, and a restart makes sure none of them is left running alongside 2.x. (If one is, the shared scheduler lock keeps it from testing on its own schedule.)

- The scheduler now runs as a Dispatcharr-managed background service. Dispatcharr picks one process to run it and stops or moves it cleanly when the plugin is disabled, reloaded or updated, or when Dispatcharr restarts. Packet Slapper no longer starts a thread in every Dispatcharr process. It still keeps its own scheduler lock in Redis, so if two schedulers ever run at once (Dispatcharr's leader lease can briefly overlap), the second stands by instead of testing on its own schedule.
- Run speedtest now uses Dispatcharr's background tasks. Its popup shows progress while the test runs and then the result: green, yellow if an alert tripped (or Prometheus couldn't be updated, or another test was already running), red if the test failed. Each run is kept in the plugin's run history, with the full result as a JSON download. This replaces 1.3's own background thread and notification, and the "Run speedtest now: wait for the result" setting.
- Find servers now turns "Speedtest server ID" into a dropdown of the servers it found, so there's no ID to copy. It saves the list and has Dispatcharr reload the plugin to show it (Dispatcharr only builds dropdown choices when it loads a plugin); the schedule carries on from where it was. Choose "Automatic" to let Ookla pick again. A pinned server that's no longer nearby stays in the list, marked as such.
- Settings are grouped into sections: Schedule and Discord open, and Alerts, Speedtest server and CLI, and Prometheus folded away.
- The Speedtest CLI lives in Dispatcharr's data folder for the plugin (`/data/plugins/_data/packet-slapper`). Updating from 1.x copies the CLI over, so it isn't downloaded again.
- The manifest declares what the plugin needs (manifest version 2), so Dispatcharr shows it for approval when you enable or update the plugin: a background service, background tasks, running the Speedtest CLI, and network access.
- On a Dispatcharr older than 0.34, the buttons say that this version needs 0.34.0 or newer, instead of quietly never running the scheduler.
- README: the loaded latency and skip metrics are served by Dispatcharr Exporter 3.3.0 and later, as `dispatcharr_speedtest_download_latency_ms`, `dispatcharr_speedtest_upload_latency_ms` and `dispatcharr_speedtest_last_skip_timestamp_seconds`.

## 1.3.0

- New VPN check alert (on by default as "Auto"). Every test reports whether it went through a VPN tunnel (like Gluetun's `tun0` or `wg0`), and once tests have used one, a test that doesn't gets a "⚠ VPN off" alert: in the popup, in Status, and as a red Discord post. Nothing to set up and no IP to enter. Without a VPN it never alerts. "Always expect a VPN" alerts from the first test, and "Off" turns it off (and makes Auto forget). It works when Dispatcharr runs on a VPN container's network (like Gluetun) or shares the host's VPN through host networking; a VPN on your router can't be seen from Dispatcharr, so it never alerts there.
- New threshold alerts for download, upload, packet loss and loaded ping (bufferbloat). Each is off until you enter a number. A tripped alert shows in the popup (e.g. "⚠ ⬇<500"), in Status, and in an amber Discord post that says which limit was crossed.
- New "Discord posts" setting. "Every result" (the default, as before) now highlights alerts and notes when they clear. "Only alerts and recoveries" posts once when an alert starts or changes, and once when everything is back to normal, instead of after every test.
- A failed speedtest counts as an alert too, so with "Only alerts and recoveries" you hear about the first failure and about the recovery, not every failed run.
- "Someone was watching" notes now use ▶ instead of ⚠, in the result popup ("▶ 1 active session") and in Check active streams ("▶ 2 active sessions (1 live, 1 VOD) | Scheduled tests would be skipped"), so ⚠ only ever means an alert.
- New "At set times" schedule. Choose it under Scheduler and list times under "Run at" (e.g. `03:00, 15:00`, in your Timezone setting). Each time runs once. If someone is watching, it retries every 30 minutes, but never past the next set time. After a restart shortly after a set time it catches up once. Status shows "At 03:00, 15:00 CST" and the next run, and names any time it couldn't read.
- Run speedtest now no longer holds Dispatcharr's page for the whole test. It starts the test in the background and answers right away. When the test is done, the result pops up in Dispatcharr, using Dispatcharr's own notifications: orange if an alert tripped. It also sits in the notification bell, as one entry that each new result replaces. Status shows "Test in progress (manual, started …)" meanwhile, and results still go to Discord, the log and Status. To get the old behavior, with the numbers in the popup, turn on "Run speedtest now: wait for the result".
- Shorter help text on the alert settings: one note on the first threshold covers the rest, and blank or 0 turns an alert off.
- Status is shorter, in the same style as the popup: "Every hour · next 15:25 (in 58m) | Last run 14:23 (manual) ✅ ⬇ 891.65 / ⬆ 37.94 Mbps", plus "⚠ VPN off since 14:16" and "Skipped 3× (someone watching)" when they apply. Times show without a date when they're today. The colored circle, the scheduler's start time and the Speedtest CLI version are gone (the log still records it whenever a CLI is installed).
- The action buttons are now close to the same width. The plugin can only set button text, so the labels are short single words (Run, Test, Status, Check, Find), padded with invisible spaces to roughly match. Exact widths depend on your system's font.
- The Discord card is laid out so its rows line up. Each small field holds one value: ⬇ Download, ⬆ Upload and ⏱ Ping on the first row; 〰 Jitter, 📦 Packet loss and ⏳ Loaded ping on the second. Server and ISP get full-width lines, and the server's host is plain text, so it wraps instead of breaking mid-word. A new "🔗 Result: View on speedtest.net" line links to the result page, as plain-text posts already did. The footer no longer repeats the date in the UTC time when it's the same day.
- The "couldn't read saved settings" warning now only appears if the settings can't be read for over a minute. Brief failures while Dispatcharr reloads its plugins used to log it once per worker process.

## 1.2.0

- The speedtest CLI is now kept in a `.packet_slapper` folder next to the plugin's folder instead of inside it. Dispatcharr replaces the plugin folder on every update, so until now each update deleted the CLI and it had to be downloaded again. After this update it is downloaded one last time, then kept across updates.
- The plugin no longer assumes Dispatcharr's plugins live in `/data/plugins`. It uses the folder Dispatcharr actually installed it into, so setups that move the plugins directory with `DISPATCHARR_PLUGINS_DIR` now find the CLI too.
- Each result now shows the exit IP, the public address the test went out through, so you can confirm the VPN was in use. It's shown as "Source" in the Run Now popup and on Status's last-run line ("Source: 203.0.113.45").
- New "Include exit IP in Discord posts" setting (off by default). When on, the IP appears under the ISP in the embed, or next to the ISP in plain-text posts.
- Results now link to their page on speedtest.net: the Discord embed's title is the link, plain-text posts get a "Result:" line, and the Dispatcharr log line ends with the URL.
- The Run Now popup is shorter, because it doesn't grow to fit and long results were cut off. It now reads `⬇ … | ⬆ … | Ping … | Loss … | Jitter … | Host: <server location> | Source: <exit IP>`, followed by "⚠ N active sessions" if someone was watching and "Discord ✓" or "Discord ✗ (see log)" when a webhook is set. Server name, ISP, distance, time and the result link stay in the Discord post and in the full line written to Dispatcharr's log for every run.
- The exit IP is not included in the Prometheus metrics key.
- Fixed VOD detection. It relied on a Dispatcharr login key that expires 5 minutes after a VOD session starts, whether or not it's still playing. So stopping a movie early kept scheduled tests skipped for up to 5 more minutes, and after 5 minutes of watching a VOD stopped counting, so a scheduled test could run mid-movie. VOD now counts exactly while Dispatcharr reports the session as playing.
- Live TV, catch-up and provider-connection detection now read the exact Redis keys Dispatcharr uses for its own stream limits. The old broad patterns could also match unrelated housekeeping keys.
- Check Active Streams gives a short answer, e.g. "⚠ 2 active sessions (1 live, 1 VOD) | Scheduled tests would be skipped" or "✓ No active sessions | Scheduled tests would run". The Redis keys that matched are written to the Dispatcharr log.
- Results now include loaded latency: ping measured while the line is busy downloading and uploading. A big jump over idle ping (bufferbloat) is a common cause of IPTV buffering even on fast connections. It's shown under Latency in the Discord embed (so the card stays two rows), as a "Loaded latency" line in plain-text posts, and in the log line, and it's included in the Prometheus result as `download_latency_ms` and `upload_latency_ms`. The Run Now popup shows it compactly after jitter as "Loaded 45/120 ms" (download/upload).
- New Find Servers button. It lists the Ookla servers nearest to Dispatcharr's connection (through the VPN, if there is one), so you can pick an ID for "Speedtest Server ID". The nearest three show in the popup. The full list, with the pinned server marked, goes to the log, and to Discord as one server per line when a webhook is set. It doesn't run a speedtest or use real bandwidth.
- Fixed the scheduler sometimes stopping for good after Dispatcharr reloaded the plugin. Dispatcharr stops and recreates plugins during a plugin discovery pass, which happens for example when the Plugins page is opened. If that happened while a scheduled speedtest was running, the new scheduler gave up after waiting 3 seconds for the old one, and no more scheduled tests ran until a button was clicked or Dispatcharr restarted. Status kept saying "RUNNING" for a few minutes in the meantime. Now each scheduler has its own stop flag, so the new one starts right away. The old one finishes its test, then hands over the schedule, and the new one carries on from it without testing again straight away.
- `stop()` no longer clears the scheduler lease and schedule out from under a test that's still running. The scheduler releases them itself when it exits.
- The scheduler lease and the "a test is running" slot are now renewed every 30 seconds while a test runs. Before, a slow CLI download plus a slow test could outlast both (4 minutes), letting a second worker start a second speedtest at the same time. Renewing and releasing them now checks ownership atomically, so one worker can never remove another's.
- The speedtest CLI is now installed, and checked for updates, in the background shortly after Dispatcharr starts, so the first Run Now after a restart no longer waits on a download. Only one worker does it.
- The CLI update check now runs at most once a day, shared by all workers, instead of once per worker every time Dispatcharr starts.
- New "Keep the Speedtest CLI up to date" setting (on by default). Turn it off to stay on the CLI you have; a missing CLI is still downloaded.
- Run Now still runs while someone is watching, but the result now says so, since the numbers will be lower and the viewer may have seen buffering.
- Prometheus: a scheduled run skipped because someone was watching now sets `last_skip_timestamp_seconds`, so staleness alerts can tell "busy" from "broken".
- Check Active Streams no longer lists up to 60 Redis keys in the log at INFO level. That list is now only logged with debug logging on.
- The plugin's name, version and description are now read from `plugin.json`, so they can't drift apart (the cause of the 1.0.3 fix).
- The User-Agent sent to Ookla and Discord now carries the real plugin version.
- Added a test suite (`tests/`) and a GitHub Actions workflow that runs it with a lint check on every push and pull request.

## 1.1.0

- New "Publish results for Prometheus" setting (off by default). When it's on, every speedtest is saved to the Redis key `packet_slapper:prometheus:latest`, which the Dispatcharr Exporter plugin serves as `dispatcharr_speedtest_*` metrics. This requires an exporter release that includes the Packet Slapper integration, and its Packet Slapper setting turned on there too. Scheduled and Run Now tests both publish. A failed test records the failed attempt but keeps the last good result. Runs skipped because someone is watching are not published. Discord posting is unchanged and works alongside it.
- The write is read back to confirm it landed and retried up to three times. If it still fails, the popup says "Prometheus metrics update FAILED" and Status shows the run with a warning icon. The test is not re-run early because of this, so a Redis outage can't turn into a speedtest every minute.
- A result that can't be stored as valid JSON now fails immediately instead of being retried.

## 1.0.4

Small cleanups and hardening.

- The plugin now keeps the Ookla speedtest CLI up to date by itself. On the first speedtest after Dispatcharr starts, it checks Ookla's download server for a newer release and installs it, so a restart is all it takes. A new release is test-started before it replaces the working one, and if the check or download fails the installed CLI keeps being used. `SPEEDTEST_CLI_VERSION` is gone; `SPEEDTEST_CLI_BASE_VERSION` is only the starting point for a first install.
- The default timezone is now UTC instead of US Central. Installs that already saved a timezone keep it; installs that never touched the setting will now see UTC.
- The Discord webhook response is now closed after each post instead of being left for garbage collection.
- The "can't read saved settings" warning now says what it actually knows (no saved settings found, or the database is unreachable), and it can fire again if the problem comes back.
- Removed an unused `stat` import.
- A scheduled run that is skipped because someone is watching now retries after 30 minutes instead of waiting a full interval (never longer than the interval itself).
- Skipped runs no longer replace the last real result in Status. Status shows "Last run" for the last actual test, plus a separate note such as "Skipped 3 times in a row because someone was watching". After three skips in a row it suggests the Check Active Streams button, in case something is being detected that shouldn't be. A real run resets the count.
- Status now shows which speedtest CLI version is installed.
- The "check that Dispatcharr can reach install.speedtest.net" hint now appears only on download failures, not when a new CLI fails its startup test.
- The settings the background scheduler falls back on are now swapped in one step instead of cleared and refilled, which removes a very small window where the scheduler could see them empty.

## 1.0.3

- Fixed an issue where the plugin in Dispatcharr still showed version 1.0.1.

## 1.0.2

- Changed to a new logo.

## 1.0.1

Bug fixes from a read-through of 1.0.0.

- Packet loss shows N/A when the Ookla server doesn't report it. It used to show 0%, which isn't the same thing.
- Discord embed fields are inline now, so the card is two rows of three instead of one tall stack. That was the original layout, it just never got switched on.
- Plain-text Discord error messages are cut at 1900 characters. A long error could go over Discord's 2000 limit and get rejected.
- Server ID only accepts 0-9. `str.isdigit()` lets things like superscript digits through.
- The speedtest CLI gets re-downloaded when `SPEEDTEST_CLI_VERSION` changes. The installed version is saved in `bin/speedtest.version`. Upgrading from 1.0.0 does one fresh download since there's no version file yet.
- The CLI is written to a temp file in `bin/` and swapped in with `os.replace`, so a download that dies partway can't leave a broken `speedtest` that passes the executable check forever.
- The downloaded CLI is created with mode 0700 instead of being chmod'd to 0755 afterwards, so it isn't world-readable or executable. This was the CodeQL `py/overly-permissive-file` alert.
- The speedtest CLI is read out of the tarball with `extractfile` instead of `extract`, and anything that isn't a regular file named `speedtest` is rejected. This was the CodeQL tarfile extraction alert, and it also drops the fallback for Pythons without extraction filters.
- If the settings can't be read from the DB and nobody has clicked a button yet, the scheduler waits and tries again instead of assuming it's enabled. `stop()` also clears the cached settings.
- A scheduled run that finds another test already running retries after 60 seconds. Before, it waited a full interval, which on a 24 hour schedule means a lost day.
- Removed the Tips entry from `actions` in plugin.json. It isn't an action, so it showed up as a button that did nothing but return "Unknown action". The Scheduler Status and Run Now descriptions already say the same thing.

## 1.0.0

Initial release.
