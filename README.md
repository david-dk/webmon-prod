# DKrypt webmon

**v1.1** — production instance.

A self-hosted change monitor for dark web and clearnet pages. It checks each
page over Tor, works out what actually changed since the last check, and sends
a screenshot plus a readable diff to Telegram.

Built for watching ransomware leak sites, where what matters is "did a new
victim just get posted", not "did some byte on the page move".

## Two instances

| | prod | dev |
|---|---|---|
| Port | 5000 | 5001 |
| Directory | `~/webmon` | `~/webmon-dev` |
| Config | `~/webmon_gui_config.json` | `~/webmon_gui_dev_config.json` |
| State | `~/webmon_gui_state.json` | `~/webmon_gui_dev_state.json` |
| Snapshots | `~/webmon_snapshots/` | `~/webmon_snapshots_dev/` |
| Repo | `webmon-prod` | `webmon-dev` |

They share nothing but the virtualenv, so a risky change can be tried in dev
without touching live monitoring. **Don't run both against the same site**:
two instances competing for Tor circuits cause partial fetches on both.

## Install

```bash
cd ~/webmon
~/webmon-venv/bin/python3 webmon_gui.py
```

Then open http://localhost:5000

Requirements (already present in `~/webmon-venv`):

```
pip install flask requests[socks] pysocks beautifulsoup4
playwright install chromium
```

## Deploy

Prod is deployed manually, since changes are infrequent.

```bash
cd ~/webmon
pkill -f "$HOME/webmon/webmon_gui.py"
cp /path/to/new/webmon_gui.py .
nohup ~/webmon-venv/bin/python3 webmon_gui.py >> webmon.out 2>&1 &
sleep 3 && curl -s http://localhost:5000/api/version
```

The last line should report the version you just deployed. If it reports the
old one, the copy didn't land.

## How change detection works

Each check fetches the page, strips known volatile elements (countdown timers,
view counters), and hashes the result. If the hash moved, the page is split
into text blocks and compared against the last snapshot. Only genuinely added
or removed blocks trigger an alert.

Three guards prevent false alarms:

- **Empty diff.** The hash moved but no meaningful block changed. Baseline is
  updated silently.
- **Collapse.** Content dropped to a fraction of the baseline, which almost
  always means a failed render rather than a mass deletion. The last good copy
  is kept and nothing is alerted.
- **In-flight lock.** The same URL is never checked by two threads at once.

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

## Alerting

Three channels, independent by design.

**Normal chat.** Every change on every active site: screenshot plus diff.

**Priority chat.** Two separate things reach it. A **keyword** match, when a
watched name appears in new content on any site, which fires once per keyword
per site. And a **priority site**, flagged with the button on its row, which
fires on every change with no keyword involved and no fire-once. If both fire
on one check, one combined alert is sent.

**Home Assistant webhook.** Fired alongside the priority chat, over the LAN
rather than Tor. The payload carries `event` (`keyword`, `priority`,
`keyword_and_priority`, or `test`), `site`, `url`, `keywords`, `matches`,
`added`, `removed` and `time`, so an automation can announce what happened.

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

**Tor badge red.** The check runs `systemctl is-active tor@default`. A
differently named unit reports down even while Tor works.

**Everything is slow.** Onion sites are slow. If one is chronically slow, set
its `wait_until` to `commit` and rely on a content selector instead.
