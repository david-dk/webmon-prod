# DKrypt webmon

**v2.6.2** · see [CHANGELOG.md](CHANGELOG.md) for what changed in each version

A self-hosted change monitor for dark web and clearnet pages. It checks each
page over Tor, works out what actually changed since the last check, and sends
a screenshot plus a readable diff to Telegram and/or Discord.

Built for watching ransomware leak sites, where what matters is "did a new
victim just get posted", not "did some byte on the page move".

## Install (first time)

The server pulls straight from this repo and runs webmon as a systemd service,
so it starts on boot and restarts itself if it crashes.

```bash
git clone https://github.com/david-dk/webmon-prod.git ~/webmon
cd ~/webmon
./install.sh
```

`install.sh` creates a Python environment in `.venv`, installs the packages
and headless Chromium, writes `.env` from `.env.example`, stops any
hand-started webmon processes, installs and starts the `webmon` service, and
checks it's answering. It's safe to re-run.

Options:

| | |
|---|---|
| `--migrate-from-dev` | Copy the dev instance's config, state and screenshots (`~/webmon_gui_dev_*`, `~/webmon_snapshots_dev/`) into prod. Existing prod files get a `.bak-<date>` backup first. Use once, when promoting dev. |
| `--tidy` | Move old webmon copies, backups and the dev files from your home folder into `~/webmon-archive/`. Nothing is deleted. |

## Update

```bash
cd ~/webmon && ./update.sh
```

Pulls the latest commit of the branch you're on, checks every module compiles
and the app loads, installs new packages if `requirements.txt` changed,
restarts the service and prints old → new version. If the check fails the
service is not restarted, so the running version stays up. To switch to (or
roll back to) a tag or branch: `./update.sh v1.2`.

The dashboard also shows an UPDATE button next to the version when GitHub has
newer commits (⟳ checks straight away). It runs `update.sh` for you and needs
passwordless sudo for `systemctl restart webmon`.

Your sites, keywords, history and screenshots live outside the code folder,
and `.env` isn't tracked by git, so updates never touch them.

## Code layout

`webmon_gui.py` only starts the app (the service runs it). The code is in the
`webmon/` package, one module per job, and the dashboard page is
`templates/index.html`:

