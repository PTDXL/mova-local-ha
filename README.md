<div align="center">

<img src="docs/media/dashboard.gif" alt="A MOVA V50 Ultra dashboard in Home Assistant: the station on the left, the floor plan on the right" width="820">

# MOVA Local for Home Assistant

**Your MOVA robot vacuum in Home Assistant, fully local.**<br>
No MOVA cloud, no internet connection needed, zero vendor servers at runtime. Stock firmware, no root.

[![Add-on version](https://img.shields.io/badge/dynamic/yaml?url=https%3A%2F%2Fraw.githubusercontent.com%2FJustAnotherPU%2Fmova-local-ha%2Fmain%2Faddon%2Fconfig.yaml&query=%24.version&label=add-on&color=41BDF5)](CHANGELOG.md)
[![Home Assistant add-on](https://img.shields.io/badge/Home%20Assistant-add--on-41BDF5?logo=homeassistant&logoColor=white)](#install)
[![Python 3.12, standard library only](https://img.shields.io/badge/python-3.12%2B%20%C2%B7%20stdlib%20only-3776AB?logo=python&logoColor=white)](#development)
[![MIT licence](https://img.shields.io/badge/license-MIT-green)](LICENSE)

[Install](#install) · [How it works](#how-it-works) · [Features](#features) · [FAQ](#faq) · [Docs](#documentation) · [Write-up](https://everythingpatched.com/posts/mova-local/)

</div>

---

MOVA robots need the vendor's cloud for almost everything, and Home Assistant normally reaches them through that same account. This add-on stands in for the cloud on your own network. The robot connects to it as if it were MOVA's server, and Home Assistant gets about 150 entities over MQTT discovery, map image included. You don't install a custom integration.

The robot stays on its stock firmware. To go back to the vendor cloud, you turn the DNS overrides off and power-cycle the robot.

> [!IMPORTANT]
> You need a TLS certificate chain the robot accepts. The robot only trusts chains under the vendor's root, and a certificate authority of your own is refused. This repository does not include one and does not say how to get one.

## Highlights

- **Cleaning:** rooms (also by Home Assistant area with `vacuum.clean_area`, from Home Assistant 2026.5), zones, go to point, spot clean, suction and mop modes, CleanGenius, shortcuts and schedules.
- **Map editing with a safety net:** no-go zones, walls, thresholds, carpets, furniture, room types, merge and split. The add-on backs up the map before every edit, and the restore was proven byte for byte on the robot.
- **Station:** mop washing and drying, auto-empty, dust bag drying, detergent settings.
- **Camera:** real-time video (864x480, 15 fps) through a peer-to-peer client written in plain Python, near-live clips, remote driving, camera patrols.
- **Photos to your own storage:** obstacle and pet photos, plus the robot's own album, saved to Home Assistant media or a NAS share after each clean, with an event entity for automations.
- **Voice:** Home Assistant text-to-speech through the robot's speaker, and the 22 official voice packs served locally.
- **Guard rails:** every command passes one guard that refuses the factory reset, the factory test service and any second upload of the same robot file.

Developed and tested on a MOVA V50 Ultra, firmware 4.3.9. Users run it on other MOVA and Dreame models too: see "Does it work with my MOVA or Dreame model?" in the FAQ below.

## Screenshots

<table>
<tr>
<td width="68%"><img src="docs/media/drive.gif" alt="Driving the robot with a joystick next to its video"></td>
<td><img src="docs/media/phone.gif" alt="The same dashboard on a phone"></td>
</tr>
<tr>
<td>Drive tab: live video and a joystick.</td>
<td>Phone layout.</td>
</tr>
</table>

The clips show my own dashboard card in a browser demo with simulated states and a made-up apartment. The card is not in this repository yet. Everything it does goes through the entities this add-on publishes.

## How it works

```mermaid
flowchart LR
    R["MOVA robot<br>stock firmware"] -- "MQTT over TLS<br>map and photo uploads<br>video" --> A["MOVA Local add-on"]
    A -- "MQTT discovery" --> HA["Home Assistant"]
    HA -- "commands" --> A
    R -. "never contacted" .-> C["MOVA cloud"]
```

1. Local DNS (yours, or the add-on's built-in server) points the robot's cloud hostnames at your Home Assistant host.
2. The robot opens its usual MQTT connection to the add-on, which answers the way the vendor servers would.
3. The add-on publishes the robot to Home Assistant over MQTT discovery and turns entity changes into robot commands.
4. The robot runs with no internet at all. A router rule keeps it that way.

The protocol notes are in [docs/PROTOCOL.md](docs/PROTOCOL.md).

## Features

| Area | What you get | On the robot |
| --- | --- | --- |
| Cleaning | Rooms, zones, go to point, spot clean, skip current area, find pet | Tested (spot clean only started, stopped on the dock) |
| Map | No-go zones, walls (doors move with them), thresholds, ramps, carpets, furniture, room types, floors | Tested, each edit read back and undone |
| Map, destructive | Merge, split, delete, restore, mapping again, behind `map_destructive` | Tested with backups |
| Schedules | Rooms, shortcuts, CleanGenius and camera patrols | Created, read back and deleted |
| Station | Mop wash, drying, auto-empty, dust bag drying, detergents | Tested |
| Consumables | Five resets, wear levels | Tested |
| Video | Real-time video, near-live clips, fill light, remote control | Tested |
| Photos | Obstacle and pet photos to `/media` or a NAS | Tested on 08/12 |
| Album | Camera patrol photos, "Take photo" shots, pet GIFs | Two photos tested; patrols and GIFs not yet |
| Voice | Text-to-speech, voice packs, push-to-talk assistant | Tested; one spoken reply was not heard |
| Setup page | 19 checks: certificate, ports, DNS, MQTT broker, robot, video | All pass on the test install |

The full log of what was tried, how it was read back and what failed is in [docs/TESTED.md](docs/TESTED.md).

## Install

[![Add the repository to your Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FJustAnotherPU%2Fmova-local-ha)

Or by hand:

1. In Home Assistant, open Settings > Add-ons > Add-on store.
2. Open the menu (three dots), choose Repositories, and add `https://github.com/JustAnotherPU/mova-local-ha`.
3. Install MOVA Local. Home Assistant builds it on your machine, which takes a few minutes.
4. Open the add-on's Web UI. The setup page checks each step and says what is missing.

You need:

1. A certificate chain and key the robot accepts (see above).
2. Local DNS overrides for the robot's cloud names, or the add-on's own DNS server (option `dns`).
3. A router rule that keeps the robot off the internet (real-time video needs it). Block its traffic but keep its DNS working: the robot checks it is online by looking up well-known sites ([addon/README.md](addon/README.md#block-the-robots-internet-access)).
4. Home Assistant OS or Supervised, and an MQTT broker. With `mqtt_host` empty the add-on asks the Supervisor for the Mosquitto broker add-on.

No Supervisor (Home Assistant Container or Core)? Run it as a plain Docker container: [docs/DOCKER.md](docs/DOCKER.md).

After the robot first connects, the map camera stays unavailable and room cleaning is refused ("no map yet") until the robot sends its saved map. Some robots send it only when a run ends at the dock: start a short clean and send the robot back once ([#12](https://github.com/JustAnotherPU/mova-local-ha/issues/12)).

Step-by-step setup, DNS names and options: [addon/README.md](addon/README.md).

## Safety

Some robot commands can't be undone, so everything sent to the robot goes through one guard ([`mova_local/guard.py`](mova_local/guard.py), rules in [docs/RULES.md](docs/RULES.md)):

- No factory reset or unbind (`miIO.restore`).
- No writes to the factory and test service (siid 99). One of them once put the robot into factory test mode, and only a power cycle got it out.
- When the robot uploads a file it deletes its own copy, so each robot path is requested once, ever. A ledger on disk records the request before it goes out.
- Map edits that replace a map stay off until you turn on `map_destructive`. Each asks you to type the map or room name and takes a backup first.
- Deleting a shortcut, the multi-floor setting and camera PIN changes answer only through Home Assistant ingress, each with a one-time ticket. A PIN change stops after two failed checks (the robot locks the camera after five). Removing the camera PIN sits behind its own option, `camera_pin_remove`.
- No vendor licence push with missing fields.

The debug endpoint has no password. It answers only through Home Assistant ingress and is not published on the network.

## Known limits

- One firmware tested (V50 Ultra, 4.3.9). Several robots on one add-on: option `extra_robots`.
- No firmware updates while the robot is local.
- No real-time video during Do Not Disturb. After an add-on restart, video takes two to six minutes to come back: the robot reconnects its Wi-Fi when the add-on goes away, and its video service registers again a minute or more later. Now and then a stream opens with no picture.
- Undoing a room type does not last: the robot puts the old type back after the next clean. Restoring a map backup is the real undo.

More in [docs/TESTED.md](docs/TESTED.md#known-limits).

## FAQ

<details>
<summary><b>Where do I get the certificate chain?</b></summary>

This project doesn't provide one or explain how to get one. The setup page tells you whether the chain you have works.
</details>

<details>
<summary><b>Why not Valetudo?</b></summary>

Valetudo supports this model and is a good project. It means opening the robot and flashing it, which can't be undone. MOVA Local keeps the stock firmware, and you can go back to the vendor cloud by turning the DNS overrides off.
</details>

<details>
<summary><b>Does it work with my MOVA or Dreame model?</b></summary>

The project is developed and tested on a MOVA V50 Ultra (`mova.vacuum.r2582a`, firmware 4.3.9_4676). Users report these working on stock firmware. The details, and what doesn't work yet, are in the linked issues:

| Model | Model id | Reported in |
|---|---|---|
| MOVA P10 Pro Ultra V1 | `mova.vacuum.r2491a` | [#3](https://github.com/JustAnotherPU/mova-local-ha/issues/3) |
| MOVA Z60 Ultra Roller Complete | `mova.vacuum.r9540a` | [#12](https://github.com/JustAnotherPU/mova-local-ha/issues/12) |
| MOVA V50 Ultra Complete (two on one add-on) | `mova.vacuum.r2582c` | [#4](https://github.com/JustAnotherPU/mova-local-ha/pull/4) |
| MOVA E40 Ultra | | Reddit (firmware 4.3.9_1801) |
| Dreame X50 Ultra (US) | `dreame.vacuum.r2489k` | [#2](https://github.com/JustAnotherPU/mova-local-ha/issues/2) |
| Dreame X50 Ultra (EU) | `dreame.vacuum.r9538a` | [#2](https://github.com/JustAnotherPU/mova-local-ha/issues/2) |
| Dreame X60 Ultra (EU) | | [#2](https://github.com/JustAnotherPU/mova-local-ha/issues/2) |
| Dreame (L-series Pro Ultra) | `dreame.vacuum.r9419h` | [#2](https://github.com/JustAnotherPU/mova-local-ha/issues/2), [#6](https://github.com/JustAnotherPU/mova-local-ha/pull/6) |
| Dreame | `dreame.vacuum.r2338a` | [#10](https://github.com/JustAnotherPU/mova-local-ha/issues/10) |
| Dreame X40 Ultra | `dreame.vacuum.r2449a` | a user's write-up |

Dreame robots need `vendor: dreame` and `broker_port: 19973` ([docs/DOCKER.md](docs/DOCKER.md#dreame-robots)). Video works differently from model to model: near-live video works on the EU X50, not yet on the US X50 (#2). Real-time video needs the robot to take a new video licence, and the P10 Pro Ultra (#23) and the US X50 keep their old one: the setup page says so after the switch. If you try another model, please open an issue with the result, good or bad.
</details>

<details>
<summary><b>Where is the dashboard card from the screenshots?</b></summary>

It isn't public yet. It still needs a simple way to export your own floor plan. The add-on works with any Home Assistant card in the meantime.
</details>

<details>
<summary><b>Do I need the Tasshack dreame-vacuum integration?</b></summary>

No. The add-on publishes its own entities. Version 0.1 used [Tasshack dreame-vacuum](https://github.com/Tasshack/dreame-vacuum), and that still works: turn on `integration_api` and set `discovery_set` to `extras`. See [docs/HA-INTEGRATION.md](docs/HA-INTEGRATION.md).
</details>

## Documentation

| File | What's in it |
| --- | --- |
| [addon/README.md](addon/README.md) | Install, certificate files, DNS names, options |
| [docs/TESTED.md](docs/TESTED.md) | What was tested on the robot, what wasn't, known limits |
| [docs/PHOTOS.md](docs/PHOTOS.md) | Photo and album export, NAS setup |
| [docs/MULTI-ROBOT.md](docs/MULTI-ROBOT.md) | Several robots on one add-on |
| [docs/VIDEO.md](docs/VIDEO.md) | Clips, real-time video and the hub |
| [docs/ENTITIES.md](docs/ENTITIES.md) | The Home Assistant entities |
| [docs/EXTRAS.md](docs/EXTRAS.md) | Schedules, voice packs, speech and other extras |
| [docs/RULES.md](docs/RULES.md) | Safety rules and config options |
| [docs/PROTOCOL.md](docs/PROTOCOL.md) | What the robot sends and expects |
| [CHANGELOG.md](CHANGELOG.md) | What changed in each version |

## Development

Python 3.12+, standard library only. 3,843 tests.

```
python -m venv .venv
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q
```

Issues and pull requests are welcome, especially results from other robot models.

## Credits

- [dwyschka/Dreame-local](https://github.com/dwyschka/Dreame-local) showed that a Dreame robot on stock firmware can run against a local server. This project's first evening ran on a fork of it; the current code is a rewrite from a written protocol spec.
- [Tasshack/dreame-vacuum](https://github.com/Tasshack/dreame-vacuum) for the property and action tables (MIT, see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)).
- The story behind the project: [My MOVA robot vacuum runs without the MOVA cloud](https://everythingpatched.com/posts/mova-local/).

## Licence

MIT. Not affiliated with MOVA or Dreame. Use it at your own risk.
