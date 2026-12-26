# Changelog

## v2.16.0 (2026-12-26)

- Fix: a single post on INC's new blog showed as down. It has the same header as
  the list page, so webmon waited for a list that isn't there. It is now read as
  a post: name, details, write-up, number of photos and file list. Other sites
  and INC's list page are read as before, with no new baseline.
- New: a loud alert when files appear in a post's file list, with the names and
  sizes shown, also if they are already there on the first check. Later changes
  to the list are normal change alerts. webmon never opens or downloads them.
- The list comes from another onion address, so webmon waits up to 90 seconds
  for it ("file_list_wait_ms"). A list that didn't load is never taken for an
  empty one. After 3 checks in a row you're told it can't be read.
- The site's row shows the file list: empty, number of files, or not read.
- New webmon/incpost.py and tests/feature_test_incpost.py.

## v2.15.0 (2026-12-26)

- New: Client Watch, at the top of the main page. One row per client: name,
  group, and status (time left, data published, timer ended, posted, can't
  check, removed, not posted), soonest first. It reads everything listed on
  each page, so a client who was already posted shows too.
- The group is a dropdown: one group, all groups you monitor, or all groups plus
  ransomware.live (searched once a day per client). It only sets what the row
  shows. Alerts still cover every site.
- Your keywords are the clients. They moved there from Settings › Keywords,
  which keeps the alert switch and channel. Nothing to re-enter.
- Click a client for the post, its history, CHECK NOW and RESET ALERT.
- Names: spaces, hyphens and dots don't matter, and * stands for anything short
  in between ("acme*medical" finds Acme Family Medical). Same for alerts.
- New: watch a post without typing the time. ⏰ reads the site's own timer,
  including ones webmon leaves out of its page text, and opens the post's own
  page if the list has none. It asks for a time only if there is no timer.
- ⏰ WATCH A POST picks any post listed now, or takes its link (only on sites you
  monitor). Watched posts share the Client Watch table; the Deadlines card is gone.
- A watched post is read again on every check: alerts when its timer is extended
  or cut short, when it's published, and when it's gone for two checks.
- Extra checks while a watched post is nearly due: every 10 minutes in the last 6
  hours, every 5 in the last hour and up to 6 hours after. They wait for any
  other check to finish.
- New: #client-watch, made by the bot: the same table as one live message, edited
  when a status changes. Off: Settings › Discord › "Bot makes #client-watch".
- Fix: an old date in a write-up could be taken as a post's deadline.
- Fix: settings and history files are swapped in whole, so nothing reads half a
  file while it is being saved.
- New webmon/clients.py and tests/feature_test_clients.py.

## v2.14.1 (2026-12-24)

- Fix: a victim taken off 2027 could stay on #2027-board (ForHealth). One old
  look at the other address counted as "still listed" for good, even when that
  address was down or deleted from webmon. It now counts for 3 hours at most.
- A victim missing from the page on two checks in a row is moved to Removed,
  with an alert if none was sent, also when webmon took it for "moved to page 2".
- The debug bundle includes the board's list.

## v2.14.0 (2026-12-24)

- #2027-board: Latest and Publishing next are lists, one victim per line under
  each time, instead of names in a row. Separate boxes and order are unchanged.
- Flags are back in place of AU / NZ letters, on the board, in its button lists
  and in batch and deadline alerts.

## v2.13.0 (2026-12-23)

- #2027-board: each section has its own box, so there is a gap between them.
- Latest and Publishing next show each time once ("in 6 days") with the names
  under it, one row for AU and one for NZ.
- AU and NZ are written out instead of flags, on the board, in its button lists
  and in batch and deadline alerts: the two flags look the same at that size.
- A keyword match in those lists has a 🚨 there. The separate keyword box only
  appears for matches that aren't in them.

## v2.12.0 (2026-12-22)

For 2027 victims in Australia or New Zealand, or matching a keyword:

- An alert when the group changes a timer: "⏰ 2027 · Deadline extended ·
  ForHealth Group Australia", with the old and new time. Moves under 2 hours are
  ignored (the site only shows whole hours). A reminder set by hand with ⏰
  follows the new time, for any victim.
- A reminder 1 hour before a timer runs out. Victims due together share one, and
  a changed deadline gets a new reminder.