| Module | Does |
|---|---|
| `core` | config, state, paths, version, logging, shared helpers |
| `engine` | fetch / render pages, blocks, diff, the check loop |
| `records` | victim records, facts, change types, crops, cards |
| `telegram` | Telegram, keyword matching, escalation, Home Assistant |
| `discord_out` | Discord webhook alerts, status board, digest |
| `discord_channels` | bot-made channels, "Set up Discord for me" |
| `discord_bot` | the optional bot: slash commands and buttons |
| `deadlines` | deadline tracking, reminders, #deadlines |
| `clients` | Client Watch, watched posts, #client-watch |
| `rlive` | ransomware.live lookups and feeds |
| `brief` | the morning brief |
| `race` | head start (webmon vs ransomware.live), claims log |
| `board` | live board for one group (#2027-board), batch alerts |
| `backup` | a second address for a site, checked when the first fails |
| `moves` | change a site's address, keeping its settings and history |
| `web` | Flask dashboard and routes, in-app updater |

`python3 tests/smoke_test.py . pkg /tmp/out.json` runs a full mocked
scenario (nothing is sent anywhere) and fails if any step errors.
`python3 tests/feature_test_brief_race.py` checks the brief and head start,
`python3 tests/feature_test_board.py` the live board and batch alerts,
`python3 tests/feature_test_moves.py` changing a site's address,
`python3 tests/feature_test_backup.py` main and backup addresses.

## Settings (`.env`)

| Variable | Default | |
|---|---|---|
| `WEBMON_ENV` | `prod` | `dev` adds a DEV badge and `[DEV]` in alerts |
| `WEBMON_PORT` | `5000` | Web UI port |
| `WEBMON_HOST` | `0.0.0.0` | Bind address |
| `WEBMON_CONFIG` | `~/webmon_gui_config.json` | Sites, keywords, Telegram settings |
| `WEBMON_STATE` | `~/webmon_gui_state.json` | Hashes, history, fired keywords |
| `WEBMON_SNAPSHOTS` | `~/webmon_snapshots` | Last HTML/text/screenshot per site |
| `WEBMON_AUTOSTART` | `1` | Start monitoring when the service starts |
| `WEBMON_DISCORD_STATE` | next to `WEBMON_STATE` | Discord thread IDs, status-board message, last digest |
| `WEBMON_DEADLINES` | next to `WEBMON_STATE` | Tracked publication deadlines |
| `WEBMON_CLIENTS` | next to `WEBMON_STATE` | Client Watch: who was found on which site |
| `WEBMON_RLIVE_STATE` | next to `WEBMON_STATE` | ransomware.live keyword-watch bookkeeping |

After editing: `sudo systemctl restart webmon`.

A dev instance is the same code in another folder with `WEBMON_ENV=dev`, its
own port and its own files. Don't point two instances at the same sites: they
compete for Tor circuits and both get partial loads.

## Day to day

```bash
systemctl status webmon          # running?
journalctl -u webmon -f          # live log
sudo systemctl restart webmon    # restart
```

## How change detection works

Each check fetches the page, strips known volatile elements (countdown timers,
view counters), and hashes the result. If the hash moved, the page is split
into text blocks and compared against the last snapshot. Only genuinely added
or removed blocks trigger an alert.

Several guards prevent false alarms:

- **Empty diff.** The hash moved but no meaningful block changed. Baseline is
  updated silently.
- **Collapse.** Content dropped to a fraction of the baseline, which almost
  always means a failed render rather than a mass deletion. The last good copy
  is kept and nothing is alerted.
- **In-flight lock.** The same URL is never checked by two threads at once.
- **Minimum content.** A site with a floor (`render_min_blocks`) that comes
  back with fewer items is treated as a failed load, including on the very
  first check, so a half-loaded page can never become the baseline.
- **Format change.** When the way a site is read changes (API mode switched
  on, a layout profile recognised, new selectors), a fresh baseline is stored
  quietly instead of alerting on every line.
- **Pushed to page 2.** When new entries appear and the same number (or
  fewer) of the last entries on the page disappear, they're treated as moved
  to the next page, not removed. Switch: ⚙ › General.
- **Live countdowns.** Countdown text like "Time remaining: 0d 17h" doesn't
  count as a change; a new deadline date on the same line still does.

Onion sites served over HTTPS with a self-signed certificate are accepted
(the onion address already proves who the server is). Clearnet certificates
are still checked.

## Layout profiles

Some site layouts are recognised from the page itself, so adding the URL in
the GUI is all it takes, even if the site moves to a new onion address.

| Profile | Recognised by | Compared |
|---|---|---|
| `inc_news` | INC's Next.js blog ("INC / Blog", post cards) | Victim name + excerpt, one line per post. View counters, dates and photo links are ignored. Waits for at least 5 cards; fewer is a failed load. |

Force one on a site with `"profile": "inc_news"` under `sites`. Profiles are in
`SITE_PROFILES` in `webmon/engine.py`.

## Per-site settings

Every site can override the global defaults under `sites` in the config, keyed
by URL. Scalars replace the global value; ignore lists extend it. This is what
keeps a fix for one site from affecting the others.

| Key | Purpose |
|---|---|
| `wait_until` | Navigation wait mode. `commit` for slow Tor sites |
| `render_wait_selector` | CSS selector proving the page rendered |
| `render_wait_count_selector` / `render_wait_count` | Wait until N rows exist |
| `block_selectors` | Elements that are the content, one block each |
| `render_attempts` / `render_retry_delay_ms` | Retry a partial load |
| `new_circuit_between_attempts` | Fresh Tor circuit per retry |
| `use_browser` | `false` for server-rendered sites, skips the browser |
| `ignore_text` / `ignore_selectors` | Extend the global noise lists |
| `api_url` | Diff the site's JSON API instead of the page |
| `api_format` | `inc_list`: one clean line per INC victim from the announcements API |
| `block_fields` | Build each block from these sub-elements only, joined with ` \| ` |
| `block_exclude_selectors` | Remove these sub-elements from each block first |
| `render_min_blocks` | Fewer items than this = failed load, skipped |
| `profile` | Force a layout profile |
| `priority` | Escalate every change on this site |

## JSON API mode

Some leak sites are single-page apps whose content arrives by a background
request. Rendering them over Tor is unreliable: a slow circuit returns an empty
shell, that shell gets stored as the baseline, and the next good render looks
like the whole page was just added.

Setting `api_url` sidesteps this entirely. The endpoint either returns data or
raises, with no half-loaded state in between. Values are decoded for
readability, volatile fields are dropped, and `updatedAt` acts as a backstop
that catches changes in fields nothing else covers.

To find a site's endpoint: open it in Tor Browser, press Ctrl+Shift+E, filter
to XHR, reload, and look for the response containing the content. Note the API
often lives on a different onion host to the site itself.

Trade-off: no screenshot for API-mode sites, since there's no rendered page.

**INC.** Two INC sites are watched through the API host `incbacg…`: the
disclosures list (`/api/v1/blog/get/announcements?page=1&perPage=1000`,
`api_format: inc_list`, the same endpoint ransomware.live uses) and the
Partnered Health post. With `inc_list` each victim is one line:
`Name (CC) | published 2026-11-12 | categories | first 300 chars`. Posts not
yet published show `date not set` (INC uses a year-1111 placeholder), so
publication shows as that line changing. INC's newer Next.js blog is a
separate list and is handled by the `inc_news` profile, not the API.

## Alerting

Three channels, independent by design.

**Normal chat.** Every change on every active site: screenshot plus diff.

**Priority chat.** Two separate things reach it. A **keyword** match, when a
watched name appears in new content on any site, which fires once per keyword
per site. Click the client in Client Watch for a **↺ RESET ALERT** button to
re-arm it; removing a keyword also clears its fired history. And a **priority site**, flagged with the button on its row, which
fires on every change with no keyword involved and no fire-once. If both fire
on one check, one combined alert is sent.

**Home Assistant webhook.** Fired alongside the priority chat, over the LAN
rather than Tor. The payload carries `event` (`keyword`, `priority`,
`keyword_and_priority`, `seizure`, or `test`), `site`, `url`, `keywords`,
`matches`, `added`, `removed` and `time`, so an automation can announce what
happened.

**Discord.** Optional, configured under ⚙ › Discord. Setup steps are in
[DISCORD_SETUP.md](DISCORD_SETUP.md). Only the leak alerts webhook is
required; the others fall back to it. With the bot invited, **✨ Set up
Discord for me** creates the channels and webhooks and fills in every box
(🔔┃leak-alerts, 🚨┃keyword-hits, ⚙️┃system, 📊┃status-board,
🗞️┃daily-digest, ⏰┃deadlines). Safe to click again.

- **Smart victim cards.** Each victim's lines are grouped into one card with
  website, size, country, sector, logo and a live deadline countdown, plus a
  screenshot cropped to that victim. Labelled 🆕 new, 📂 data published,
  ⏰ deadline moved, ✏️ updated or 🗑️ removed. The old layout is a switch away.
- **Escalations.** Keyword and priority alerts go to a loud channel with a
  role ping, alongside the priority chat and Home Assistant.
- **Seizure detection.** Law-enforcement banner wording triggers a loud alert
  on Discord, Telegram and Home Assistant.
- **Health.** Site down / back (with the last 20 checks), Tor down / back,
  monitoring started / stopped, a live status board and a daily digest.
- **Channel per group.** Each monitored group gets its own channel in a
  "Leak sites" category, with 🟢 / ⏸ / 🔴 in the name for monitored, paused
  or down. Removed groups move to Archive.
- **Deadlines.** Click ⏰ next to a new entry (dashboard or alert) for
  reminders at 24h, 1h and when it passes, plus a pinned countdown board in
  #deadlines. Only entries you pick are tracked.
- **☀️ Morning brief** (off by default). One post a day (07:00 Brisbane by
  default): AU/NZ victims overnight, deadlines in the next 24h, movers,
  re-listings, cross-group claims and coverage against ransomware.live.
- **🏁 Head start** (off by default). For each new victim from a group you
  monitor, whether webmon or ransomware.live saw it first and by how long,
  with a pinned 7 and 30-day scoreboard.
- **Bot commands:** `/status /check /pause /resume /priority /screenshot
  /changes /digest /brief /headstart /monitor /keyword /track /untrack
  /deadlines /search /group /rlwatch`. While the bot is online, alerts carry
  ⏰ Track deadline and ⏸ Pause site buttons.

**ransomware.live.** With a free PRO API key (⚙ › ransomware.live feed):
`/search` and `/group` cover every group it tracks, new-entry cards show other
groups claiming the same victim, and your keywords are checked against new
claims every 1 to 30 minutes. Extras: country channels (e.g. 🇦🇺┃australia),
a separate watch list (`/rlwatch`, hits in 👀┃rl-watch) and an all-claims
feed (🌐┃all-claims). It's Discord-only: nothing goes into webmon's sites or
history, Telegram or Home Assistant.

## Troubleshooting

**A site keeps alerting with nothing meaningful in the diff.** Something
volatile is getting through. Add the text to that site's `ignore_text`, or its
container to `ignore_selectors`. Keep it under `sites`, not the globals.

**A site sits at `error`.** Check the log. For API-mode sites this usually
means the endpoint moved or the site is down. Note that a site stuck in error
stays quiet, so a persistent error is worth investigating rather than assuming
no news is good news.

**Screenshots missing.** Confirm `playwright install chromium` has run. HTML is
still saved and detection still works either way. API-mode sites never produce
screenshots by design.

**Telegram rejects the image.** Handled automatically; oversized screenshots
are resent as documents.

**Service won't start.** `journalctl -u webmon -n 50`. To run it in the
foreground instead: `sudo systemctl stop webmon && cd ~/webmon && set -a && . ./.env && set +a && .venv/bin/python3 webmon_gui.py`.

**Tor badge red.** The check runs `systemctl is-active tor@default`. A
differently named unit reports down even while Tor works.

**Everything is slow.** Onion sites are slow. If one is chronically slow, set
its `wait_until` to `commit` and rely on a content selector instead.
