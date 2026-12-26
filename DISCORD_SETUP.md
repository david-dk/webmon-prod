# Discord setup for DKrypt webmon

## 1. Dependencies

Nothing to do by hand. `pillow` (screenshot previews) and `discord.py` (the
optional bot) are in `requirements.txt`, so `./update.sh` installs them.

## 2. Make a server and turn on Developer Mode

1. In Discord, click **+** in the server list, then **Create My Own**, then **For me and my friends**. Name it, e.g. `DKrypt Intel`.
2. Click the cog next to your name (User Settings), then **Advanced**, then turn on **Developer Mode**. This adds "Copy ID" to right-click menus, which you need for role and server IDs.

## 3. Quickest: let the bot set it up

Once the bot is on (step 6), go to **⚙ › Discord** and click **✨ Set up
Discord for me**. The bot creates (or reuses, by name) `#leak-alerts`,
`#keyword-hits`, `#system`, `#status-board`, `#daily-digest` and `#deadlines`
in a **webmon** category, makes a
webhook in each and fills in every box. Safe to click again. Skip the rest of
this step if you use it.

### Or by hand: one webhook per channel

Create webhooks (the alerts)

A webhook is a secret URL that lets webmon post into one channel. Only the **main** one is required.

Suggested channels:

| Channel | Type | Box under ⚙ › Discord | What lands there |
|---|---|---|---|
| `#leak-alerts` | Forum (or Text) | Leak alerts webhook | Change alerts with screenshot and victim cards |
| `#keyword-hits` | Text | Loud alerts webhook | Keyword matches, priority-site updates and seizure alerts, with a role ping |
| `#webmon-ops` | Text | Ops webhook | Site down/back, Tor down/back, monitor start/stop |
| `#status` | Text | Status board webhook | One live message, edited after every check |

**To create a channel:** click **+** next to "Text Channels", choose **Text** or **Forum**, name it.

A **Forum** channel for `#leak-alerts` is the best option: each threat actor gets its own thread, so INC, Interlock and the others each have their own timeline. If you use a Forum, tick **Forum mode** under the main webhook.

**To create a webhook for a channel:**

1. Hover the channel and click the cog (**Edit Channel**).
2. Go to **Integrations**, then **Webhooks**, then **New Webhook**.
3. Optionally rename it and give it an avatar.
4. Click **Copy Webhook URL**. It looks like `https://discord.com/api/webhooks/1234.../AbCd...`
5. Paste it into the matching field in webmon under **⚙ › Discord**. The box turns green when the URL format is valid.

Treat webhook URLs like passwords. Anyone who has one can post to that channel. If one leaks, delete it in the same Integrations screen and make a new one.

## 4. Role ping for keyword, priority and seizure alerts

1. Go to **Server Settings › Roles › Create Role**, name it e.g. `IR-Team`, and give it to yourself (**Members** tab).
2. Right-click the role and choose **Copy Role ID**.
3. Paste the ID into **Ping on keyword / priority / seizure**. Or type `everyone` or `here`.
4. Leave `#keyword-hits` unmuted on your phone. That is the channel that should wake you up.

## 5. Turn it on and test

Under **⚙ › Discord**:

1. Tick **Enabled**.
2. Click **Test main**, **Test keyword ping** and **Test ops**.
3. Click **Send sample alert** to see a full change alert (uses your first site's last change).
4. Click **Post / refresh status board**, then in Discord hover that message, click **⋯ › Pin Message**. It is edited in place after every check from then on.

If a test fails, the error tells you why. The common ones:

- "tick Forum mode": the webhook is in a Forum channel.
- "untick Forum mode": the webhook is in a normal text channel.
- "webhook was deleted": make a new one.

If you move webhooks to new channels, click **Reset threads** so webmon forgets the old thread and status-board IDs.

## 6. Optional: the slash-command bot

The bot lets you control webmon from Discord (including your phone):

| Command | Does |
|---|---|
| `/status` | Status board on demand |
| `/check [site]` | Check one site or all of them now |
| `/pause site` / `/resume site` | Pause or resume a site |
| `/priority site on/off` | Every change on that site escalates |
| `/screenshot site` | Latest screenshot |
| `/changes site` | Last recorded change |
| `/digest` | Last-24h summary |
| `/monitor start` / `/monitor stop` | Scheduled monitoring on or off |
| `/keyword add` / `remove` / `list` | Manage keyword watch |
| `/track entry` / `/untrack` / `/deadlines` | Follow a victim's publication deadline |
| `/search acme` | Your sites' history, plus ransomware.live if set up |
| `/group akira` | A group's profile from ransomware.live |
| `/rlwatch add` / `remove` / `list` | Names to watch for on ransomware.live (hits in #rl-watch) |
| `/brief` | Preview today's morning brief (only you see it) |
| `/headstart` | Head-start scoreboard: webmon vs ransomware.live |

Site names autocomplete from your nicknames.

**Register the bot:**

1. Go to <https://discord.com/developers/applications> and sign in.
2. Click **New Application**, name it `DKrypt webmon`, accept the terms.
3. Open the **Bot** tab in the left menu.
   - Click **Reset Token**, then **Copy**. This is the bot token. You only see it once; reset it again if you lose it.
   - Leave all three "Privileged Gateway Intents" **off**. The bot doesn't need them.
   - Optional: turn off **Public Bot** so nobody else can add it to their server.
4. In webmon under **⚙ › Discord Bot**:
   - Paste the token into **Bot token**.
   - Right-click your server icon in Discord, choose **Copy Server ID**, and paste it into **Server ID**. Commands then appear instantly and only work in your server.
   - Optional: put the `IR-Team` role ID in **Allowed role ID** so only that role can run commands.
   - Tick **Enabled**.
5. Click **Invite bot to server**. The link is built from your token. Pick your server and click **Authorise**. The bot only asks for View Channel, Send Messages, Embed Links and Attach Files.
6. The status pill should change to **online**. In any channel, type `/` and the webmon commands appear.

If the pill says "not installed", run `./update.sh` again (it installs `requirements.txt`), or `.venv/bin/pip install discord.py` in the install folder, then `sudo systemctl restart webmon`. If it says the token was rejected, reset the token in the Developer Portal and paste the new one.

## Buttons and deadlines (1.7)

While the bot is online it sends change and keyword alerts itself, so they
carry buttons:

- **⏰ Track deadline** (one per new entry): start reminders for that victim.
  If webmon can't find a date in the entry, it asks you for one.
- **⏸ Pause site**: pauses that site.

Reminders arrive at 24 hours, 1 hour, and when the deadline passes. They go
to the **Deadline reminders webhook** if you set one (a `#deadlines` channel
works well), otherwise the keyword channel, otherwise the main one.

After updating to 1.7, click **Invite bot to server** again and authorise.
That gives the bot permission to post in forum threads. Until then, alerts
in a forum channel still arrive by webhook, just without buttons.

## Channel per group (1.8)

1. Click **Invite bot to server** again under **⚙ › Discord Bot** and
   authorise. The bot now asks for **Manage Channels** and **Manage
   Webhooks**. If you gave it Administrator, skip this.
2. Under **⚙ › Discord**, tick **Also post each alert to a channel for its
   group**, check the channel names (sites with the same name share a
   channel), and click **Create / sync channels now**.

The bot makes a **Leak sites** category with one channel per group. Alerts
still go to your main or forum channel as well, so you can compare the two.
Adding, renaming or removing a site creates, renames or archives its channel.

## #client-watch (2.15)

The bot makes **#client-watch** in the webmon category: Client Watch from the main
page as one live message, with each client, group and status. It is edited when a
status changes, so it doesn't notify you. Alerts still go to #keyword-hits and
#deadlines. Add clients on the main page or with `/keyword add`. Turn it off in
**Settings › Discord Alerts**.

⏰ on an alert reads the timer from the site. If it has to open the site first,
the answer takes up to a couple of minutes. It asks for a time only if it can't
find one.

## Status icons and #deadlines (1.9)

Give the bot two more permissions: **Server Settings › Roles › DKrypt webmon
› Permissions**, turn on **Manage Threads** (forum thread icons) and **Manage
Messages** (pinning the countdown board), then **Save Changes**.

- Group channels and forum threads show 🟢 monitored, ⏸ paused, 🔴 down.
  Switch these under **⚙ › Discord**.
- Track a deadline and the bot makes **#deadlines** with a pinned countdown
  board. To use your own channel instead, paste its webhook into **Deadline
  reminders webhook**.

## ransomware.live (1.7)

1. Sign up at my.ransomware.live and generate an API key (free).
2. In webmon, go to **⚙ › ransomware.live feed**, paste the key, tick **Enabled**,
   and click **Test key**.
3. Optional: tick **Post new victims in these countries to their own
   channel** (AU is filled in) and pick how often to check (1 to 30 minutes).
   The bot creates #australia in a **ransomware.live** category.
4. Optional: tick **Post every new claim to #all-claims** for a catch-all of
   every new claim, all groups and countries.

## Morning brief (2.6)

One post a day in a **☀️┃morning-brief** forum channel. The bot makes it in the
webmon category the first time the brief is switched on. Each day is its own
post, titled with the date and the headline numbers
(`☀️ Mon 7 Dec · 🇦🇺🇳🇿 3 · ⏰ 2`), so the forum list reads like a log.

Turn it on under **⚙ › Discord › What gets sent › ☀️ Morning brief**. Pick the
hour, the city (Brisbane is AEST all year; Sydney, Melbourne and Hobart follow
daylight saving) and the countries for the first section. **☀️ Send brief now**
posts one straight away (marked 🧪), and `/brief` previews it just for you.

| Section | What's in it |
|---|---|
| 🇦🇺🇳🇿 Overnight | Victims in your brief countries since the last brief, from your sites and ransomware.live. 👁️ = webmon had it first |
| ⏰ Deadlines | Publication deadlines in the next 24 hours, tracked or not, as live countdowns |
| 📈 Movers | Groups that spiked against their 7-day average, went quiet, or are new; your sites that are down or show seizure wording |
| 🔁 Re-listings | Victims a group has listed before, or that more than one group claims |
| 🔭 Coverage | How many of ransomware.live's claims come from groups you monitor, the biggest gaps, and yesterday's head start |

- It sends once a day, from the chosen hour until 5 hours after it, so a webmon
  that was off at 7:00 still sends when it starts.
- Without the bot it goes to the daily digest channel.
- Movers, coverage and re-listings need ransomware.live on. "Quiet" and "new"
  groups need 14 days of data first.

## Head start (2.6)

Turn it on under **⚙ › ransomware.live feed › 🏁 Head start**. The bot makes
**🏁┃head-start** in the webmon category, with a pinned scoreboard.

When a group you monitor posts a victim, webmon compares ransomware.live's own
"discovered" time with when one of your sites first showed it:

- ⚡ **win:** webmon first, and by how long
- 🐢 **loss:** ransomware.live first
- 🤝 **tie:** within a minute
- ❌ **miss:** webmon still hadn't seen it 48 hours later, with the reason when
  a site was paused or failing

Not raced: victims already on the page when webmon took the site's baseline,
and ones webmon saw more than 3 days earlier (a re-listing, not the same post).
Groups are matched by the site's group name or nickname ("INC Ransom" =
`incransom`), so name your sites after the group.

Untick **Post losses and misses too** to post wins only; the scoreboard still
counts everything. It uses the request webmon already makes to ransomware.live,
so there are no extra API calls.

## Phone notifications (2.6.3)

Android and iOS show a message's text as typed, so alerts are written for the
lock screen:

- The first line is plain text: no `**`, backticks or backslashes. The role
  ping comes last, so the start of the line says what happened.
- The sender name says what it is: **Leak alert**, **Keyword hit**,
  **Possible seizure**, **Deadline**. Alerts the bot posts (the ones with
  buttons) still show the bot's name, but the line under it is the same.
- These post **silently** (Discord's @silent: in the channel, no phone
  notification): site down/back, Tor, monitor start/stop (`ops`), the status
  board (`status`), the daily digest and morning brief (`digest`), and the ransomware.live feeds and head-start posts (`feed`).

To change it, edit `~/webmon_gui_dev_config.json`:

| Key | Default | Does |
|---|---|---|
| `discord_clean_push` | `true` | `false` turns all of the above off |
| `discord_typed_names` | `true` | `false` keeps `discord_username` on every post |
| `discord_silent_kinds` | `["ops", "status", "digest", "feed"]` | Remove a kind to get pushes for it again; add `"group"` to silence the copies in actor channels if you watch #leak-alerts instead; `[]` = nothing silent |

On the phone, per channel (long-press the channel › Notifications): `#keyword-hits`
on **All messages**, leak alerts on **All messages** or **Only @mentions**, and
the rest can stay as they are, since they no longer push.

## Notification line and pictures (2.7.5)

The line your phone shows is the type of alert, then up to three company
names, e.g. `🗑️ Removed · Farrer & Co` or `🆕 2 new, 1 removed · A, B, C`. The
screenshot and victim crops follow in a second, silent message right under the
alert, so the notification has no picture. To put pictures back inside the
alert, set `"discord_images_below": false` in the config file.

## Live board and batch alerts for 2027 (2.8)

With the bot on, webmon makes **#2027-board** on the next check of either 2027
address and edits its one message after every check. Buttons under it list
New, Publishing soon, AU + NZ and All victims (only you see the list), and
**Check now** runs a check. Mute the channel if you like: it never pings.

When 5 or more victims land in one check you get one message, with the full
list in a silent thread under it.

For AU, NZ and keyword matches you also get an alert when a timer is extended or
cut short, and a reminder 1 hour before it runs out.

Settings, in the config file: `discord_board_deadline_alerts` and
`discord_board_reminders` (on/off), `discord_boards` (on/off), `discord_batch_min`
(5; 0 = off), `discord_board_countries` (AU, NZ).

## What each alert looks like

- **Change alert** (green, or amber for removals only): nickname, `+N new · -N removed`, a diff block, the URL, when the previous change was, and a screenshot preview. The full-page PNG is attached when it fits. Each new victim gets its own card (up to 9). Cards that contain a watched keyword are red. Long diffs come with a `changes.txt` attachment.
- **Keyword match / priority site updated** (red, pings your role): the keyword and the line it was found in, or the full change for a priority site, plus a screenshot. Fires alongside the Telegram keyword chat and the Home Assistant webhook.
- **Possible seizure** (blue, pings your role, also goes to Telegram and Home Assistant): sent when a site starts showing law-enforcement wording. It works even though seizure pages are tiny and would otherwise be skipped as "didn't load fully". Edit the phrases under ⚙ › Discord.
- **Site down / back**: after N failed checks in a row (default 3), then a recovery alert with the downtime. Both show the last 20 checks as 🟩/🟥 squares, like the dashboard.
- **Tor down / back** and **monitor started / stopped** go to the ops channel.
- **Status board**: one message with every site, its last check and change (shown in each viewer's own time zone), new entries in the last 24h, and the time of the next check.
- **Daily digest**: new and removed entries per actor, a 7-day trend against the week before, keyword hits, and failing sites.

## Files

- Config: `~/webmon_gui_config.json` (Discord settings are the keys starting with `discord_`)
- Discord bookkeeping: `~/webmon_gui_state_discord.json` by default, or `WEBMON_DISCORD_STATE` in `.env` (thread IDs, status-board message ID, last digest date). Safe to delete; it is rebuilt.
- 2.6: the same file holds the last brief date. The ransomware.live file (`~/webmon_gui_state_rlive.json`) holds the 35-day claims log and the head-start results.