- Both go to Discord and Telegram, like other alerts. Off:
  "discord_board_deadline_alerts", "discord_board_reminders".

## v2.11.0 (2026-12-22)

- #2027-board is now about Australia and New Zealand, in this order: keyword
  matches, latest (up to 15), publishing next (up to 15), then totals for each
  country. The worldwide "Publishing next" is gone from the board; the buttons
  still list everyone.
- The Australia button is now AU + NZ. Batch alerts count and list both first.
- "discord_board_countries" replaces "discord_board_country".

## v2.10.3 (2026-12-22)

- Fix: 2027's timers were still missing where the saved config has
  ".countdown-timer" in ignore_selectors (added in May for Qilin). That list
  applies to every site. Card sites now skip timer entries in it; other sites
  use it as before. Nothing to change in the config.
- The log warns when a board's victims have no timer or PUBLISHED label at all.

## v2.10.2 (2026-12-22)

- Fix: 2027's timers never reached #2027-board ("0 counting down"), and a
  victim turning PUBLISHED sent no alert. Both sit in a .countdown-timer, which
  webmon removes from every page before reading it. Card sites keep it now; the
  ticking hours are still dropped, so they don't alert. No re-baseline.
- A card's own PUBLISHED label now always gives a "Data published" alert, also
  when the write-up already used that word.
- Names: "MatchWorks’" -> "MatchWorks", "Hearing" -> "Hearing Australia",
  "Legal Aid" -> "Legal Aid NSW". The board keeps one entry when a name improves.
- Board: victims listed before it started get their date from the change
  history, also where the old alert only had the write-up. Ones already
  published are not given a made-up time.
- Board layout: Publishing next above the country list, soonest first, two short
  lines of totals, no empty sections, no repeated flags or "listed".
- The board test uses the real page's markup.

## v2.10.1 (2026-12-22)

- 🔗 dialog: the MAIN and BACKUP buttons next to ransomware.live's URLs now show
  what is chosen (green with a tick). Tap to choose, tap a chosen BACKUP again
  to clear it. Choosing a URL already used for the other one swaps them.

## v2.10.0 (2026-12-22)

One site can now have two addresses, a main and a backup (onion + clearnet).

- The backup is checked only when the main address fails, and the main one is
  tried first every time. Both share one row, history and Discord channel.
- One message after the main address has failed 3 checks in a row (your
  site-down setting) and the backup works, one when the main is back. The
  site-down alert is sent only when both fail.
- Victims are matched by name across the two, whatever the layout. Only ones
  the other address hasn't shown are alerted.
- If a backup loads but lists none of the known victims (a parked page, a login
  wall), it counts as down.
- The 🔗 button on a site now edits its main and backup address and its
  ransomware.live group. Pick addresses from ransomware.live's list or type
  them. SWAP trades the two. The ⇄ button is gone.
- Choosing a site already in your list as the backup makes the two one site,
  with both histories.
- Fix (2.9.0): after an address change the new page was compared line by line
  with the old address's page, so a different layout alerted every victim.
- Fix: a site just added whose first load was incomplete alerted the rest on
  the second check. That second load now replaces the baseline quietly (5 or
  more new lines, and a third or more on top of what loaded first).
- Fix: removing a site also deletes its saved pages and debug records.
- New webmon/backup.py and tests/feature_test_backup.py.

## v2.9.0 (2026-12-22)

- New: change a site's address (⇄ button on each site). The nickname, settings,
  pause and priority, history, snapshots, screenshots, Discord thread, live
  board and tracked deadlines all move to the new address, so there is no fresh
  baseline and no flood of "new" victims. Before this the only way was to remove
  the site and add it again, which lost them.
- It waits its turn: if a check is running, the dashboard asks you to try again
  when it finishes.
- Buttons on alerts already in Discord keep working after a move.
- A site read from a separate API address (INC) keeps using it, and says so.
- New webmon/moves.py and tests/feature_test_moves.py.

## v2.8.1 (2026-12-22)

- Group channel icons stay 🟢 while at least one address is up (was 🟡 when
  some were down). 🔴 still means every address is down.

## v2.8.0 (2026-12-22)

2027 Dataleaks posts many victims in one go, so it gets its own handling.

