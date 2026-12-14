# Changelog

Earlier versions, from 0.1.6 (public on 5 December 2026), are in the git history.

## 0.3.20-lv1 (experimental fork, not released upstream)

Upstream 0.3.20 merged; the LinkVisual start keeps its own token fields ahead of the Tencent `tx` start.

## 0.3.16-lv1 (experimental fork)

New option `camera_linkvisual` (default off): three `ha`-class routes that start, end and read a LinkVisual (Alibaba) monitor for an outside client such as a fork of [dreame-live-camera](https://github.com/felixsteghofer/dreame-live-camera). `POST /api/linkvisual/start` with `{"channelId": "<iotId>"}` verifies the PIN, starts the monitor with `token "alify"`, `area "4"` and that channelId, and keeps it alive; `POST /api/linkvisual/stop` ends it; `GET /api/linkvisual/state` reads 10001.1. The add-on itself sends nothing to any cloud; the client does the Alibaba signaling and receives the video over LAN UDP, and the robot must reach the Alibaba IoT MQTT for it. The guard is unchanged (no 10001/7, no 4/1100). See docs/VIDEO.md §8.

## 0.3.20

After a licence switch or rollback, the setup page now reads back the licence the robot runs and says when the robot kept its old one. Some models accept the switch without an error and stay on `ali`, so their real-time video cannot start: the P10 Pro Ultra ([#23](https://github.com/JustAnotherPU/mova-local-ha/issues/23)) and the US X50 ([#2](https://github.com/JustAnotherPU/mova-local-ha/issues/2)). The page used to show the new licence as active anyway.

## 0.3.19

All viewers of the real-time video now share one connection to the robot. Home Assistant often opens the stream twice, and each request used to start its own. A viewer who arrives late usually gets a picture within a second, and a slow viewer is dropped without holding up the others. On a MOVA V50, 5 of 5 pairs of viewers and a group of three shared one stream. Thanks to @TheEvilCoder42, with the fan-out by @dominikprucha ([PR #27](https://github.com/JustAnotherPU/mova-local-ha/pull/27)).

## 0.3.18

In the first minutes after an add-on restart, live video now says why it does not start: the robot's video service has not registered with the add-on yet. 0.3.17 already named the case where the robot's video service drops while the add-on runs.

`dns_check_resolver` refuses loopback, broadcast, multicast and link-local addresses, which the robot cannot ask.

## 0.3.17

Real-time video now works on Dreame robots that never report a video address, such as the X50 Ultra: the add-on takes the address from the robot's own STUN traffic. Thanks to @AlgMi ([PR #13](https://github.com/JustAnotherPU/mova-local-ha/pull/13)). The setup check uses the same address, so its video step no longer fails on these robots ([#20](https://github.com/JustAnotherPU/mova-local-ha/issues/20)).

Live video starts as soon as the robot answers. The robot never answers a request sent before its video service is up, so about 3 starts in 10 used to show no picture on a MOVA V50. The add-on now asks again until the robot streams, and frees the robot's video connection when the viewer leaves. On the V50, 30 of 30 starts streamed once its video service was up, the first frame after 1.3 to 6.6 s. Thanks to @singed421 ([PR #19](https://github.com/JustAnotherPU/mova-local-ha/pull/19)). Two follow-ups from its review: a robot that answers in time but sends its first frame up to 3 s later is no longer cut off, and a start never runs past Home Assistant's 30 s.

After an add-on restart the robot reconnects its Wi-Fi, and its video service answers nowhere until it reports a new address, a minute or two later. Live video started in that window used to fail as if Do Not Disturb were on. The add-on now says the video service is reconnecting, retries within the start time, and logs when the robot's video service leaves and comes back. VIDEO.md and the README explain the delay.

The hub can run behind a port forward: STUN and the gateway bind `bind_host`, and the new option `hub_gateway_port` sets where the gateway listens. Thanks to @TheEvilCoder42 ([PR #18](https://github.com/JustAnotherPU/mova-local-ha/pull/18)).

Robots without a cleaning route get a Mopping Type select ([PR #25](https://github.com/JustAnotherPU/mova-local-ha/pull/25)), and `vacuum.clean_area` now lists the saved map's rooms ([PR #26](https://github.com/JustAnotherPU/mova-local-ha/pull/26)). Thanks to @michalg- for both.

On the V50 Ultra the Route select offers `intensive` and `deep` as well as `quick` and `standard`, in every cleaning mode, as the vendor app does. Other models keep the two routes until someone confirms the same there ([#29](https://github.com/JustAnotherPU/mova-local-ha/issues/29)).

New option `dns_check_resolver`: the DNS server the setup check asks. Set it when AdGuard Home or Pi-hole runs on another host than the router. Empty keeps the default gateway ([#17](https://github.com/JustAnotherPU/mova-local-ha/issues/17)).

With `hub_gateway: on`, the log now says whether the hub sent the robot its gateway setting and, if not, why. At `log_level: debug` it also lists the topics the robot's video SDK subscribes and publishes to, with the robot's ids masked ([#30](https://github.com/JustAnotherPU/mova-local-ha/issues/30)).

The photo export says which robot value it is waiting for, in `/api/state` (`photo_export.waiting_for`) and once in the log ([#21](https://github.com/JustAnotherPU/mova-local-ha/issues/21)).

## 0.3.16

A camera that was never activated in the vendor app can get a first PIN on the setup page without editing `setup.json`. Reading the PIN state now records that the robot has no PIN when it answers `no_pin` and the add-on has no PIN of its own. As two users found, the robot takes a first PIN only after the button step: switch the button reset on, press Dock 3 times, wait for the voice prompt, then set the PIN. Once the robot takes the PIN, the add-on switches the button reset off again. Reported in [#15](https://github.com/JustAnotherPU/mova-local-ha/issues/15) and [#2](https://github.com/JustAnotherPU/mova-local-ha/issues/2).

When the licence backup refuses the robot's reply, the error now names the check that failed (for example `R4: deviceSecret is not strict base64 of at least 16 bytes`), never a value from the licence. Reported in #15.

## 0.3.15

The near-live playlist no longer serves old clips. When the robot stops recording (for example after a reboot, before its camera is ready again), the add-on used to keep answering the playlist with the last clips it had, so the camera showed an old picture as live. It now drops them, and the camera shows an error until new clips come in. Reported in [#14](https://github.com/JustAnotherPU/mova-local-ha/issues/14).

## 0.3.14

New option `hub_gateway`: the hub answers the robot's Tencent gateway calls itself, so a robot that won't start video without `ap-singapore.gateway.iotvideo.tencentcs.com` (the Dreame X50 Ultra EU, [PR #13](https://github.com/JustAnotherPU/mova-local-ha/pull/13)) no longer needs internet access for it. The hub switches the robot's video SDK to its plain-HTTP gateway mode over MQTT and answers on port 80. `reset` switches it back before you return the robot to the vendor cloud. Off by default; the V50 doesn't need it. The robot saves the setting, so set `reset` (or `off`) and let it connect once before you uninstall, change the hub's IP or go back to the cloud. Run on a MOVA V50: with `on` the robot took the setting and real-time video played, and `off` then put it back on the Tencent gateway. Also run against the V50's video SDK in an emulator. Not yet run on an X50 ([docs/VIDEO.md §5.8](docs/VIDEO.md)).

## 0.3.13

Plain Docker without the Supervisor ([docs/DOCKER.md](docs/DOCKER.md)): a `Dockerfile` at the repository root, `docker/compose.yaml` and example options for MOVA and Dreame. Without the Supervisor's token, the page no longer trusts `172.30.32.x`: on a plain Docker host those addresses can belong to any container. The Docker image sets `MOVA_LOCAL_STANDALONE=1`, which opens the setup page to loopback, and then only for requests that name a loopback host and come from the page itself (no DNS rebinding, no cross-site requests). A missing token alone never opens it. New option `entity_id_check` (default on) to publish entities where Home Assistant can't be asked first. When a Dreame robot does not connect, the robot check now names port 19973 if `broker_port` is set to something else. Thanks to the users who ran Dreame robots on mova-local and wrote down what they needed.

Without the Supervisor, two new options give the add-on Home Assistant's API: `ha_url` (a loopback address such as `http://127.0.0.1:8123`) and `ha_token` (a long-lived access token). With them the entity id check, the time zone sync, say and the assistant work in plain Docker too ([#11](https://github.com/JustAnotherPU/mova-local-ha/issues/11)). The add-on ignores both under the Supervisor.

Robots with more maintenance counters get their own percent and hours sensors for them: the fluffing roller, the roller mop filter, the onboard dirty water tank, track cleaning and the other parts the station table knows. Each appears once the robot has counted it above zero, so a counter the model doesn't keep stays hidden ([#12](https://github.com/JustAnotherPU/mova-local-ha/issues/12)).

Each entity's attributes now go out before its state. A state trigger in Home Assistant used to see the previous attributes, for example `current_room` changing to Kitchen while `room_name` still said Corridor ([#12](https://github.com/JustAnotherPU/mova-local-ha/issues/12)).

The add-on now logs the key names (never the values) of each new kind of live map frame, to find out why `completed_segments` stays empty on some robots ([#12](https://github.com/JustAnotherPU/mova-local-ha/issues/12)).

With several saved maps, the map camera, the room list and the current room now follow the map the robot is on (`curr_id`), not the first map in its upload. A robot whose first saved map was another floor showed that floor and its rooms during every clean ([#10](https://github.com/JustAnotherPU/mova-local-ha/issues/10), found and traced by PTDXL). Live frames passed to the Tasshack integration now carry the current map's id too.

Mop Temperature is now unavailable on robots that never send its value, instead of showing unknown ([#3](https://github.com/JustAnotherPU/mova-local-ha/issues/3)).

Several robots on one add-on: option `extra_robots` ([#4](https://github.com/JustAnotherPU/mova-local-ha/pull/4), [docs/MULTI-ROBOT.md](docs/MULTI-ROBOT.md)). Every robot of a region dials the same cloud name and port, so a second add-on or a second DNS answer can't serve a second robot; the add-on now keeps one robot per DID behind its one MQTT and upload port. Each extra robot gets its own entities (from its `device_name`), its own data folder (`/data/robots/<name>/`) and its own photo folder. The hub, the album export, speech and the add-on's pages stay with the first robot. With `extra_robots` empty nothing changes.

Run on two V50 Ultra Complete robots (`mova.vacuum.r2582c`, firmware 4.3.9) on one add-on: both connected, each robot's entities, map and commands stayed its own, and the first robot behaved as on 0.3.12.

With `extra_robots` set, the first robot needs `device_ip` too, and two robots on one address in different notations (`::ffff:192.168.1.5`, `192.168.1.5`) are refused. Extra robots' uploads are routed to them from the moment the upload port opens.

Two options for setups where the robot reaches the add-on through a port forward ([#5](https://github.com/JustAnotherPU/mova-local-ha/pull/5)): `bind_host` (the address the uploads, API and DNS listeners bind, usually `0.0.0.0`) and `integration_host` (the broker host Home Assistant gets, also the built-in DNS answer for the API name). Both are empty by default.

## 0.3.12

The Maintenance sensor no longer reports a part that the robot shows as 0 % and 0 h but never counts. A MOVA P10 Pro Ultra does this for the wheel ([#3](https://github.com/JustAnotherPU/mova-local-ha/issues/3)). The add-on now remembers, across restarts, which parts it has seen above 0, and leaves the others out of the alert. The part's own sensors still show what the robot sends. A part that already read 0 % and 0 h before the add-on first saw it, also when upgrading from an earlier version, stays out of the alert until it is reset.

Talk and listen in live video (0.3.10, 0.3.11) were run on the robot. Recordings from Chrome and from Safari on an iPhone played on its speaker while the video kept playing. A talk recording is now refused when its converted sound is bigger than 15 s of speech, even if its timestamps claim it is shorter ([docs/TESTED.md](docs/TESTED.md)).

## 0.3.11

Talk during live video now goes over the video's own connection to the robot. On the robot, 0.3.10's talk was not played while the video ran: the hub opened a second connection for it, and the robot seems to answer only one at a time. The hub's video client now carries the talk as well (`python -m mova_local.hub.xnet live`), as the vendor's client does. Say and the assistant are unchanged. Not run on a robot yet.

## 0.3.10

Talk and listen while live video is open ([docs/EXTRAS.md §6.8](docs/EXTRAS.md)): `POST /api/listen` sends the robot's microphone into the live stream, and `POST /api/talk` plays one browser recording (15 s at most) on the robot's speaker. Both work only inside the session the open video already holds, and never start the camera. A Home Assistant package with the two `rest_command`s is in [docs/ha/mova_drive_audio.yaml](docs/ha/mova_drive_audio.yaml). Not run on a robot yet.

## 0.3.9

Robots whose DID is negative can connect. They log in as `device_-<digits>`, and the add-on refused them with "CONNECT refused (device client id does not match the DID)" ([#1](https://github.com/JustAnotherPU/mova-local-ha/issues/1)). The `device_id` option accepts a negative DID too.

## 0.3.8

Album export ([docs/PHOTOS.md](docs/PHOTOS.md#album-export-option-album_export)): the robot's own album (cruise photos, "Take photo" shots, pet GIFs) copied to the same folder, and a "Take photo" button.

The device album (photos the robot takes on cruises and with "take photo", and pet GIFs) can be exported: option `album_export`, see [docs/PHOTOS.md](docs/PHOTOS.md). It was run on the test robot on 08/12: two "Take photo" shots were fetched, decrypted and saved as JPEGs. The vendor app's own album route can't work locally on stock firmware (the robot sends the list and each file by HTTPS to a vendor hostname and checks that server's certificate against the public certificate authorities), so the add-on uses the local photo upload instead. The automation page is not built either: the vendor app opens it only from a debug page, or for accounts on a vendor list, so it is not a feature of this robot. The vendor app's pet monitoring cruise is the cruise schedule feature above; the robot has no separate setting for it.

## 0.3.7

Photo export ([docs/PHOTOS.md](docs/PHOTOS.md)). New obstacle and pet photos from each clean are saved to a folder under `/media`, with a "Last photo" image entity and a "Photo" event entity.

## 0.3.6

The assistant asks the speech engine for a language only when the request names one, and two read-only album calls on the debug route (the storage figure and the list request).

## 0.3.5

Mop again falls back to the map the robot sent last.

## 0.3.4

A control on the map page to select one of the saved maps. A map can only be edited or deleted while it is the selected one.

## 0.3.3

The wall editor's reset (every moved wall back where the robot drew it), and carpet settings now work while the robot is docked.

## 0.3.2

Moving walls on the map page, as the vendor app's wall editor does (the app has no separate door edit: a door moves with its wall), and camera PIN removal with a first PIN set on the setup page, behind `camera_pin_remove`.

## 0.3.0

Map page: no-go zones, no-mop zones and virtual walls, thresholds and ramps, curtains, low-lying areas, carpets, furniture, room type and floor material, per-room settings and cleaning order, merge of up to 20 rooms, and the multi-floor setting (6.7). Remapping needs multi-floor on while a saved map exists, so a new map cannot replace the saved one.

Cleaning: shortcuts (create, edit, rename, pin, run, delete; delete answers only through Home Assistant ingress, asks for the shortcut's name and saves its tasks first), schedules that run a shortcut or a CleanGenius clean, and cruise schedules (timed camera patrols through up to 20 points).

Settings and camera: extra Do Not Disturb periods, high-frequency auto-empty with its area, detergent settings, obstacle crossing mode, video prompt level, voice language from the robot's list, the robot's time zone set to Home Assistant's, video fill light (only while a viewer is open), five sounds to tease a pet, and the camera PIN change on the setup page behind the `camera_pin_change` option (off by default).
