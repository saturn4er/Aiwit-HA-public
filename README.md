# Aiwit / EKEN Doorbell — Home Assistant integration

<p align="center"><img src="https://raw.githubusercontent.com/steph30j/Aiwit-HA/main/custom_components/aiwit/brand/icon.png" width="128" alt="Aiwit / EKEN Doorbell"></p>

**Current version: 0.7.14**

Unofficial integration for **Aiwit / EKEN** video doorbells (API `api.v2.gdxp.com`).

Inspired by [cloudedge-ha](https://github.com/fradaloisio/cloudedge-ha).

**Recommended setup: [full-local, without an Aiwit account](#full-local-mode-live-view).** The
camera talks to Home Assistant only, and you get a live view.

> **Personal use only** with your own account and device. Protocol is not publicly documented by the vendor.

## Features

| Entity | Type | Description |
|--------|------|-------------|
| Ring | `binary_sensor` | Doorbell button (`wakeup_type=RING`) |
| Motion | `binary_sensor` | PIR motion (`wakeup_type=PIR`) |
| Charging | `binary_sensor` | Battery charging (USB plugged in) |
| Battery | `sensor` | Battery % (+ charging attribute, redundant with above) |
| Wi‑Fi signal | `sensor` | RSSI (dBm) |
| Connection | `sensor` | online / offline |
| SSID | `sensor` | Current Wi‑Fi network name |
| PIR level | `sensor` | Raw PIR property (diagnostic, read-only, calibrated: 10=Low/5=Standard/1=High) |
| Humanoid detection level | `sensor` | Raw nn_sens property (diagnostic, read-only) |
| Ring volume | `sensor` | Device ring volume % |
| Ring volume | `number` | Slider 0-100 %, see [Ring volume](#ring-volume) |
| Firmware | `sensor` | Firmware version (+ MCU / MAC attrs) |
| Refresh | `button` | Wake device + pull status (like CloudEdge) |
| Test image fetch | `button` | Manually trigger a thumbnail fetch (diagnostic, no delay) |
| Last event image | `image` | Real thumbnail after a ring/PIR event (~10s delay), signed OSS fetch |
| PIR sensitivity | `select` | Write confirmed via REST `app_update_property` (or socket `save-property`), **disabled by default** — see below |
| Humanoid detection | `select` | `nn_sens` property, 4 options incl. Off, **unconfirmed mapping**, **disabled by default** — see below |
| Motion detection | `switch` | `motion_enable` property, same master-account caveat, **disabled by default** |
| Human detection | `switch` | `nn_label` property (on/off). Writes need a master account |
| Live view | `camera` | Live video, through the [vendor cloud](#live-view-through-the-cloud) or in [full-local mode](#full-local-mode-live-view) |

Events come from the **realtime TCP socket**, or from the camera itself in full-local mode. Ring stays `on` ~5s, Motion ~30s, then auto-resets.

### Detection types

The cloud only reports `wakeup_type` = `RING` | `PIR` | `WIFI`.  
There is **no separate "person detected" event** on the socket we reversed.  
Person AI, if any, stays in the paid cloud path of the official app.

### PIR sensitivity

- **Read**: works via `device-properties.PIR` (always-on diagnostic sensor).
- **Calibrated (2026-09-16)**: `10` = Low, `5` = Standard, `1` = High
  (empirically confirmed — inverted from what you'd intuitively expect).
- **Write**: two paths confirmed by decompilation — a REST endpoint
  `app_update_property` (`session_id` + `device_sn` + property fields,
  preferred, used by `set_pir_level`) and a socket cmd `save-property`
  (`{"cmd":"save-property","peer":<device_udid>,"properties":{...}}`,
  kept in `client.py` as a fallback, not currently used). Both still
  require a **master/admin account** on the device — with the recommended
  secondary account, the cloud silently ignores the write, which is why
  the `select` control is **disabled by default**.
- Even with a master account, changes made from elsewhere (the official
  app) aren't pushed to us proactively — the value only refreshes the next
  time the device wakes up (e.g. via the Refresh button).

### Motion detection on/off

`switch.*_motion_detection` maps to the `motion_enable` property (key name
confirmed by decompilation). Same master-account limitation as PIR
sensitivity — **disabled by default**.

### Humanoid detection (switch + select, 3 levels)

Confirmed by disassembling the app (2.6.2): the *Human Detection* screen writes
`nn_label` (0/1 switch) and `nn_sens` (slider **15..50**, app default 25) in one
`app_update_property` call. The app shows three zones:

| `nn_sens` | Select option | App text |
|-----------|---------------|----------|
| < 27 | Faible (writes 20) | Low accuracy: more clips, shortest battery life |
| 27 - 38 | Standard (writes 33) | Standard accuracy |
| >= 39 | Haut (writes 45) | High accuracy: fewer clips, longest battery life |

`switch.*_human_detection` = `nn_label`. Releases <= 0.7.6 wrote 0/1/5/10 which is outside
the slider range: if the select shows *unknown*, pick a level once to restore a valid value.

### Not yet mapped: motion/ring alert toggles

The official app also exposes "Motion Alert" and "Ring Alert" toggles
(distinct from motion/humanoid detection itself). We could **not** find
matching property keys for these in the decompiled code — they may be
per-account notification preferences rather than device properties at all.

If you want to help nail these down: unlike the video P2P channel, this
looks like a plain REST call (`app_update_property` over HTTPS) — so a
simple **mitmproxy** capture while toggling these settings in the official
app (no Wireshark/UDP capture needed) would very likely reveal the missing
property names directly in the request body — this is exactly how PIR and
`nn_sens` were confirmed.

### Device brand icon

Ships its own icon under `custom_components/aiwit/brand/` (HA 2026.3+
local brand images feature — no external submission needed). Sourced from
the official app's own `icon.png` inside the APK/XAPK package.

### Last event image

After a ring/PIR event, we wait ~10s (time for the cloud to finish
uploading the clip) then fetch its thumbnail from Aliyun OSS with a proper
signed request:
1. `oss_get_files_v8` (date format `yyyyMMdd`, confirmed by mitmproxy
   capture) → latest clip's `fileName`/`bucket`/`endpoint`
2. `sts/token/{session_id}/{endpoint}/9` → temporary `AccessKeyId` /
   `AccessKeySecret` / `SecurityToken`
3. `GET https://{bucket}.{endpoint}/{clip}.jpg` signed with the classic
   Aliyun OSS v1 HMAC-SHA1 scheme (`Authorization: OSS {key}:{sig}` +
   `x-oss-security-token` + `Date` headers) — algorithm confirmed byte-for-
   byte against a real request captured from the official app.

Requires clips to actually exist server-side for that day (cloud storage
subscription and/or a trial must be active on the account — an empty
`items`/`item_count: 0` response means nothing to fetch, not a bug).

**Not yet available:** full cloud clip playback.

## Ring volume

The *Ring volume* slider shows the value that the camera reported last, and changes only once
the camera has confirmed the new one. If it does not, Home Assistant shows an error. While you
drag the slider only the last value counts.

- **Cloud:** the cloud wakes a sleeping camera for about 2 seconds to apply the change.
- **Full-local:** a sleeping camera is not woken. The new value waits in the `pending_volume`
  attribute and is sent when the camera wakes up the next time, for example for a ring or
  motion. A notification tells you if it fails. A restart of Home Assistant discards a waiting
  value.

## Live view through the cloud

An entry with an Aiwit account has a `camera` entity that shows the live video the way the
phone app does: the camera sends it to the vendor's relay, and Home Assistant fetches it from
there. It needs no change on the router and no open port. Sound and talk-back are not
supported.

- Opening the view wakes the camera; the picture appears after about 3 to 5 seconds. Still
  images never wake it.
- The camera is sent back to sleep 30 seconds after the last viewer has left, and after a
  watch limit of 10 minutes even if a view is still open. The notes in
  [Live view and battery](#live-view-and-battery) apply here too.
- The stream is only reachable from Home Assistant itself.
- Video that the vendor's relay loses on the way shows as a short freeze until the next key
  frame.
- The battery level arrives only from an awake camera: after a start of Home Assistant, after
  *Refresh*, and during a live view.

If a repair message says that the account does not have the camera, share the camera with that
account in the Aiwit app and reload the integration. Shared cameras work like your own.

## Full-local mode (live view)

The first setup step offers two ways:

- **Full-local, no account** (recommended): Home Assistant replaces the vendor cloud for the
  camera. The camera sends its video straight to Home Assistant, which exposes it as a
  `camera` entity. Ring, motion, battery, Wi-Fi signal and connection come directly from the
  camera. The integration never contacts the vendor cloud.
- **Aiwit account (cloud)**: events, thumbnails and clips come from the vendor cloud. Such an
  entry can also run in full-local mode: *Configure* → *Mode*.

> **Status: experimental.** On a real camera, one DNS record is enough to bring it to Home
> Assistant, and events, battery and remote wake work. With the `device_check` answer of this
> version the camera **restarts a few seconds after the video starts**. A changed answer gave
> more than a minute of clean video in a first test; it is not part of this version yet.
> Live view through the vendor cloud does not have this problem.

### Read this before enabling it

- The camera shows as **offline in the phone app**.
- **Cloud recording stops**: no clips and no thumbnails for new events. The
  `aiwit_thumbnail_ready` event is not fired and `aiwit.archive_event_clip` only finds
  clips recorded earlier.
- Your router must send the camera to Home Assistant (step 3 below).

### Setup

1. Give Home Assistant a fixed IP address.
2. *Settings → Devices & services → Add integration → Aiwit / EKEN Doorbell*, choose
   **Full-local, no account**, read the warning, check the settings and confirm:

   | Setting | Default | Description |
   |---------|---------|-------------|
   | IP address of Home Assistant | detected | Address the camera can reach |
   | Run the DNS server | on | Turn it off with a static DNS record on the router (step 3, first option) |
   | Upstream DNS server | `1.1.1.1` | Only for the DNS server: receives every other DNS query. Neither Home Assistant itself nor a router that forwards its queries to Home Assistant |
   | Control host of the camera | `api.gdxp.com` | The only name answered locally |
   | Media key (`pk`) | | 16 characters, see [below](#media-key) |
   | RTSP port | `8654` | Port of the local video stream |
   | Expose the RTSP stream on the local network | off | Needed only to watch from another device; the stream has **no password** |
   | Watch limit | `10` | Minutes of continuous viewing after which the camera goes back to sleep, `0` = unlimited |

3. Send the camera to Home Assistant, in one of two ways:

   - **One static DNS record on the router** (recommended): `api.gdxp.com` → IP address of
     Home Assistant. Nothing else in your network depends on Home Assistant, and port 53 is
     not needed: turn *Run the DNS server* off.
   - **The built-in DNS server**, if your router has no static DNS records: in its DHCP
     settings, set the DNS server to the IP address of Home Assistant, as the only one: with
     a second one the camera may bypass Home Assistant. If possible, set it for the camera
     only: **when Home Assistant is down, DNS is down too** for every client that uses it.

4. If you redirected the camera with NAT rules on the router for earlier tests, remove them:
   they conflict with the DNS setting.
5. **Restart the camera** (not a factory reset). It keeps using the server addresses it has
   stored, for minutes even if they do not answer, and a button press does not make it ask
   for new ones.
6. The first camera that registers is **paired**: a notification shows its UID, and every
   other camera is refused. To replace it: *Configure* → *Full-local settings* → *Forget the
   paired camera*. An entry with an Aiwit account that has exactly one camera expects that
   camera from the start; the same option lets it pair another one.

#### Media key

The video is encrypted with the media key (`pk`) of your account. It comes with every cloud
clip, so you need the account once to read it:

1. Add the integration with your Aiwit account and wait until the camera appears.
2. *Configure*, select the full-local mode and leave the media key empty: it is read from the
   newest cloud clip of the last 7 days.
3. Either keep this entry, or copy the value of `pk` from
   `<config>/.storage/core.config_entries`, delete the entry and add the integration again
   without an account.

Treat the key like a password.

The phone app uses another host name (`api.v2.gdxp.com`), which is forwarded as usual.

### Live view and battery

The doorbell runs on battery and sleeps between events.

- **Opening the live view wakes the camera.** From sleep, the picture can take up to about
  20 seconds. After a ring or motion the camera is already awake and the picture comes
  faster.
- The view waits while the camera wakes up. If it shows an error, open it again once the
  camera is awake.
- **Watching drains the battery**: the camera stays awake as long as someone watches. It is
  sent back to sleep after 30 seconds without a viewer (Home Assistant itself keeps a closed
  view open for about 30 seconds more), and after the *watch limit*
  (10 minutes by default) even if the view is still open. To watch longer, close every view
  for at least two minutes and open it again. A ring or motion is always shown.
- Still images, such as dashboard thumbnails, never wake the camera: they show the last
  image received.
- **A dashboard left open on the live view keeps the camera awake** until the watch limit is
  reached. Every later ring or motion starts the limit again. With the limit set to `0` the
  camera stays awake, and is woken again if the stream drops, until the dashboard is closed.
- Anything that keeps the stream open keeps the camera awake. Do not enable *Preload camera
  stream* for this camera, and do not connect a permanent recorder (NVR) to the RTSP port.

### Ports

Home Assistant must be able to listen on these ports (in Docker: `network_mode: host`)
and the camera must be able to reach them:

| Port | Use |
|------|-----|
| 53 | DNS, only with the built-in DNS server |
| 8100/tcp, 8888/tcp | Camera registration and commands |
| 25050/udp, 17051/udp, 37051/udp | Camera keepalive and session |
| 34038/udp, 33423/udp, 39037/udp | Video, audio, speaker |
| 8654/tcp | RTSP stream (configurable), reachable only from Home Assistant itself by default |

If one of them is taken or not permitted, no port stays open, the integration reports
which one and Home Assistant retries. Port 53 is typically taken by AdGuard Home, Pi-hole,
dnsmasq or `systemd-resolved` on the same machine: add the static record there and turn
*Run the DNS server* off.

The RTSP stream has **no password**. It listens on `127.0.0.1` unless you expose it on the
local network in the settings; anyone on that network can then watch. Never forward these
ports from the internet.

### Limitations

- Without an account there is no thumbnail, no *Refresh* and *Test image fetch* button and no
  detection setting, and `aiwit.archive_event_clip` fails with an error. With an account they
  exist, but have no effect on a camera served locally.
- Video only, no sound and no two-way audio.
- One camera per Home Assistant instance.
- A camera belongs to one entry. You can have an entry with an account next to one without,
  but the second entry does not serve a camera that the first one has: a repair issue names
  the camera. To change its mode use *Configure* → *Mode* on the existing entry, or remove
  that entry.
- The live view uses the `stream` integration, part of `default_config`.

### Going back to cloud mode

1. Remove the static DNS record, or restore the previous DNS server in your router.
2. *Configure* → select the cloud. An entry without an account asks for the account and the
   client keys. All ports are released without restarting Home Assistant, and the live view
   comes through the cloud.
3. Restart the camera.

## Thumbnails in automations

`aiwit_event` / the ring and motion sensors fire immediately, **before** the cloud has the clip.
Trigger notifications on `aiwit_thumbnail_ready` instead; it carries `image_path`
(absolute filesystem path) and optionally `image_url` (`/local/...` only when
using the default www folder).

**Default** (empty option): files go to `<config>/www/aiwit/` →
`image_path` like `/config/www/aiwit/<id>_last.jpg`, `image_url` = `/local/aiwit/<id>_last.jpg`.

**Custom path** (Configure → options → *Thumbnail directory*): set e.g.
`/media/your_storage/aiwit/thumbnails` (must be in your HA allowlist for
`notify` / `telegram` / etc.). Then `image_path` points there and `image_url`
is not set.

```yaml
triggers:
  - trigger: event
    event_type: aiwit_thumbnail_ready
actions:
  - action: telegram_bot.send_photo
    data:
      file: "{{ trigger.event.data.image_path }}"
      caption: "Aiwit {{ trigger.event.data.event_type }}"
```

## Cloud clip archiving

Version 0.7.1 adds automatic archival of cloud clips while keeping storage and retention policy outside the integration. The integration emits a Home Assistant event named `aiwit_event` whenever a RING or PIR event is received. The event data contains:

- `device_udid`: Aiwit device UDID
- `event_type`: `ring` or `pir`
- `timestamp`: ISO-8601 timestamp of the socket notification

The `aiwit.archive_event_clip` service receives that event timestamp, lists the corresponding cloud clip category, and selects the `.ts2` whose filename timestamp (`YYYYMMDDHHMMSS.ts2`) is closest to the event. It then downloads the object using its per-clip `bucket`, `endpoint` and `pk`, and invokes the bundled `aiwit_ts2_decode.py` decoder to create an MP4.

The service requires an `output_root`, but the integration does not impose any host-specific path. The MP4 is written as:

```text
<output_root>/YYYYMMDD/YYYYMMDDHHMMSS.mp4
```

For example, an automation can choose `/media/your_storage/aiwit`, producing:

```text
/media/your_storage/aiwit/20250115/20250115112018.mp4
```

RING and PIR events are handled independently. If a PIR event and a doorbell press produce two clips, both are archived. Repeated socket notifications of the same event type within the integration's short duplicate-notification window are coalesced.

### Recommended automation: archive every RING/PIR event

```yaml
alias: Aiwit - Archive event clip
description: Archive the Aiwit cloud video generated by each RING/PIR event
mode: parallel
max: 10
triggers:
  - trigger: event
    event_type: aiwit_event
actions:
  - action: aiwit.archive_event_clip
    data:
      device_udid: "{{ trigger.event.data.device_udid }}"
      event_type: "{{ trigger.event.data.event_type }}"
      event_timestamp: "{{ trigger.event.data.timestamp }}"
      output_root: /media/your_storage/aiwit
      delay: 20
      retries: 8
      retry_delay: 15
```

The `output_root` value above is only an **automation choice**; it is not hard-coded in the integration. Change it to any absolute path exposed to Home Assistant.

### Recommended automation: purge old archives

Retention is deliberately **not implemented by the Aiwit integration**. Keep it in a separate Home Assistant automation. One portable approach is a Home Assistant `shell_command` plus a daily automation. Configure the command with the archive path that applies to your installation; the integration itself remains unaware of that path.

With a retention of 7 days, keep the folder dated exactly today minus 7 days and remove only folders strictly older than that date.

### Requirements for MP4 conversion

The integration bundles the supplied `aiwit_ts2_decode.py` decoder and relies on the `cryptography` package already provided by Home Assistant. The Home Assistant host/container must also provide the `ffmpeg` executable because the decoder uses it to remux the H.264/AAC streams into MP4.

See `CHANGELOG.md` for the complete release history.

## Client keys (required with an Aiwit account)

The Aiwit/EKEN cloud expects two fixed client keys that are embedded in the
official app. They belong to the vendor, so **this repository does not ship
them**: you extract them once from the app package you downloaded yourself,
then enter them in the setup form.

1. Get the official Android package of the Aiwit app (`.xapk` or `.apk`) from a
   source you trust. Version 2.6.2 is the one this integration was built against.
2. Run the helper (Python 3.8+, no extra dependency, nothing is sent over the network):

   ```bash
   python3 tools/extract_keys.py Aiwit_2_6_2.xapk
   ```

   Example of output:

   ```text
   Login signature key : <value shown here>
   Socket login key    : <value shown here>
   ```

   Use `--json` for machine-readable output. If several socket-key candidates
   are listed, try them in order. If a key is reported as `NOT FOUND`, the app
   version probably changed its internal layout: open an issue with the app version.
3. Paste both values in the integration setup form (or later in *Configure*).

If you upgrade from a version older than 0.7.12, Home Assistant will ask you
for the two keys once (a "reconfigure required" notification appears on the integration).

Use the app package only for your own device and account, in line with the
vendor's terms.

## Installation

### Manual

1. Copy `custom_components/aiwit` into your HA `config/custom_components/` folder.
2. Restart Home Assistant.
3. Settings → Devices & services → **Add integration** → **Aiwit / EKEN Doorbell**.
4. Choose **Full-local, no account** (see [full-local mode](#full-local-mode-live-view)), or
   **Aiwit account (cloud)** and enter the email + password used in the Aiwit/EKEN app, plus
   the two **client keys** (see above).

### HACS (custom repository)

Needs Home Assistant 2024.12 or later.

1. In HACS → menu ⋮ (top right) → **Custom repositories**.
2. Paste the repository URL (`https://github.com/steph30j/Aiwit-HA`), category **Integration**.
3. Search for "Aiwit" in HACS → Integrations, then **Download**.
4. Restart Home Assistant, then configure the integration (Settings → Devices & services).

## Recommendation: secondary account

Like CloudEdge, the cloud may allow only one active session. Prefer:

1. Create a second Aiwit account  
2. Share the doorbell with it  
3. Use that account in Home Assistant  

## Debug logging

```yaml
logger:
  default: warning
  logs:
    custom_components.aiwit: debug
```

## Automation example

```yaml
automation:
  - alias: Doorbell pressed
    trigger:
      - platform: state
        entity_id: binary_sensor.aiwit_xxxxxxxx_ring
        to: "on"
    action:
      - service: notify.mobile_app_phone
        data:
          title: Sonnette
          message: Quelqu'un sonne à la porte
```

## Credits

Protocol reverse-engineered from `com.eken.doorbell` APK and live socket captures.  
Structure inspired by [fradaloisio/cloudedge-ha](https://github.com/fradaloisio/cloudedge-ha).