- New: #2027-board, a live message edited after every check of either 2027
  address: totals, keyword matches, Australian victims, who is publishing next
  (live countdowns), latest, removed, and whether each address is up. Buttons
  list New, Publishing soon, Australia and All victims (only you see them) and
  run a check. The onion and clearnet copies share it and each victim counts
  once. The bot makes the channel on the first check. Off: "discord_boards".
- New: 5 or more victims in one check of 2027 arrive as one message:
  "🆕 2027 · 14 new · 3 AU · first publishes in 22h". The full list goes in a
  silent thread under it: keyword matches first, then AU, then soonest.
  Telegram uses the same headline. "discord_batch_min" sets the number (0 =
  off), "discord_board_country" the country.
- 2027's "42h left" timers are now read. They still never cause an alert, but
  show on the board and in alerts, and the ⏰ button no longer asks for a date.
- Fix (every site): keywords were matched against the first 40 new entries
  only, so a watched name further down a big drop was missed. All are checked.
- Fix: a card whose heading is a website ("wattle.com.au") could be named by
  its write-up.
- New webmon/board.py and tests/feature_test_board.py. Any card-layout site can
  have a board: set "board": "Name" in its entry under "sites".

## v2.7.8 (2026-12-22)

- 2027 Dataleaks onion address: card mode is now on, as it already was for
  the clearnet address. Alerts named new victims by their write-up ("14,861
  files expose students…"); they now use the card heading ("uq.edu.au",
  "Tonkin", "Windcave"). Checked against the three onion changes of 22 Dec.
  Turning it on re-baselines that site once, quietly.

## v2.7.7 (2026-12-22)

- Debug bundle from the dashboard: a "› Debug bundle" card under Check
  Frequency. Pick a site (or all) and how many recent changes, and the zip
  downloads in the browser. No SSH needed. GET /api/debug/bundle?url=&last=.
  The zip holds page snapshots and change records, no passwords or tokens.
- Telegram: "Other changes" no longer repeats victims already listed above it
  when their write-up was long (clipped in one place, not the other).

## v2.7.6 (2026-12-20)

- Telegram alerts tidied. The first line (the notification) is the site, the
  type of alert and the names: "🆕 The Cabal · New · USPS". Under it, each
  victim in bold with one short detail line, and the address last. No
  "Change detected", no timestamp. The text comes first and the screenshot
  follows silently, so one change is one ping (`telegram_screenshots`).
  Messages are built under Telegram's length limit line by line, so long
  alerts no longer get HTML cut in half.
- Two addresses for one group (onion + clearnet, or mirrors added from
  ransomware.live): the group's Discord channel shows 🔴 only when every
  address is down, 🟡 when some are, else 🟢. Each address still has its own
  row and up/down strip.
- The same victim showing up on a second address of the group within 72 hours
  is not alerted again (`mirror_dedupe`); the log says when one is held back.
- New tests/feature_test_mirrors.py (7 checks).

## v2.7.5 (2026-12-19)

Cleaner phone notifications and right company names, checked against the
last 20 real alerts from every site (debug bundle of 19 Dec).

- The notification line is now the alert type, then up to three company
  names: "🗑️ Removed · Farrer & Co", "🆕 2 new, 2 removed · Hallcon, Paycheck
  Advance, The Schiettinger +1 more". No sizes or flags (they stay in the
  cards). The site name is left out in forum threads and group channels,
  where the channel already says it.
- Pictures go in a second, silent message under the alert, so the phone shows
  text only. Setting `discord_images_below` (default on).
- The Cabal: the page's running total ("6 entries held · 1147.7 GB under
  seal") was alerted as a new victim, and "Nº 0008" was used as the name.
  Totals are ignored and entry numbers skipped: "🆕 New · USPS".
