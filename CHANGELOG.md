# Changelog

## v1.1 (2026-08-02)

First production release built from the dev line. Carries everything proven in
dev up to 1.39, with prod's own port, filenames and branding.

### Monitoring
- Renders pages in a headless browser over Tor so JavaScript sites are seen,
  falling back to a plain fetch when the browser fails.
- Block-level diffing: a page is broken into meaningful text blocks, so a new
  listing shows up as one added line rather than a wall of changed text.
- Per-site overrides under `sites`, so a tweak for one site can never affect
  another.
- `block_selectors` per site: extract the elements that actually carry the
  content (e.g. victim names) instead of guessing at leaf elements.
- Count-based render waiting: wait until N content rows exist before hashing,
  which is what proves a slow SPA really finished loading.
- Render retries with fresh Tor circuits between attempts.

### Reliability guards
- Empty-diff guard: hash moved but nothing meaningful changed, so update the
  baseline without alerting.
- Collapse guard: content dropped to almost nothing, so treat it as a failed
  render, keep the last good copy, and don't alert.
- In-flight lock so a scheduled cycle and a manual check can't fight over Tor.
- Volatile elements (countdown timers, view counters, CSRF tokens) stripped
  before hashing.

### JSON API mode
- A site can set `api_url` to be diffed from the site's own JSON endpoint
  instead of a rendered page. Removes the entire class of spinner and
  half-render false positives.
- Percent-encoded values decoded so alerts are readable.
- Volatile fields (`visits`, `password`, `_id`, `logo`, `__v`) excluded.
- Epoch timestamps rendered as readable dates; `updatedAt` acts as a backstop
  signal that catches changes in fields not otherwise anticipated.

### Alerting
- Telegram change alerts with screenshot and a readable diff. Oversized
  screenshots are automatically resent as documents.
- Keyword watch: a watched name appearing in new content on any site raises a
  high-priority alert to a separate chat. Fires once per keyword per site.
- Priority sites: any change at all on a flagged site escalates, every time,
  with no keyword needed. Toggled per site in the UI.
- When both paths fire on one check, a single combined alert is sent.
- Home Assistant webhook fired alongside Telegram, independently, so an outage
  in one cannot suppress the other.

### Interface
- Site list with nicknames, pause, and priority toggles.
- Screenshot gallery with filtering by nickname, status, `priority` or `api`.
- Per-site detail view with the latest change and history of the last 25.
- Live log and Tor status.

### Prod-specific
- Runs on port 5000.
- Uses `~/webmon_gui_config.json`, `~/webmon_gui_state.json` and
  `~/webmon_snapshots`, entirely separate from the dev instance.
- No legacy config auto-import: a fresh install starts with an empty site list
  so every baseline is created by this build.
