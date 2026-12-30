<img src="custom_components/airport_express/brand/icon@2x.png" alt="" width="96" align="right">

# AirPort Express AirPlay activity for Home Assistant

[![CI](https://github.com/andrewgould/hass-airport-express/actions/workflows/ci.yml/badge.svg)](https://github.com/andrewgould/hass-airport-express/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/andrewgould/hass-airport-express)](https://github.com/andrewgould/hass-airport-express/releases)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz)

> Home Assistant custom integration: **is something AirPlaying to this AirPort Express right now?**

Adds one `binary_sensor` per AirPort Express (gen 2) that turns **on** within a second of an AirPlay
stream starting and **off** when it stops. No cloud, no polling of anything but the device itself,
and nothing to run alongside Home Assistant.

## Why this exists

An AirPort Express (gen 2) is a plain AirPlay/RAOP receiver. It does **not** speak Apple's MRP
(Media Remote Protocol) — the protocol Apple TVs and HomePods use to report play state. Home
Assistant's Apple TV integration (built on [`pyatv`](https://github.com/postlund/pyatv)) will happily
add the Express as a `media_player`, but per pyatv's own docs **play state simply isn't obtainable
from a plain AirPlay receiver**. In practice that entity sits at `idle` forever, whatever is playing.

What the hardware *does* expose is a coarser "a stream is currently open" signal, in the status-flags
field of its mDNS TXT records and its `/info` endpoint. This integration watches those and publishes
the one boolean that automations actually need.

## What you get

- **`binary_sensor.<name>_airplay_active`** (`device_class: sound`) — on while a stream is open
- Raw per-source flag values as attributes (`airplay_flags`, `raop_flags`, `info_flags`), because
  when the sources disagree you want to see which said what
- Zeroconf discovery: an Express on the network is offered to you, no YAML
- **`airport_express.join` / `airport_express.unjoin`** actions that add the Express (or, since
  1.2.0, another HomePod) to a HomePod's (or Apple TV's) playback and take it out again — see
  [Grouping](#grouping-with-a-homepod). Since 1.3.0 `join` can also set the speaker's starting
  volume in the group

**Non-goals**, all of them hardware limits rather than missing features:

- Play/pause distinction *within* a session — the flag is identical either way
- Track metadata, artwork, or position
- Playback control of the Express itself (grouping works by asking the *HomePod*, below)

## How it works

```
 AirPort Express ──mDNS TXT (_airplay flags= / _raop sf=)──┐
       │                                                    ├──► decision fn ──► debounce ──► binary_sensor
       └──HTTP /info (statusFlags, polled as a cross-check)──┘
```

- **Event-driven**: shares Home Assistant's own Zeroconf instance and reacts to TXT updates as
  they're announced — sub-second in practice.
- **`/info` cross-check** every 45s heals a missed multicast packet, through the *same* decision
  function as the mDNS path.
- **Debounce**: a short off-delay so handshake blips don't flap the sensor. Keep it short — see
  [Timing](#timing).

## Confirmed against real hardware

Phase 0 established the encoding; a second capture on 2026-08-19 confirmed it end to end with a real
Apple sender:

```
t+107.5s  _airplay  flags=0x804   streaming        ← stream starts
t+107.6s  _raop     sf=0x804                       (+100ms)
t+108.5s  /info     statusFlags=0x804              (+1s, poll interval)
t+184.2s  _airplay  flags=0x4     idle             ← stream stops
```

Idle is `0x4`; streaming sets `0x800` on top of it, identically across all three sources.
`_airplay` leads `_raop` by ~100ms consistently. Detection and clearing are both sub-second, so all
of the "has it really stopped" delay is yours to choose.

> [!IMPORTANT]
> **The sender matters.** Streams originated by pyatv (including Home Assistant's own
> `tts.speak` and `media_player.play_media` to the device) do **not** set the bit — three separate
> attempts left `statusFlags` at `0x4` throughout. Apple senders do. This is fine for the use case
> (you're streaming from Apple devices) but it means you cannot self-test from Home Assistant: a
> real iPhone/Mac has to do the streaming.

## Timing

Two delays, deliberately in different places:

| Delay | Where | Default | What it's for |
| --- | --- | --- | --- |
| Off delay | This integration's options | 10s | Riding out AirPlay handshake blips so the sensor doesn't flap |
| "Has the music really stopped" | **Your automation's `for:`** | yours | The wait before you act — turning an amplifier off, say |

Keeping the second one in the automation means the sensor stays an honest report of the hardware,
and the delay you actually care about is visible where you use it rather than buried in a config
entry. For example:

```yaml
triggers:
  - trigger: state
    entity_id: binary_sensor.court_yard_airplay_active
    to: "off"
    for: "00:00:30"
```

## Grouping with a HomePod

An Express only plays what it's sent, so "share the kitchen music with the courtyard" is a request
to the **HomePod**: add this speaker to your outputs, exactly as ticking a second speaker in Control
Center does. HomePods accept that over their Media Remote Protocol with no pairing, and
[`pyatv`](https://pyatv.dev) exposes it as `add_output_devices` / `remove_output_devices`. Home
Assistant's Apple TV integration doesn't offer `media_player.join` for HomePods, so this integration
does it: the leader's address (and any credentials) come from its Apple TV config entry, and each
call opens a short connection of its own.

```yaml
actions:
  - action: airport_express.join        # or airport_express.unjoin
    target:
      entity_id: binary_sensor.court_yard_airplay_active
    data:
      leader: media_player.kitchen_homepod
```

### Grouping two HomePods

Since 1.2.0 the target can also be a HomePod (or Apple TV) media player from the Apple TV
integration, so the same actions put the bedroom into the kitchen's music:

```yaml
actions:
  - action: airport_express.join
    target:
      entity_id: media_player.bedroom_homepod
    data:
      leader: media_player.kitchen_homepod
```

A leader lists a HomePod among its outputs by the `psi` in that HomePod's AirPlay TXT record (a
UUID beginning with roughly its MAC), not by its AirPlay device id, so that's what is sent. The
leader can't be its own target. Measured 2026-11-08 with the Kitchen HomePod playing Apple Music:
the Bedroom HomePod mini was listed 2.2s after the request and gone 2.5s after removal, with the
kitchen playing throughout.

### Starting volume

A speaker joins a group at whatever level it had the last time it was in one, which is often 100%.
Give `join` a `volume` (0–100, the same scale as the speaker's own slider under a group in Control
Center) and the speaker is set to that level as it joins:

```yaml
actions:
  - action: airport_express.join
    target:
      entity_id: binary_sensor.court_yard_airplay_active
    data:
      leader: media_player.kitchen_homepod
      volume: 60
```

It's a starting point, not a lock: change it from Control Center afterwards as usual. A speaker that
was already in the group keeps its level. Only that one speaker changes; the leader and anything else
in the group stay where they are.

A moment after a speaker joins, the leader reports the level the speaker had last time, and a level
sent before that report gets overwritten by it. So `join` waits up to 5 seconds for the report, sets
the level, and waits for the leader to confirm it, trying twice. If it still doesn't take, that's
logged as a warning and the action still succeeds, because the speaker is in the group and playing.

### Behaviour

Both are idempotent, check the HomePod's output list afterwards, and raise if the HomePod accepted
the request but didn't act on it. With `response_variable` they return
`{"changed": {"<entity_id>": true|false}}` — `false` meaning it was already in (or out of) the group.

Worth knowing:

- **Take it out when you're done.** The HomePod remembers the group, so an Express left in it will
  play the next thing the HomePod plays, hours later.
- A HomePod counts as an Apple sender: once grouped, the Express's streaming bit goes on
  (`0x804`) and `binary_sensor.<name>_airplay_active` turns on, so an amplifier automation on it
  follows. Verified 2026-09-30 with the Kitchen HomePod playing Apple Music.
- While the leader is playing it takes about **5 seconds** to list the new speaker, because it
  opens a stream to it first. The actions wait up to 20s for the list to agree.

## Install

Through [HACS](https://hacs.xyz), as a custom repository:

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=andrewgould&repository=hass-airport-express&category=integration)

Or in HACS, **⋮ → Custom repositories**, add
`https://github.com/andrewgould/hass-airport-express` as an **Integration**, then download
**AirPort Express AirPlay activity** and restart Home Assistant.

Without HACS, unzip `airport_express.zip` from the
[latest release](https://github.com/andrewgould/hass-airport-express/releases/latest) into
`custom_components/airport_express` and restart.

Needs Home Assistant 2025.2 or later. The icon shows from 2026.3, which reads it from the
integration's own `brand/` folder.

## Setup

Your Express should appear under **Settings → Devices & services** as a discovered device. If it
doesn't, choose **Add integration → AirPort Express AirPlay activity** and enter its IP address.

Give the Express a DHCP reservation, because the `/info` cross-check is addressed by IP.

The options (**Configure** on the integration) set the off delay, how many matching readings
confirm a change, and how often `/info` is polled. The defaults suit a gen-2 Express.

To group the Express (or a HomePod) with a HomePod, the HomePod must already be set up in Home
Assistant's **Apple TV** integration. No extra pairing is needed.

## Development

Ideas, bug reports and pull requests are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements_test.txt ruff
pytest -q
ruff check .
```

`state.py` and `monitor.py` are deliberately free of Home Assistant imports, so the decision function
and the debouncer are testable as plain Python with no `hass` fixture. `__init__.py`,
`config_flow.py` and `binary_sensor.py` are the Home Assistant glue.

## Releasing

Bump `version` in `manifest.json`, add a matching `## X.Y.Z` section to `CHANGELOG.md` saying what
changed and why it matters, then tag and push:

```
git tag vX.Y.Z && git push origin vX.Y.Z
```

The Release workflow checks the tag against the manifest, runs the tests, builds
`airport_express.zip` and publishes the release with that changelog section as its notes. It
refuses to publish a version with no changelog section. HACS installs from the zip.

The icon is drawn by `assets/make_icons.py`, which writes the PNGs into the integration's `brand/`
folder.

## History: this used to be an MQTT sidecar

Until 2026-08-19 this shipped as a standalone Docker service that published to MQTT and let Home
Assistant discover the sensor from there. That design assumed a broker worth reusing; when the time
came to deploy, the house's broker turned out not to be running, and the design was carrying a
container, a broker and Docker-multicast problems to deliver one boolean. Rebuilding it as an
integration deleted all three. The detection logic — the part the reverse-engineering went into —
came across unchanged.

## Prior art

- [`hass-shairport-sync`](https://github.com/parautenbach/hass-shairport-sync) and
  [`johnneerdael/Airplay-2-for-Home-Assistant`](https://github.com/johnneerdael/Airplay-2-for-Home-Assistant)
  both target **software** AirPlay receivers (Shairport Sync), not physical AirPort Express hardware.

## License

[MIT](LICENSE) © 2026 Andrew Gould