- 2027 Dataleaks: names came from the write-up ("Tailored Management's exposed
  archive contains…"); now the company named in it ("Tailored Management"),
  matched against the domain. Its "recently unlocked A / B / C" banner is
  ignored.
- INC: a long statement used as the name now falls back to the domain;
  "www." is dropped.
- Countdown blocks ("unlocks in 23:57:54") no longer send a daily "Updated";
  "Stolen: 840Gb …" is a label, not a name.
- Genesis: a company description split off its card ("Provider of insurance
  and financial services") is no longer a victim of its own.
- Old snapshots that still hold totals or countdowns are filtered when
  compared, so no quiet re-baseline is needed.
- New tests/feature_test_names.py (19 checks).

## v2.7.4 (2026-12-15)

- Fix: 2.7.3 sent "updated" alerts for older 2027 Dataleaks cards every time
  their clock crossed an hour. Their timer reads like "Published 26h ago"
  rather than "69h left", and 2.7.3 only removed the second form. Card lines
  now lose any ticking counter (hours, days, clocks, view counts) and keep
  the status word, so a countdown turning into "Published" still alerts as
  data published. Money and sizes ("$633M", "15k files") are left alone.
  The first check after updating re-baselines 2027 quietly once.
- New: change capture for debugging. Every alert, quiet re-baseline and
  skipped partial load keeps the page before and after, what the extractor
  made of each, the diff and how the alert described it, in
  ~/webmon_debug/<site>/ (last 20 per site). Every check adds a line to
  ~/webmon_debug/events.jsonl. `python3 debug_bundle.py 2027` zips the newest
  records for one site to send on. Off with "debug_capture": false.

## v2.7.3 (2026-12-15)

- Fix: 2027 Dataleaks alerts had no company name. The name on each card is
  an inline tag the generic extractor never reads, so only the write-up got
  through. New per-site option `auto_cards` finds the repeated victim cards
  on the page by itself and makes one entry per card ("TWPD LAW | Hundreds
  of clinical files…"). The "69h left" timer and "SHOW MORE" are left out,
  so the hourly tick never counts as a change. On for 2027 Dataleaks; the
  first check after updating re-baselines quietly.

## v2.7.2 (2026-12-13)

- New-URL alerts post to the group's own channel (e.g. #genesis) when
  "Channel per group" is on, and notify like other alerts there. Without a
  group channel they still go to the keyword channel.

## v2.7.1 (2026-12-13)

- Fix: every group showed "ransomware.live lists no URLs for this group".
  The PRO API's group list has names only; the URLs are in each group's own
  record. The 🔗 link box and 🌐 FROM RANSOMWARE.LIVE now load a group's URLs
  when you pick it.
- Automatic links work the same way: a site is linked when a group named like
  its nickname (or channel name) lists the site's URL. Looked up in the
  background a few calls at a time and kept for a day; "not linked" shows
  until then. Clearing a hand-made link looks again straight away.

## v2.7.0 (2026-12-13)

New URL watch (ransomware.live, off until you tick it in ⚙ › ransomware.live):

- Each site is linked to a ransomware.live group: automatically when
  ransomware.live lists its URL, or by hand with the new 🔗 button on the
  site (for sites it doesn't list, e.g. one you added yourself). The link
  shows as a 🔗 badge on the site row.
- Linked groups are checked every 6 hours (1 to 24), hourly while one of
  their sites is down. A URL ransomware.live lists that you don't monitor
  posts a "🔗 New <group> URL" alert to the Discord keyword channel.
  Starts quietly (old mirrors aren't alerted), except a live URL for a group
  whose site is already down. Optional: add the new URL to webmon too.
- 🌐 FROM RANSOMWARE.LIVE next to + ADD: search a group, see its URLs
  (online / offline / already monitored), tick the ones to add. They're
  added linked to the group. Typing a URL and nickname by hand still works.
- New tests/feature_test_urlwatch.py (13 checks).

## v2.6.5 (2026-12-13)

- Fix: alerts in actor channels (e.g. #2027-dataleaks) posted silently (the
  bell with a "z") since 2.6.3, so phones got nothing. 2.6.3 treated them as
  copies of #leak-alerts; they are where alerts are read. They notify again.
  A saved config still holding 2.6.3's default silent list is updated on load.
  To silence them again, add "group" to discord_silent_kinds.

## v2.6.4 (2026-12-12)

Removal alerts:

- Telegram now names the company. When a line vanished from under an entry
  (a 2027 deadline, a size), the message showed only that line. It now
  groups every change under its company: "✏️ Updated: Beta Health Group" with
  "- Deadline: 2027-01-10 12:00 UTC" under it, "🗑️ Removed: Zeta Retail" with
  its details. Page text that isn't an entry is listed under "Other changes".
- "Alert on removals" (Discord) off held back every change with nothing
  added, including a line gone from under a company that is still listed.
  It now holds back only entries that disappeared outright; updates are
  always sent. When it does hold one back, the log says so.
- New tests/feature_test_removals.py (8 checks).

## v2.6.3 (2026-12-11)

Cleaner Discord notifications on phones (details in DISCORD_SETUP.md):

- The first line of every alert is plain text (no `**`, backticks or
  backslash escapes) with the role ping at the end, so the lock screen shows
  what happened first.
- Sender names say what each post is: Leak alert, Keyword hit, Possible
  seizure, Deadline, webmon ops, webmon digest.
- Ops (site down/back, Tor, monitor start/stop), the status board, the digest
  and morning brief, group-channel copies of alerts and the ransomware.live
  feeds now post with Discord's @silent flag: still in the channel, no buzz.
- Alerts that were embed-only and still notify now carry a text line.
- New settings `discord_clean_push`, `discord_typed_names` and
  `discord_silent_kinds`. New tests/feature_test_push.py (13 checks).

## v2.6.2 (2026-12-08)

- Onion sites served over HTTPS with a self-signed certificate (e.g. The
  Cabal) no longer fail with CERTIFICATE_VERIFY_FAILED. Certificate checks are
  skipped for .onion URLs only; clearnet sites are still verified.

## v2.6.1 (2026-12-06)

- Removed the brief's untriaged section (and its 👀 / ✅ Mark all buttons)
  and the ✅ Reviewed button on new alerts. Reviewed buttons on alerts already
  posted still work. ⏰ Track deadline and ⏸ Pause site are unchanged.

## v2.6.0 (2026-12-06)

New, both off until you tick them (details in DISCORD_SETUP.md):

- ☀️ Morning brief: one post a day in a #morning-brief forum (default 07:00
  Brisbane time): AU/NZ victims overnight, deadlines in the next 24h,
  untriaged entries with 👀 Show / ✅ Mark all reviewed buttons, movers
  (spikes, quiet and new groups, sites down or seized), re-listings and
  cross-group claims, and coverage against ransomware.live. ☀️ Send brief
  now and `/brief` to preview.
- 🏁 Head start: #head-start shows, for each new victim from a group you
  monitor, whether webmon or ransomware.live saw it first and by how long
  (⚡ win, 🐢 loss, 🤝 tie, ❌ miss after 48h), with a pinned 7 and 30-day
  scoreboard. `/headstart` shows it on demand. Wins-only option.
- ✅ Reviewed is now remembered per site (it used to only edit the message),
  which is what the brief's untriaged count uses.
- ransomware.live claims are kept for 35 days (claims log) for the above. No
  extra API calls: it uses the existing poll. The re-listing check makes up
  to 15 cached searches a day.
- New modules webmon/brief.py and webmon/race.py, and
  tests/feature_test_brief_race.py (31 checks, mocked).

## v2.5.0 (2026-12-06)

Housekeeping release: nothing you see or get alerted about changes.

- The code is split out of the single 7,900-line `webmon_gui.py` into a
  `webmon/` package with one module per job (see "Code layout" in the
  README), and the dashboard page is now `templates/index.html`.
  `webmon_gui.py` still starts it, so the service and `install.sh` are
  unchanged.
- Code was moved, not rewritten. Checked with a mocked end-to-end run
  (checks, alerts, status board, digest, deadlines, every dashboard route)
  against 2.4.1: identical output apart from the version number. That run
  is now `tests/smoke_test.py`.
- `update.sh` now compiles every module and loads the app before restarting,
  so a broken update stops with the old version still running (it used to
  check `webmon_gui.py` only). Rolling back to an older version still works.

## v2.4.1 (2026-12-05)

- Entries pushed onto page 2 are no longer reported as removed. When new
  victims appear and the same number (or fewer) of the LAST entries on the
  page disappear, those are treated as moved to the next page: no 🗑️ removed
  alert, and the log says so. A victim that disappears from the middle of the
  list, or with nothing new added, still alerts. Switch: ⚙ › General.

## v2.4.0 (2026-12-05)

- Channel icons: every channel the bot makes starts with an icon, like the
  group channels: 🔔┃leak-alerts, 🚨┃keyword-hits, ⚙️┃system,
  📊┃status-board, 🗞️┃daily-digest, ⏰┃deadlines, 🌐┃all-claims, 👀┃rl-watch,
  and a flag for country channels (🇦🇺┃australia).
- ✨ Set up Discord for me adds the icon to existing channels that don't have
  one yet. Channels you've already given an icon are left alone.

## v2.3.0 (2026-12-05)

- The daily digest can have its own channel (Daily digest webhook).
- ✨ Set up Discord for me now makes six channels in the webmon category:
  #leak-alerts, #keyword-hits, #system (health), #status-board,
  #daily-digest and #deadlines. An existing #webmon channel is left alone
  and no longer used; delete it if you like.

## v2.2.0 (2026-12-05)

- ✨ Set up Discord for me (⚙ › Discord, needs the bot): creates or reuses
  #leak-alerts, #keyword-hits, #webmon and #deadlines in a "webmon" category,
  makes the webhooks and fills in every box. Safe to click again (reuses
  channels and webhooks).
- Clearer names: "Main webhook" is now "Leak alerts webhook (required)";
  the others are Loud alerts, Health and Status board. Same settings.
- If a webhook in a bot-made channel is deleted, webmon makes a new one in
  the same channel instead of a duplicate channel.
- Settings now show ✓ SAVED (or ✕ NOT SAVED) next to the settings title on
  every change. The bottom "Saved" pop-up was hidden behind the window.

## v2.1.0 (2026-12-05)

- ransomware.live all-claims feed (⚙ › ransomware.live feed › All claims):
  every new claim ransomware.live lists, every group and country, posts to
  #all-claims, 10 to a message. Uses the same request as the keyword watch,
  so no extra API calls. 🚨 marks keyword matches, amber marks your country
  channels, 👁️ means webmon already saw the victim. No backlog.

## v2.0.0 (2026-12-05)

Smarter Discord alerts (detection is unchanged; this is how changes are shown):

- One card per victim: lines that belong to the same victim (a site's card,
  table row or list item) are grouped, so a name and its deadline arrive
  together instead of as separate lines.
- Facts pulled out and shown as fields: website, data size, country (with a
  flag, from the text or the website's country domain), sector from
  ransomware.live, the victim's logo, and the deadline as a live countdown.
  Lines that only repeat those facts are dropped.
- Each victim is labelled: 🆕 new, 📂 data published, ⏰ deadline moved (old →
  new), ✏️ updated (just what changed) or 🗑️ removed.
- A readable first line for phone notifications, e.g. "🆕 RedWire: 1 new ·
  Acme Logistics Pty Ltd (🇦🇺, 1.2 TB)".
- Screenshots cropped to each victim with a highlight box, instead of the top
  of the page. The full page is still attached when it fits.
- ⏰ buttons are named after the victim and track the whole record, so the
  deadline and the name stay together.
- Switch back to the old layout under ⚙ › Discord (Smart victim cards).

## v1.9.1 (2026-12-05)

- Deadline reminders, the countdown board, /deadlines and the dashboard card
  no longer show the site's own countdown text (e.g. "Time remaining: 0d 17h
  51m 55s"), which was frozen at the moment the entry was seen and looked
  wrong once time had passed. The live countdown shows the real time left.

## v1.9.0 (2026-12-05)

- Status icons: group channels and forum threads start with 🟢 while
  monitored, ⏸ while paused and 🔴 while the site is down. They update on
  pause / resume (dashboard, /pause or the button) and on down / back alerts.
  Discord limits a channel to about 2 renames per 10 minutes, so a flapping
  site's icon can lag; webmon retries rather than waiting.
- #deadlines: the bot creates it when you track a deadline (unless you set a
  deadline webhook) and keeps a pinned countdown board there, edited as
  deadlines are added, removed or pass. Reminders go there with the role ping.
- Country channels are created as soon as the feed is switched on, with a
  short "watching" message; countries removed from the list move to Archive.
- The bot now also needs Manage Threads (thread icons) and Manage Messages
  (pinning the board).

## v1.8.0 (2026-12-05)

- Channel per group: with the bot, webmon makes a Discord channel for each
  group you monitor (in a "Leak sites" category) and posts each alert there
  as well as to your main / forum channel, so you can compare. Sites with the
  same channel name share one; renamed groups are renamed; removed groups move
  to "Archive". Each channel gets its own webhook, so alerts still arrive if
  the bot is offline. Set names under ⚙ › Discord.
- Country channels from ransomware.live: new victims in the countries you
  pick (AU by default) post to their own channel, e.g. #australia. No
  backlog; each post says if webmon already saw the victim and has a ⏰ Track
  button.
- ransomware.live watch list: names checked only against ransomware.live,
  managed under ⚙ or with /rlwatch add / remove / list. Hits go to #rl-watch.
- ransomware.live can now be checked every 1 to 30 minutes, with a monthly
  call estimate shown against the fair-use figure.
- Click "Invite bot" again after updating: the bot now needs Manage Channels
  and Manage Webhooks.

## v1.7.0 (2026-12-05)

- ⏰ Deadlines: click ⏰ next to a new entry (site page, or the button on a
  Discord alert) to follow its publication deadline. webmon reads the date
  from the entry, or asks for one. Reminders go to Discord (and Telegram) at
  24h, 1h and when the deadline passes. A Deadlines card on the dashboard
  counts them down. Only entries you pick are tracked.
- With the Discord bot online, alerts are sent by the bot so they carry
  buttons: ⏰ Track deadline, ✅ Reviewed, ⏸ Pause site. Webhooks still send
  them (without buttons) if the bot is offline. Click "Invite bot" again
  after updating so the bot can post in forum threads.
- New bot commands: /track, /untrack, /deadlines, /search, /group.
- ransomware.live (free PRO API key, ⚙ › ransomware.live): /search looks
  through your sites' history and every group ransomware.live tracks;
  /group shows a group's profile, leak sites and latest victims; new-entry
  cards show other groups claiming the same victim; your keyword list is
  checked against ransomware.live's newest claims every 30 minutes.
  It's a Discord-only feed: nothing is added to webmon's sites, history or
  dashboard, and its alerts don't go to Telegram or Home Assistant.

## v1.6.2 (2026-12-05)

- Live countdown timers (e.g. "Time remaining: 0d 17h 51m 55s") no longer
  count as a change. A real change on the same line, such as a new
  publication deadline date, still alerts.

## v1.6.1 (2026-12-04)

- All settings (check frequency, Telegram, keywords, Home Assistant, Discord,
  Discord bot) moved into a ⚙ popup with a tab for each. A green dot on a tab
  means it's switched on. Full screen on phones.
- ⟳ CHECK button in the header (icon only on phones).
- Discord site down / back alerts show the last 20 checks as green and red
  squares, like the dashboard. The status board shows the last 10 per site.

## v1.6.0 (2026-12-04)

- Discord alerts, set up in the new Discord card (see DISCORD_SETUP.md):
  change alerts with screenshot and one card per new entry, keyword and
  priority alerts with a role ping, site down / back, Tor down / back,
  monitoring started / stopped, a live status board and a daily digest.
  Forum channels get one thread per site.
- Seizure detection: a site that starts showing law-enforcement seizure
  wording sends a loud alert to Discord, Telegram and Home Assistant.
- Optional Discord bot with slash commands to check, pause, resume, flag
  priority, view screenshots and changes, and manage keywords.
- The ⟳ update-check button now looks like the other buttons.
- Fix: saving settings can no longer change the built-in defaults while
  webmon is running.

## v1.5.6 (2026-11-14)

- Clicking a site shows the screenshots from its last 3 changes side by side
  (newest first), so you can compare them visually. Click one to open it full
  size. Older ones are deleted as new changes come in; removing a site deletes
  its screenshots too. Starts collecting from the next change.
- The UPDATE and ⟳ buttons next to the version now look like the other buttons.

## v1.5.5 (2026-11-14)

- ⟳ button next to the version checks GitHub for updates straight away,
  instead of waiting for the 10-minute check. Shows "Up to date" or brings
  up the UPDATE button.
- Interlock: the "INTERLOCK" heading no longer shows as added/removed noise.

## v1.5.4 (2026-11-14)

- More space between a site's address, its uptime strip and its buttons.

## v1.5.3 (2026-11-14)

- Site buttons are now four small icons (edit, priority bell, pause/play,
  remove) with labels on hover, about half the width they were, so addresses
  get more room. The bell fills red when priority is on.

## v1.5.2 (2026-11-14)

- Screenshot Gallery: paused sites move to a small, greyed-out PAUSED row
  under the active screenshots, each showing the date of its last check.
  Resuming a site puts it back in the main gallery. The row hides when
  nothing is paused.
- Keyword Watch: the "keyword matches are always priority alerts" note is now
  a hover tooltip on the card title (ⓘ), so the card stays compact.
- UPDATE button next to the version when GitHub has newer commits (checked
  every 10 min). It runs update.sh and reloads the page when the app is back.
  Needs passwordless sudo for `systemctl restart webmon`; if that's missing
  the button says the exact line to add. Prod only.

## v1.5.1 (2026-11-13)

- Settings are a 2x2 grid: Check Frequency, Telegram Alerts, Keyword Watch,
  Wake-Me-Up. Wake-Me-Up is its own card. Cards in a row match height and
  their buttons line up at the bottom. Phones still show one column.
- Keyword Watch says that keyword matches are always priority alerts (keyword
  channel + Home Assistant, once per keyword per site); also on hover.
- Nickname and PRIORITY site buttons use the dark theme (missed from the
  v1.5 merge).

## v1.5 (2026-11-13)

- Monitored Sites: each site shows its last 20 checks as a strip of green
  (up) and red (down) blocks, oldest on the left, with an "x/20 UP" count.
  Tells a site that's been down for hours apart from one that failed a few
  checks. Starts filling from the first check after updating.
- The OK / ERROR badge is gone from each site (the strip shows it). CHANGED,
  BASELINE, PAUSED, PRIORITY and API badges stay.
- Site buttons have fixed widths, so they line up on every row, including
  paused sites (RESUME is wider than PAUSE). On paused sites everything but
  RESUME is dimmed. Nickname and PRIORITY buttons now use the dark theme
  instead of the browser's light grey; PRIORITY ON reads "🚨 PRIORITY".
- Manual "Check Now" errors now mark the site as down, same as scheduled checks.

## v1.4 (2026-11-13)

- Mobile layout: on phones the page uses tighter spacing, bigger buttons,
  two screenshots per row and a full-screen site detail view. Text boxes no
  longer make iPhone zoom in. Desktop layout is unchanged.
- Can be added to a phone's home screen and opens like an app.
- Onion sites: a quick plain fetch warms up the Tor route before the browser
  render, so the first browser load is less likely to time out.
- Keywords show as compact chips; fired keywords are tinted, hover for sites.

## v1.3 (2026-11-13)

- Screenshot Gallery is now the first card, followed by Monitored Sites.
- Drag ⋮⋮ on a site to reorder the list. The order is saved and also used for
  the gallery and the check order (`POST /api/urls/order`).

## v1.2 (2026-11-13)

### Deployment
- Runs as a systemd service (`webmon`): starts on boot, restarts on crash.
  Previously prod and dev were started by hand and stayed down after a reboot.
- `install.sh` for first setup (own `.venv`, packages, Chromium, `.env`,
  service, health check). `--migrate-from-dev` promotes dev's sites, keywords,
  history and screenshots into prod; `--tidy` moves old copies into
  `~/webmon-archive/`.
- `update.sh`: pull, syntax check, restart, confirm version. Takes a tag to
  switch or roll back.
- Port, file locations, prod/dev and monitor autostart come from `.env`
  (`WEBMON_*`), so prod and dev are the same code.
- Monitoring starts automatically on launch (`WEBMON_AUTOSTART=1`).
- Tor check runs in the background so the UI is up immediately.

### INC
- Disclosures list now read from INC's API (`perPage=1000`) with the new
  `api_format: inc_list`: one line per victim (name, country, publish status,
  categories, start of write-up). No more 15-row pagination "removals", no
  render lottery.
- New INC blog (Next.js, Nov 2026) was alerting on every check because its
  per-post view counter changes on every visit. New `inc_news` layout profile,
  recognised from the page itself: compares name + excerpt only, one line per
  post, waits for the cards to load. View counters added to the global
  volatile list as a backstop.

### Detection
- Layout profiles (`SITE_PROFILES`): settings for a known layout applied
  automatically when the page matches, or forced with `profile`.
- `block_fields` / `block_exclude_selectors`: build a block from chosen parts.
- Minimum-content guard: below `render_min_blocks` is a failed load, never
  baselined or diffed, including on the first check.
- Quiet re-baseline when the extraction format changes, instead of a
  whole-page alert.

### Keyword watch
- ↺ RESET on fired keywords to re-arm them. Removing a keyword clears its
  fired history. `POST /api/keyword/reset`.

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
