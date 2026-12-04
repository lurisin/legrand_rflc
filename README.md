# Legrand RF Lighting Control

<!-- ha-marketplace:exclude-start -->
[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=lurisin&repository=legrand_rflc&category=integration)
<!-- ha-marketplace:exclude-end -->

A [Home Assistant](https://www.home-assistant.io/) custom integration for the **Legrand LC7001 Whole House Lighting Controller**.

Control your Legrand RF light switches and dimmers directly from Home Assistant — entirely over your **local network**, with **no cloud dependency**.

> **This is a fork** of [MichaelB2018/legrand_rflc](https://github.com/MichaelB2018/legrand_rflc). It adds:
>
> - the [All On / All Off](#all-on--all-off) actions, which switch every zone of the house at the same instant;
> - light states that stay right after a reconnection or a hub restart (see [Reconnection and hub restarts](#reconnection-and-hub-restarts));
> - the standard light icons: a bulb when on, a crossed-out bulb when off.
>
> Report problems with this version in [this repository's issues](https://github.com/lurisin/legrand_rflc/issues).

---

## What You Need

- A **Legrand LC7001** hub ([product page](https://www.legrand.us/wiring-devices/electrical-accessories/miscellaneous/adorne-hub/p/lc7001)), connected to your local network
- **Home Assistant** 2024.1 or newer
- The LC7001's **IP address** (see [Finding Your Hub's IP Address](#finding-your-hubs-ip-address) below)
- The hub's **local password**, if you've set one (most people haven't)

---

## What You Get

Once installed, every light zone configured on your LC7001 appears as a Home Assistant light entity:

- **Switches** — on/off control
- **Dimmers** — on/off, brightness slider, and transition/fade support
- **Real-time updates** — when someone uses a physical switch, Home Assistant updates instantly
- **Diagnostic sensors** — zone count, time zone, DST status, location, add-a-light mode, and the hub's last restart on the hub device
- **Reliable states after a reconnection or a hub restart** (see [Reconnection and hub restarts](#reconnection-and-hub-restarts))
- **All On / All Off actions** — switch the whole house at the same instant (see [All On / All Off](#all-on--all-off))

---

<!-- ha-marketplace:exclude-start -->
## Installation

### Option 1: Home Assistant Marketplace (Recommended, Home Assistant 2026.11+)

Click the button below to open this repository in the Marketplace of your Home Assistant instance, then click **Install** and restart Home Assistant.

> **Note:** the Marketplace catalog lists the original repository, not this fork. If the Marketplace does not offer this repository, use [Option 3](#option-3-manual-installation).

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=lurisin&repository=legrand_rflc&category=integration)

### Option 2: HACS (Home Assistant before 2026.11)

[HACS](https://hacs.xyz/) is the Home Assistant Community Store — a one-click way to install and update custom integrations.

1. Make sure HACS is installed. If not, follow the [HACS installation guide](https://hacs.xyz/docs/use/).
2. In Home Assistant, go to **HACS** → **Integrations**.
3. Click the **⋮** menu (top right) → **Custom repositories**.
4. Paste this URL: `https://github.com/lurisin/legrand_rflc`
5. Set the category to **Integration** and click **Add**.
6. Search for **Legrand RF Lighting Control** and click **Install**.
7. **Restart Home Assistant** (Settings → System → Restart).

After the restart, continue to [Configuration](#configuration) below.

### Option 3: Manual Installation

Use this if you don't have HACS or prefer to manage files yourself.

1. **Download** the latest release from [GitHub](https://github.com/lurisin/legrand_rflc/releases), or clone/download the repository.

2. **Locate your Home Assistant config directory.** This is the folder that contains your `configuration.yaml` file. Common locations:
   - **Home Assistant OS / Supervised**: `/config/`
   - **Docker**: The volume you mounted as `/config`
   - **Core (venv)**: `~/.homeassistant/`

3. **Create the folder** `custom_components/legrand_rflc/` inside your config directory, if it doesn't already exist:
   ```
   config/
   └── custom_components/
       └── legrand_rflc/
   ```

4. **Copy all integration files** into that folder. When done, it should look like this:
   ```
   config/
   └── custom_components/
       └── legrand_rflc/
           ├── __init__.py
           ├── config_flow.py
           ├── const.py
           ├── diagnostics.py
           ├── hub.py
           ├── icons.json
           ├── light.py
           ├── reboot.py
           ├── reconcile.py
           ├── sensor.py
           ├── services.py
           ├── services.yaml
           ├── manifest.json
           ├── strings.json
           ├── quality_scale.yaml
           ├── py.typed
           ├── brand/
           │   ├── icon.png
           │   ├── icon@2x.png
           │   └── logo.png
           └── translations/
               └── en.json
   ```

   > **Tip:** You don't need to copy `tests/`, `conftest.py`, `README.md`, `LICENSE`, `hacs.json`, or `.gitignore` — those are development files.

5. **Restart Home Assistant** (Settings → System → Restart).

After the restart, continue to [Configuration](#configuration) below.
<!-- ha-marketplace:exclude-end -->

---

## Configuration

### Step 1: Find the Integration

1. Go to **Settings** → **Devices & Services**.
2. Click **+ Add Integration** (bottom right).
3. Search for **Legrand RF Lighting Control**.

> **Tip:** If it doesn't appear, make sure you restarted Home Assistant after installation.

### Step 2: Enter Your Hub Details

You'll see a form with two fields:

| Field | What to Enter |
|-------|---------------|
| **Host** | The IP address of your LC7001 hub (e.g., `192.168.1.50`). See below for how to find it. |
| **Password** | The local password, if you've set one on the hub. **Leave blank if you haven't set a password** (this is the default). |

Click **Submit**. The integration will test the connection. If everything works, your lights will appear within a few seconds.

### Step 3: Check Your Devices

Go to **Settings** → **Devices & Services** → **Legrand RF Lighting Control**. You should see:

- **1 hub device** ("Whole House Lighting Controller") with diagnostic sensors
- **1 device per light zone** — each with a light entity you can control, and connected via the hub: its device page shows "Connected via Whole House Lighting Controller" (or the name you gave the hub device)

All your lights are now available in dashboards, automations, and scripts.

---

## All On / All Off

The integration adds two actions (services) that switch the whole house at once:

| Action | What it does |
|--------|--------------|
| `legrand_rflc.all_on` | Turns on every Legrand zone of the house at the same time. |
| `legrand_rflc.all_off` | Turns off every Legrand zone of the house at the same time. |

Neither action takes any field: no target, no brightness, no transition.

```yaml
# Example: a script step or an automation action
- action: legrand_rflc.all_off
```

### Why not just turn off a group of lights?

When Home Assistant turns lights on or off one by one (a group, an area, a script, or a scene stored on the hub), the LC7001 sends one radio packet per zone, about 0.6 seconds each. With 20 lights, the last one reacts many seconds after the first. These two actions use the same command as the "All On / All Off" button of the Legrand app: the hub sends a **single** radio packet that every device of the house obeys at the same instant.

### Limits

- **They act on every Legrand zone of the house.** There is no way to pick a subset: for a subset, use the normal `light.turn_on` / `light.turn_off` actions.
- **There is no per-zone confirmation.** A device that misses the radio packet stays as it was, while the hub (and so Home Assistant) shows it as on or off. Using the device, or switching it from Home Assistant, brings the two back in sync.
- **All On sets dimmers to 100%.** All Off does not change the brightness level the hub stores for a dimmer.

If you have more than one LC7001, the command goes to every hub that is connected and authenticated. The action fails with an error if no hub is available, if a hub rejects the command, or if a hub does not answer within 5 seconds.

---

## Reconnection and hub restarts

The integration keeps one connection to the hub. The hub sends something at least every 5 seconds (a ping when it has nothing else to say). After 20 seconds without anything, the integration closes the connection and connects again at once; if the hub does not answer, it tries again after 1, 2, 4… seconds, up to about 4 minutes between attempts.

### After a reconnection

- While the connection is down, the lights and the hub's sensors are **unavailable**. A light command that was still waiting for the hub's reply when the connection dropped fails at once with "the hub is not connected", instead of waiting for the 5-second timeout. All On / All Off still wait the 5 seconds and then report that the hub did not confirm the command.
- As soon as the hub accepts the connection again, the integration asks it for the state of every zone. Each reply is applied when it arrives, so the refresh takes a few seconds; commands and wall switches work normally meanwhile. A zone that has not answered after 10 seconds is asked again, and one still missing after 20 seconds is logged. If the hub restarted, an off for such a zone that Home Assistant shows on is still sent as on, then off (see "Turning a light off during a hold").

### Why a hub restart matters

The LC7001 keeps the on/off state of its zones in memory only. After a restart (a power cut, a firmware update, or the hub's own watchdog) it believes that **every zone is off** and every dimmer at 100%, whatever the lamps really do, and it never asks the devices. Two things follow:

- after the reconnection the hub reports the lamps that are still on as off;
- the hub drops an "off" for a zone it believes off: it sends nothing over the radio. An automation that turns those lamps off later does nothing, and they stay on.

So, after each reconnection, before it believes an "off" for a lamp that Home Assistant shows on, the integration decides whether the hub restarted while the connection was down.

### How a restart is detected

The integration compares what the hub sent in the last session with what it sends in the new one. The first signal that decides wins:

| Tier | Signal | Verdict |
|------|--------|---------|
| R0 | The hub's MCU identifier changed: another hub answers at that address | unknown |
| R1 | The hub announced a restart before the connection dropped (watchdog, system restart, firmware install, forced restart) | restarted |
| R2 | The hub's clock was set in the last session and is now back near the value it starts from at power on (the hub has had no internet since it started) | restarted |
| R3 | `firstSystemTime`, the time of the hub's first clock sync since it started | same: not restarted; different: restarted |
| R4 | The hub's memory allocation counters went backwards | restarted |

How long it takes:

- An announced restart (R1) is known as soon as the hub accepts the connection again.
- If the hub's clock was set before the restart but the hub has no internet after it, the hub's reply about its clock (R2) shows the restart within seconds.
- If the hub had no internet before the restart either, its clock proves nothing; the proof is its memory counters (R4), in its first memory broadcast after the restart, one to two minutes after it starts, or later when the hub's name lookups get no answer (it tries to set its clock before each broadcast). If the last session saw no such broadcast, or the proof comes after the limit below, the verdict is "unknown".
- With internet, the hub sets its clock as it starts, so the proof is its first diagnostics broadcast after the restart (R3), one to two minutes after it starts: count **2 to 3 minutes after the restart**.
- If nothing decides within **210 seconds** of the reconnection, the verdict is "unknown".

Only a "restarted" verdict makes the integration send anything. In every other case the hub's report wins, as it did before this version.

### What happens to the lights

- A zone that Home Assistant shows off, or whose report is anything but the state after a restart (on at any level, or a dimmer off at a level other than 100%), is shown as the hub reports it, at once.
- A zone that Home Assistant shows **on** and that the hub reports off (at 100% for a dimmer) is **held**: Home Assistant keeps showing it on until the verdict, for at most 210 seconds after each reconnection.
  - **Restarted:** the integration re-asserts the zone. It sends "on", with the dimmer's last level as the hub reported it, one zone at a time and once, and waits up to 10 seconds for the hub to show the zone on. A lamp that is already on should not change (not verified: the switch and dimmer firmware is not available), it ramps at the hub's default rate, and once the hub shows the zone on it knows its state again, so a later "off" really turns it off (see the limit on failed re-asserts). Zones that Home Assistant showed off get no command.
  - **Not restarted:** the hub's report wins (someone switched the lamp off at the wall during the outage), and the zone is shown off.
  - **Unknown:** the hub's report wins and a warning is logged. If a proof of a restart comes later, nothing is sent; another warning lists the zones that were shown off and may still be on.
- Newer information ends a hold and wins: All On / All Off from Home Assistant, as soon as it is called, and a command from Home Assistant for that zone. A wall switch, another app or a hub scene ends it when the hub's broadcast for that zone arrives. A re-assert sent just before that broadcast arrives (about one network round trip) is handled by the hub after the switch, and turns the lamp back on.
- If the connection drops again during a hold, the zone stays held and the next connection is compared with the last session that was settled.
- A zone that such a dropped connection had already settled (its report shown, a wall switch or All On / All Off, a command from Home Assistant that was sent to the hub, or a confirmed re-assert) is compared with that connection instead: only a restart since then re-asserts it, so an off made at the wall in between is kept. A command that sent nothing, such as an off still waiting for a re-assert when the connection dropped, does not count.
- A restart is logged and listed once, with every zone re-asserted for it, even when the re-asserts spread over connections that dropped.

### After a Home Assistant restart or a reload

Since version 1.3.0 the integration remembers, across a Home Assistant restart and a reload of the integration, what Home Assistant showed of each light (on or off, and a dimmer's level as the hub reported it) and what it knew about the hub's current boot. It writes them about 3 seconds after each change (during a burst of changes at least every 30 seconds), in `.storage/legrand_rflc.<entry id>`, and at once when the integration is unloaded; a write still pending when Home Assistant stops is made then. A light that is unavailable keeps the state it showed before, and a held light is saved on. Removing the integration deletes the file.

When the integration starts again, its first connection to the hub is handled like a reconnection, compared with what was saved:

- A light saved **on** that the hub reports off (at 100% for a dimmer) is created on, at its saved level, and **held** until the verdict. If the hub restarted, it is re-asserted at the saved level, one light at a time, as after a reconnection. It is never shown off in between: it goes from unavailable straight to on. This holds however long Home Assistant takes to set the lights up, if the hub answers them late (up to 210 seconds without any answer), and if the hub's first connection ends before it is established.
- Every other light is created as the hub reports it, at once, and takes commands normally from the first second. A plain Home Assistant restart adds no wait and no blink for these lights.
- If the hub restarted but a light saved **on** could not be created then (its report from the hub was lost, or the connection ended first), the warning names it ("not created, re-asserted at the next start") and the saved data marks it as forgotten by the hub. At the next start it is created on and held like the others, and re-asserted once the verdict is in, also if the hub did not restart again: the hub still believes it off since the restart that forgot it. Anything newer about it cancels this: a wall switch or another app changing it (also while it has no light), All On / All Off sent while this hub is connected, a command from Home Assistant, or another hub answering at the hub's address (a different MCUID). It is re-asserted once, whatever the outcome; if the verdict is "unknown" (no proof, or another hub), the hub's report wins.
- If the hub did not restart (only Home Assistant restarted), the hub's report wins: a light switched off at the wall while Home Assistant was down is shown off once the verdict is in, usually within 2 minutes.
- Without saved data (the first start after installing 1.3.0) the hub's report is used as it is, as in 1.2.0. If the saved data cannot be used, a warning says so and the same happens. A file that is not valid JSON is moved aside by Home Assistant itself, which then shows a repair.

How the verdict works after a restart of Home Assistant:

- R0, R3 and R4 compare values that belong to the hub's boot, so they work across a restart. R1 does too.
- R2 compares how long the hub has been running with the time since the saved clock reading, measured with Home Assistant's clock. It is the usual power-cut case: the hub had internet before the cut and has none after it, because the modem and the gateway restart too. R2 then decides as soon as the hub answers. Home Assistant's clock can be wrong after a power cut (no time sync without internet, no battery clock on some hardware); a clock that is ahead does not matter. How far behind it may be depends on the hub: until its first minute tick after the cut, about an hour; after that tick, in standard time, only about a minute plus the time between the last save and the cut, because the hub then moves its clock forward by the daylight-saving hour (its start-up date is in summer).
- If R2 cannot decide (its reply from the hub is lost, or Home Assistant's clock is too far behind) and the hub's clock was set in the saved session, the held lights wait for the hub's first diagnostics broadcast (R3). That wait lasts up to **30 minutes** instead of 210 seconds, because a hub whose name lookups get no answer sends that broadcast only about 16 minutes after it starts. The lights are then re-asserted, still without being shown off.
- If the hub's clock had never been set in the saved session (for example a second power cut before the internet came back), only its memory counters (R4) can prove a restart, in its first memory broadcast, which a hub without internet usually sends only after the 210 seconds. The verdict is then "unknown": the hub's report wins, a warning is logged, and the saved "on" is not kept. A later proof only adds a warning. The wait is not extended for this case: R4 can never prove that the hub did *not* restart, so every Home Assistant restart while the hub has no time sync would hold the lights for the whole wait.

### Turning a light off during a hold

An "off" for a held zone, for one whose re-assert is still pending, or, after a reconnection, for a zone shown on that has not answered the refresh yet (unless the verdict already says that the hub did not restart), and, after a restart, for a zone shown on that never answered the refresh (until the hub shows that zone again), is sent as **on, then off**: the integration turns the zone on, waits until the hub shows it on (up to 10 seconds), and then sends the off, so that the hub transmits it. If the lamp was really off, it can **blink briefly**. If the connection drops between the "on" and the "off", the off fails with an error ("the hub is not connected") and the lamp is **left on**, even if it was off before. Once the connection is back, the hub reports it on and Home Assistant shows it on: turn it off again. The same happens when the action is cancelled in that gap (a script or automation that is stopped or restarted), or when the integration is unloaded. If the hub also restarted in that gap, see "A restart soon after a reconnection is not always seen" under Limits.

An "on" for such a zone is sent as it is, but it ends only once the hub shows the zone on (normally at once, at most 10 seconds after the hub's reply), and an "off" sent meanwhile waits for the same. Other lights wait behind it: the other lights of the same call, and on Home Assistant 2026.10 any other call to these lights. While the zone's re-assert is in flight, the on ends at its reply, and an off waits for the re-assert's confirmation instead. The hub's radio task reads a zone's target only when it gets to it, so an off that arrives before it has sent the on would cancel the on, and the hub would then drop every later off.

### Limits

- **An off at a wall switch can be reversed.** If someone turns a lamp off at its wall switch while Home Assistant is disconnected, and the hub restarts during that outage (before or after the press), Home Assistant never sees that off: the hub reports the zone off like every other zone after a restart, and the integration turns the lamp back on.
- **A failed re-assert is not retried.** For a light listed in `failed_reasserts`, or named in a "re-assert failed" warning, the hub may still believe the zone off while the lamp is on and Home Assistant shows it on. An off from Home Assistant is then dropped by the hub: the lamp stays on and Home Assistant keeps showing it on. Turn it on and then off from Home Assistant, or use the wall switch, to bring the hub back in step.
- **A plain turn-on during a hold sets a dimmer to 100%.** A turn-on without a brightness, for a dimmer that is held, queued for a re-assert or not yet reported after a reconnection, is sent as "on" alone, as before. If the hub restarted, its level for the zone is the 100% it starts with, so the lamp ramps to 100% and Home Assistant then shows 100%, although it showed the dimmer on at its level. A turn-on with a brightness keeps that brightness.
- **A level set by another app right after a restart is not seen.** If another app sets a dimmer's level, or turns it off with a level, after the hub restarted and before Home Assistant reconnected, the hub only records that level: it believes the lamp off and sends nothing over the radio. Home Assistant then shows the dimmer off while it stays on, and an off from Home Assistant does not reach it. Turn it on and then off, or use the wall switch.
- **Two restarts in quick succession can be reported as one.** If the hub restarts again while the reconnection after a first restart is still being settled, and the connection drops in between, the next connection can find the restart only against the same earlier connection, and takes it for the first one. The zones are re-asserted, but one warning covers both restarts, and **Last restart** and `detected_at` keep the first until a later restart.
- **A restart soon after a reconnection is not always seen.** A reconnection is settled only once its verdict is in, up to 210 seconds later. If the connection drops again before that and the hub restarts meanwhile, the zones that connection had already shown (reported, switched, commanded or re-asserted) are compared with it. If it ended before it could prove anything, for example before the hub's first minute broadcasts, those zones are shown off as the hub reports them after 210 seconds, even if a lamp is still on, and nothing is sent for them. A warning lists them. This also happens after a plain network drop: every zone that answered the reconnection counts as shown.
- **A zone that does not answer after a restart is not re-asserted.** If the hub restarted and never answers the refresh for a zone that Home Assistant shows on, nothing is sent for that zone and it keeps showing on. Until the hub shows the zone again (a wall switch, All On / All Off, an on from Home Assistant, or a report other than the state after a restart), an off from Home Assistant is sent as on, then off, and the lamp can blink. If the hub's report comes later, for example with a diagnostics download, the zone is shown off as reported even if the lamp is still on; an off from Home Assistant still reaches it.
- **An All On / All Off at a connection loss.** If the connection is dying when All On / All Off is sent during a hold, the command can fail with a timeout without reaching the hub. Home Assistant then treats the held lamps as settled: after the next reconnection they are shown as the hub reports them (off) once the 210-second limit passes, even if they are on, and nothing is sent for them. A warning lists them.
- **A command cut off by a drop can leave a lamp shown off.** A command from Home Assistant counts as soon as it is sent, because the hub may have received it. If the connection drops before the hub confirms it, Home Assistant cannot tell whether it arrived, and the next connection compares that zone with the connection that dropped, not with the restart before it. If the hub provably has not restarted since then, its report wins at once, with no warning; if nothing can be proved, its report wins after 210 seconds and a warning lists the zone. Either way a lamp that is still on can be shown off, and nothing is sent for it. Turn it on and then off from Home Assistant, or use the wall switch.
- **The last seconds before a power cut can be lost.** A change is written about 3 seconds after it happens (during a burst of changes, at least every 30 seconds), and a power cut writes nothing more. A change made in the last seconds before the cut is not remembered: the light comes back as it was before that change.
- **After a long outage the lights come back as they were before it.** The saved state has no age limit: lights that were on when the power went come back on when the hub and Home Assistant are back, at whatever hour that is.
- **A command for a light that is not available is lost.** Until the hub answers after Home Assistant starts, its lights do not exist yet: Home Assistant retries the setup every 5 to 80 seconds. While the hub is disconnected they are unavailable. In both cases Home Assistant drops a light command for them with a warning (`Referenced entities light.hall are missing or not currently available`) and the integration never sees it. After a power cut the hub needs 1 to 3 minutes to come back. An automation that turns a light off in that time, for example one that runs 2 minutes after the start, or a timer restored from before the restart that finishes, does nothing. When the hub is back, a light saved on is turned back on. Send the off again once the lights are available.
- **A light switched off at the wall while only Home Assistant was down** reports off, like a light the hub forgot. It is held, shown on, until the verdict, usually within 2 minutes. An off from Home Assistant in that time is sent as on, then off, and the lamp can blink.
- **A cut of only the lights' circuit is not handled.** If the lamps lose power while the hub and Home Assistant stay up, the hub can believe a zone on while the device came back off. The hub then drops a later "on" for it, because it believes the zone is already on. Turn it off and on again from Home Assistant, or use the wall switch.
- **Two power cuts in a row without internet.** If the hub's clock was never set since the first cut, the second one can usually not be proven within 210 seconds: the lights saved on are shown as the hub reports them (off), a warning lists them, and nothing is re-asserted. See "After a Home Assistant restart or a reload".
- **A light whose report never comes is not created.** As before 1.3.0, a light whose zone report from the hub is lost while the integration starts is not created until the next start or reload. A warning names the zones (`no report from the hub for zones [3] within 210.0 s`; a report that comes later still creates the light); what was saved for them is kept, and a light saved on that the hub forgot is re-asserted at the next start (see "After a Home Assistant restart or a reload"). Until then it has no light in Home Assistant: use the wall switch, or reload the integration.
- **Answers to the integration's start that come very late.** If the hub answers none of the light requests of the integration's start for 210 seconds while its connection stays up, and the verdict is already in when the answers come, the lights are created as the hub reports them (off), even those saved on, and nothing is re-asserted for them. Turn them on and off from Home Assistant, or use the wall switch.
- **A light marked as forgotten can be turned back on.** If, while Home Assistant is down, someone switches such a light on and then off again at the wall, the hub reports it as it does after a restart, and the next start turns it back on. The same holds if the verdict at that start is "rebooted" for any light saved on (see "An off at a wall switch can be reversed").
- **What a dropped connection had settled is forgotten at a restart.** While Home Assistant stays up, a light settled in a connection that dropped is compared with that connection (see "What happens to the lights"). After a restart of Home Assistant every light is compared with the saved session.

### Where to see it

The hub device has a diagnostic sensor, **Last restart**: when the hub's current boot started, as estimated from the hub's clock or from its first clock sync after the boot (within about a minute when that sync came from the hub's fallback time source, which has no seconds). It is unknown until the hub has sent one of them; when the hub's clock is synced, that is its first diagnostics broadcast after Home Assistant starts, up to a minute later. After a restart it keeps showing the previous boot until the restart is proven (the verdict: with internet, usually 2 to 3 minutes after the restart), then shows the new boot. After a restart announced before the drop, on a hub whose clock is synced, it is unknown until the new boot's first diagnostics broadcast. Its attributes:

| Attribute | Meaning |
|-----------|---------|
| `verdict` | Last verdict after a reconnection: `rebooted`, `not_rebooted` or `unknown` |
| `tier` | The tier that decided (none for "unknown" at the 210-second limit) |
| `detected_at` | When the verdict was reached |
| `reasserted_zones` | The lights re-asserted after the last detected restart (or, at a start of the integration, the lights the hub had forgotten at an earlier restart) |
| `failed_reasserts` | The lights whose re-assert failed or was not confirmed |
| `from_saved_state` | `true` if the last verdict compared the hub with the state saved before a Home Assistant restart or a reload (and its re-asserts used that state), `false` if with the state kept while Home Assistant stayed up |

The integration's diagnostics download (**⋮** → **Download diagnostics** on the integration) includes the same information, and the saved state under `saved_state`: what was loaded when the integration started (`loaded_at_setup`), what was last written (`last_saved`) and what would be written now (`to_save`). Each has the lights (`zones`, by zone number), the hub's boot identity (`hub`) and the time it was saved (`saved_at`).

The log lines, from the `custom_components.legrand_rflc` loggers (`<host>` is the hub's address):

| Level | Message |
|-------|---------|
| INFO | `<host>: reconnection verdict: rebooted (tier R3)` |
| WARNING | `<host>: the hub restarted (tier R3) and forgot the zone states; re-asserted: light.hall, light.lounge; failed: none` |
| INFO | `<host>: reconnection verdict: rebooted (tier R2) since the state saved before the HA restart or entry reload` |
| WARNING | `<host>: the hub restarted (tier R2) and forgot the zone states; re-asserted from the state saved before the HA restart or entry reload: light.hall, light.lounge; failed: none` |
| INFO | `<host>: no proof within 210.0 s whether the hub restarted since the state saved before the HA restart or entry reload; waiting for its first diagnostics (R3), up to 1800.0 s; held: light.hall` |
| WARNING | `<host>: cannot tell whether the hub restarted since the state saved before the HA restart or entry reload (no proof within 1800.0 s); its report wins, nothing is re-asserted; shown as reported: light.hall` |
| WARNING | `<host>: the hub restarted (tier R3) and forgot the zone states; re-asserted from the state saved before the HA restart or entry reload: light.lounge; failed: none; not created, re-asserted at the next start: light.hall` |
| WARNING | `<host>: re-asserted from the state saved before the HA restart or entry reload, for lights the hub forgot at an earlier restart: light.hall; failed: none` |
| WARNING | `<host>: the hub had restarted since the state saved before the HA restart or entry reload (tier R3, proof after the 1800.0 s limit); nothing was re-asserted. Shown off at the limit and maybe still on: light.hall` |
| WARNING | `<host>: the light states saved before the restart are not usable (zones is not an object); the hub's report is used as it is` |
| WARNING | `<host>: cannot read the light states saved before the restart (<error>); the hub's report is used as it is` |
| WARNING | `<host>: no report from the hub for zones [3] within 210.0 s; their lights are created only if it comes` (after a restart of Home Assistant or a reload, with saved data) |
| WARNING | `<host>: no zone list from the hub within 210.0 s; the lights are created only if it comes` |
| WARNING | `<host>: the hub restarted (tier R2) and forgot the zone states; re-asserted: light.lounge; failed: none; not reported: light.hall` (light.hall never answered the refresh) |
| WARNING | `light.lounge: re-assert failed: no confirmation from the hub within 10.0 s` |
| WARNING | `<host>: cannot tell whether the hub restarted (no proof within 210.0 s); its report wins, nothing is re-asserted; shown as reported: light.hall` |
| WARNING | `<host>: the hub had restarted (tier R3, proof after the 210.0 s limit); nothing was re-asserted. Shown off at the limit and maybe still on: light.hall` |
| WARNING | `<host>: cannot tell whether the hub restarted since the connection that last showed these zones (no proof within 210.0 s); its report wins, nothing is re-asserted; shown as reported: light.porch` |
| WARNING | `light.hall: the hub did not show the light on within 10.0 s; sending the off anyway` |
| WARNING | `<host>: hub watchdog: task 15 (cloud MQTT task) stalled, the hub is restarting` (task 16 is the cloud REST task) |
| WARNING | `<host>: hub system restart: the hub is restarting` |
| WARNING | `<host>: hub firmware install returned code 0, the hub is restarting` |
| WARNING | `<host>: hub restart timer failed, the hub is forcing a restart` |
| WARNING | `no frame from the hub for 20.0 s (read timeout)` |
| WARNING | `<host>: no report from the hub for zones [3] after 20.0 s` |

The hub's other debug messages, such as the watchdog's "All task counters are normal", are logged at DEBUG.

---

## Finding Your Hub's IP Address

The LC7001 connects to your network via Ethernet. Here are some ways to find its IP:

1. **Check your router's admin page** — look for a device called "Legrand LC7001" or similar in the DHCP client list.
2. **Use the Legrand RFLC app** — the app displays the hub's network info.
3. **Try the default hostname** — `LCM1.local` works on some networks, but **not reliably in Docker** (mDNS doesn't work in most container setups). A static IP is strongly recommended.

> **Recommendation:** Assign a **static IP** (or a DHCP reservation) to your LC7001 in your router settings. This prevents the IP from changing and breaking the integration.

---

## Updating the Integration

### With the Marketplace or HACS

The Marketplace (or HACS) will notify you when a new version is available. Click **Update** and restart Home Assistant.

### Manual

Download the new version, replace all files in `custom_components/legrand_rflc/`, and restart Home Assistant.

### Version 1.3.1

Fixes the `via_device` deprecation (renaming a light from the UI no longer leaves it without state; required before HA 2027.8).

With 1.3.0 on Home Assistant 2026.9 or newer, the log warned that the integration "calls `device_registry.async_get_or_create` with a deprecated `via_device` parameter", and a light whose entity ID was changed from the UI had no state until the integration was reloaded. Each light's device is now linked to the hub by the hub's device ID, as Home Assistant 2026.8 and newer expect; on older versions the link is made as before. The update keeps every device and light as they are, with their names, areas and labels: there is nothing to do after it.

---

## Changing Settings After Setup

### Change the Hub IP Address

If your hub's IP address changes:

1. Go to **Settings** → **Devices & Services** → **Legrand RF Lighting Control**.
2. Click **⋮** → **Reconfigure**.
3. Enter the new IP and click **Submit**.

### Change the Password

If you change the password on your LC7001:

- Home Assistant will detect the authentication failure and prompt you to **re-authenticate**.
- Enter the new password when prompted.

---

## Removing the Integration

1. Go to **Settings** → **Devices & Services**.
2. Click **Legrand RF Lighting Control**.
3. Click **⋮** → **Delete**.
4. (Optional) Delete the `custom_components/legrand_rflc/` folder if you installed manually.

---

## Troubleshooting

| Problem | What to Do |
|---------|------------|
| **Integration doesn't appear after install** | Make sure you restarted Home Assistant. Check that the files are in `custom_components/legrand_rflc/` (not a subfolder like `custom_components/legrand_rflc/legrand_rflc/`). |
| **"Invalid host" error** | The hub is unreachable. Check that the IP is correct, the hub is powered on, and both devices are on the same network. |
| **"Invalid authentication" error** | The password is wrong. Make sure it matches the password set on the LC7001. If you haven't set one, leave the password field blank. |
| **`LCM1.local` doesn't work** | mDNS (`.local` names) often fails inside Docker containers. Use the hub's IP address instead. |
| **Lights show as "Unavailable"** | The hub is disconnected or unauthenticated. Check the hub's power and network connection. The integration will reconnect automatically when the hub comes back. |
| **New zones not showing up** | Adding or removing zones on the hub triggers an automatic reload. If they don't appear, go to the integration and click **⋮** → **Reload**. |
| **DHCP auto-discovery not working** | On Linux, the HA process needs `cap_net_raw` capability or must run as root. This doesn't affect manual setup. |

---

## Credits

This integration builds on the work of several contributors:

- **[@rtyle](https://github.com/rtyle)** — Original author of the [Home Assistant component](https://github.com/rtyle/home-assistant.core/tree/legrand_rflc) and the [`lc7001`](https://github.com/rtyle/lc7001) Python library (vendored as `hub.py`, MIT license)
- **[@akhudek](https://github.com/akhudek)** — Original HACS packaging and device registry support
- **[@MichaelB2018](https://github.com/MichaelB2018)** — Platinum quality upgrade, sensor platform, ongoing maintenance

This fork:

- **[@lurisin](https://github.com/lurisin)** — All On / All Off actions, command timeout, standard light icons, reconnection and hub restart handling

## License

[MIT](LICENSE)
