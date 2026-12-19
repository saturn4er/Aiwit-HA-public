# Aiwit / EKEN Doorbell — Home Assistant integration

<p align="center"><img src="https://raw.githubusercontent.com/steph30j/Aiwit-HA/main/custom_components/aiwit/brand/icon.png" width="128" alt="Aiwit / EKEN Doorbell"></p>

**Current version: 0.8.0**

Unofficial integration for **Aiwit / EKEN** video doorbells (API `api.v2.gdxp.com`).

Inspired by [cloudedge-ha](https://github.com/fradaloisio/cloudedge-ha).

**Recommended setup: [full-local, without an Aiwit account](#full-local-mode-live-view).** The
camera talks to Home Assistant only, and you get a live view.

> **Personal use only** with your own account and device. Protocol is not publicly documented by the vendor.

## Features

| Entity | Type | Description |
|--------|------|-------------|
| Doorbell | `event` | Fires for every ring; made for automations and the doorbell triggers of Home Assistant |
| Motion | `event` | Fires for every motion |
| Ring | `binary_sensor` | Doorbell button (`wakeup_type=RING`) |
| Motion | `binary_sensor` | PIR motion (`wakeup_type=PIR`) |
| Charging | `binary_sensor` | Battery charging (USB plugged in) |
| Battery | `sensor` | Battery %, kept over a restart |
| Wi‑Fi signal | `sensor` | RSSI (dBm) |
| Connection | `binary_sensor` | Connected to the cloud; in full-local mode: Home Assistant has heard from the camera, asleep or awake, in the last 3 minutes |
| Awake | `binary_sensor` | The camera is awake, full-local mode only |
| SSID | `sensor` | Current Wi‑Fi network name |
| Humanoid detection level | `sensor` | Raw nn_sens property (diagnostic, read-only) |
| Ring volume | `number` | Slider 0-100 %, see [Ring volume](#ring-volume) |
| Firmware | `sensor` | Firmware version (+ MCU / MAC attrs) |
| MCU version | `sensor` | Version of the second processor, **disabled by default** |
| SD card size, SD card free | `sensor` | GiB, the numbers that the app shows as GB; kept over a restart |
| Refresh | `button` | Wake device + pull status, cloud mode only |
| Test image fetch | `button` | Fetch the latest thumbnail at once, cloud mode only, **disabled by default** |
| Format SD card | `button` | **Erases the SD card**, **disabled by default**, see [Format the SD card](#format-the-sd-card) |
| Last event image | `image` | Picture of the latest ring or motion, kept over a restart |
| Motion reaction delay | `number` | Slider 1 (fastest) to 25, see [Motion detection](#motion-detection) |
| Humanoid detection | `select` | Low / Standard / High, cloud mode only, **disabled by default**, see below |
| Motion detection | `switch` | On / off, see [Motion detection](#motion-detection) |
| Human detection | `switch` | `nn_label` property (on/off), cloud mode only, same master-account caveat, **disabled by default** |
| Live view | `camera` | Live video, through the [vendor cloud](#live-view-through-the-cloud) or in [full-local mode](#full-local-mode-live-view) |

Events come from the **realtime TCP socket**, or from the camera itself in full-local mode. Ring stays `on` ~5s, Motion ~30s, then auto-resets.

### Detection types

The cloud only reports `wakeup_type` = `RING` | `PIR` | `WIFI`.  
There is **no separate "person detected" event** on the socket we reversed.  
Person AI, if any, stays in the paid cloud path of the official app.

### Motion detection

*Motion detection* turns the motion sensor on and off. *Motion reaction delay* is the scale of the
app: `1` reacts fastest, `25` slowest. Both work in both modes and show the value that the camera
confirmed or reported last, or the one that waits for it.

- With the detection off the delay can still be changed. It applies when you turn the detection on.
- **Cloud:** the cloud stores the value and wakes a sleeping camera to apply it, like the app. An
  account that does not own the camera may be refused.
- **Full-local:** a sleeping camera is [woken for the change](#changes-while-the-camera-sleeps). Until
  it confirms, the switch and the slider show the new value with the attributes `pending: true` and
  `pending_level` (`0` = off). The camera gets the confirmed value with every session.
- The camera goes back to sleep right after a change, which can end a live view.
- The camera reports level `3` also for level `1`. Home Assistant shows the level that was set, or `1`
  if it is unknown.
- Both entities have the attributes `confirmed_level`, the level that the camera has (`0` = off), and
  `reported_level`, its bare report.

The app's *Motion Alert* and *Ring Alert* are notification settings of the account. They send nothing
to the camera, so the integration does not have them.

#### Changes while the camera sleeps

In full-local mode *Motion detection*, *Motion reaction delay* and *Ring volume* apply to a sleeping
camera like this:

- 2 s after your last change the camera is woken without its video, gets all changes at once, confirms
  them and goes back to sleep. Every such wake costs a little battery. A value that the camera
  already has does not wake it.
- The entities show the new value at once, with `pending: true` until the camera has confirmed it.
- If the camera does not wake up within 60 s, the change keeps waiting and a notification tells you.
  It is sent when the camera wakes up the next time. With the motion detection off that is a ring, the
  live view or another change.
- If the camera refuses the change or does not confirm it, the entities go back to the old value and a
  notification tells you.
- A restart of Home Assistant discards a waiting change.
- Waking the camera for a change has only been tested with a camera emulator.

### SD card

*SD card size* and *SD card free* keep the last known values while the camera has not read its card,
and over a restart.

#### Format the SD card

The *Format SD card* button **erases everything on the card, without asking**. It is disabled by default:
enable it on the device page. On a dashboard, let the card ask first:

```yaml
type: button
entity: button.aiwit_xxxxxxxx_format_sd_card
name: Format SD card
tap_action:
  action: perform-action
  perform_action: button.press
  target:
    entity_id: button.aiwit_xxxxxxxx_format_sd_card
  confirmation:
    text: Erase everything on the SD card of the doorbell?
```

`confirmation: true` asks with the standard text. The confirmation belongs to this card only: the device
page, automations and voice assistants press the button without it.

- A sleeping camera is woken without its video, which can take up to 60 s. If it does not come, nothing is sent, also not
  later.
- The camera answers after about 20 s. The button then updates *SD card size* and *SD card free*, or
  shows an error if the camera refuses or does not answer within 60 s.
- Close the live view first: the camera can refuse while it is busy. A view opened during the format
  starts after it.
- **Cloud:** the request is the one of the app, which offers it only to the account that owns the camera.
- Every request is logged as a warning.
- The request is known from a recording of the app and the camera. The button itself has only been tested
  with a camera emulator.

### Humanoid detection (switch + select, 3 levels)

Confirmed by disassembling the app (2.6.2): the *Human Detection* screen writes
`nn_label` (0/1 switch) and `nn_sens` (slider **15..50**, app default 25) in one
`app_update_property` call. The app shows three zones:

| `nn_sens` | Select option | App text |
|-----------|---------------|----------|
| < 27 | Low (writes 20) | Low accuracy: more clips, shortest battery life |
| 27 - 38 | Standard (writes 33) | Standard accuracy |
| >= 39 | High (writes 45) | High accuracy: fewer clips, longest battery life |

`switch.*_human_detection` = `nn_label`. If the select shows *unknown*, the stored value lies
outside the slider range: pick a level once to set a valid one. The switch and the select show what
the camera reports. With a secondary account the cloud ignores a change, so they keep the old value.

### Device brand icon

Ships its own icon under `custom_components/aiwit/brand/` (HA 2026.3+
local brand images feature — no external submission needed). Sourced from
the official app's own `icon.png` inside the APK/XAPK package.

### Last event image

The picture of the latest event is also shown after a restart. In full-local mode it comes from
the camera, see [Event pictures](#event-pictures).

In cloud mode, after a ring/PIR event, we wait ~10s (time for the cloud to finish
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

The *Ring volume* slider shows the value that the camera reported last. With an awake camera, and in
cloud mode, it changes only once the camera has confirmed the new one. If it does not, Home Assistant shows an error. While you
drag the slider only the last value counts. The attribute `reported_volume` always has the volume that
the camera confirmed or reported last.

- **Cloud:** the cloud wakes a sleeping camera for about 2 seconds to apply the change.
- **Full-local:** a sleeping camera is [woken for the change](#changes-while-the-camera-sleeps). Until
  it confirms, the slider shows the new value with the attributes `pending: true` and `pending_volume`.

## Live view through the cloud

An entry with an Aiwit account has a `camera` entity that shows the live video the way the
phone app does: the camera sends it to the vendor's relay, and Home Assistant fetches it from
there. It needs no change on the router and no open port. The view has the sound of the camera;
talk-back is not supported.

- Opening the view wakes the camera; the picture appears after about 3 to 5 seconds. Still
  images never wake it.
- The camera is sent back to sleep 30 seconds after the last viewer has left, and after a
  watch limit of 10 minutes even if a view is still open. The notes in
  [Live view and battery](#live-view-and-battery) apply here too.
- The stream is only reachable from Home Assistant itself.
- The sound comes from the audio port of the relay, as AAC-LC (8 kHz, mono) that is encrypted with
  the key of the session like the video. Silence fills its pauses.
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
  entry can also run in full-local mode: *Configure* → *Full-local mode*. The account stays
  stored, so you can go back.

What changes for you:

- The camera shows as **offline in the phone app**.
- **Cloud recording stops**: no clips and no cloud thumbnails for new events.
  `aiwit.archive_event_clip` only finds clips recorded earlier. The `aiwit_thumbnail_ready`
  event is fired with the pictures that the camera sends to Home Assistant.
- The entities that change settings through the cloud are removed.
- One camera per Home Assistant instance. Of an account with several cameras only the paired
  one has a live view.

See [Status](#status) for what has been tested on a real camera.

### What you need

- A **fixed IP address for Home Assistant** (a DHCP reservation on the router is enough). The
  examples below use `192.168.1.10`.
- **Two static DNS records on your router**, both → the IP address of Home Assistant:

  | Name | Use |
  |------|-----|
  | `api.gdxp.com` | the servers of the camera |
  | `britain.oss-eu-west-1.aliyuncs.com` | the pictures of rings and motion |

  The camera must use the router as its DNS server, which is the default. Without static
  records, use the [built-in DNS server](#without-static-dns-records-the-built-in-dns-server),
  which answers both names.

Home Assistant checks the second record before it lets the camera upload pictures, because with a
missing record they would go to the vendor's storage on the internet. If Home Assistant uses another
DNS server than the camera, check the record from another device and turn on *The camera reaches the
storage host* in the advanced settings.

Records on a router cover IPv4 (A) only. If the router also answers IPv6 (AAAA) queries for
these names with the vendor's addresses, let it return none, so that the camera cannot go
around Home Assistant.

> **Keep the camera on a network that you trust.** The camera does not prove who it is. A device
> on the same network that knows the UID of the camera can pose as it, get the key of the video
> and fake rings, motion and pictures. If that matters to you, put the camera on its own network
> (VLAN) from which only the [ports](#ports) of Home Assistant can be reached.

#### The DNS records on common routers

Replace `192.168.1.10` with the IP address of Home Assistant.

- **MikroTik** (the camera must use the router as DNS server):

  ```text
  /ip dns static add name=api.gdxp.com address=192.168.1.10
  /ip dns static add name=britain.oss-eu-west-1.aliyuncs.com address=192.168.1.10
  /ip dns cache flush
  ```

- **OpenWrt** (dnsmasq):

  ```sh
  uci add_list dhcp.@dnsmasq[0].address='/api.gdxp.com/192.168.1.10'
  uci add_list dhcp.@dnsmasq[0].address='/britain.oss-eu-west-1.aliyuncs.com/192.168.1.10'
  uci commit dhcp && /etc/init.d/dnsmasq restart
  ```

  On any other dnsmasq: `address=/api.gdxp.com/192.168.1.10` in its configuration, and the same
  for the other name.
- **Pi-hole**: *Settings* → *Local DNS Records* (older versions: *Local DNS* → *DNS Records*),
  the two names, IP `192.168.1.10`.
- **AdGuard Home**: *Filters* → *DNS rewrites* → *Add DNS rewrite*, the two names,
  answer `192.168.1.10`.
- **FRITZ!Box**: it has no static DNS records. Use Pi-hole or AdGuard Home, or the built-in
  DNS server below: *Home Network* → *Network* → *Network Settings* → *IPv4 Settings* →
  *Local DNS server* = `192.168.1.10`.
- **Any other router**: look for "static DNS", "DNS host records" or "local DNS" and add the
  two names with the address of Home Assistant.

#### Without static DNS records: the built-in DNS server

Choose *Built-in DNS server* (the default) and let the router's DHCP hand out the IP address of
Home Assistant as the **only** DNS server, if possible for the camera only. With a second DNS
server the camera may bypass Home Assistant. Home Assistant answers the two names itself and
forwards every other query to the *Upstream DNS server* (`1.1.1.1` by default).

- **When Home Assistant is down, DNS is down** for every client that uses it.
- **Avoid a DNS loop**: if the router forwards its queries to Home Assistant, the upstream
  must not be the router. Use a public server such as `1.1.1.1`. Home Assistant's own
  addresses are refused.

With static DNS records, choose *DNS records on the router*: port 53 is then not used.

### Ports

The camera must reach Home Assistant on these ports:

| Port | Use |
|------|-----|
| 8100/tcp, 8888/tcp | Camera registration and commands |
| 25050/udp, 17051/udp, 17052/udp, 37051/udp | Camera keepalive and session |
| 34038/udp, 33423/udp, 39037/udp | Video, audio, speaker |
| 80/tcp | Receives the event snapshot the camera uploads |
| 53/udp, 53/tcp | Only with the built-in DNS server |
| 8654/tcp | RTSP stream (configurable), only from Home Assistant itself by default |

The setup checks that these ports are free. If one is taken later, the integration opens none of
them, says which one, and Home Assistant retries. Port 53 is typically taken by AdGuard Home,
Pi-hole, dnsmasq or `systemd-resolved` on the same machine: add the two records there and choose
*DNS records on the router*.

**Port 80 is optional.** If it is taken, everything else works and a repair message tells you; the
camera is then woken once more for each picture. With *Pictures of rings and motion* off the port is
opened too, because the camera keeps its upload setting for some sessions: what it still uploads
stays in your network and is dropped.

- **Home Assistant OS**: nothing to do, the ports are opened on the host.
- **Docker**: use `network_mode: host`. With published ports instead, publish every port of
  the table with its protocol, and set *IP address of Home Assistant* by hand to the address
  of the Docker host: the detected address is the one of the container.
- **Core** (Python venv): ports 53 and 80 are below 1024 and need the right to open them (on
  Linux for example `CAP_NET_BIND_SERVICE`). Without it, use static DNS records.

The RTSP stream has **no password**. It listens on `127.0.0.1` unless you expose it on the local
network in the settings; anyone on that network can then watch and listen. Never forward any of these ports
from the internet.

### Event pictures

With *Pictures of rings and motion* on (the default), *Last event image* shows a picture of each
ring and motion; its state is the time of the event. The last 20 pictures of the camera are kept in
the [picture folder](#picture-folder).

1. **Upload.** 10 to 30 s after a ring or motion the camera uploads its own snapshot over HTTP to
   `britain.oss-eu-west-1.aliyuncs.com`, which leads to port 80 of Home Assistant. This costs no
   extra battery.
2. **Fallback.** When no upload arrives, the camera is woken once more for about 2 s and a frame
   of that video becomes the picture. This costs battery: a ring always gets such a wake, motion
   at most once per *Minimum time between extra wakes for motion* (5 minutes by default).

Turn *Pictures of rings and motion* off to get no uploads and no extra wakes.

If a reverse proxy already serves port 80 of the same address, let it forward `/download/` to Home
Assistant and turn on *A reverse proxy serves port 80* in the advanced settings. Example for nginx:

```nginx
location /download/ {
    proxy_pass http://127.0.0.1:8123;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $remote_addr;
}
```

Home Assistant must trust the proxy (`http:` → `use_x_forwarded_for` and `trusted_proxies`). The
proxy must not redirect this path to HTTPS.

The upload is confirmed on a DBV5 doorbell, firmware 3.5.5, SoC Grain Media GM1355-Q2.

### Setup

1. Make sure you have everything from [What you need](#what-you-need).
2. Add the DNS records on the router (or prepare the built-in DNS server).
3. *Settings → Devices & services → Add integration → Aiwit / EKEN Doorbell*, choose
   **Full-local, no account**, read the warning, check the settings and confirm:

   | Setting | Default | Description |
   |---------|---------|-------------|
   | How the camera finds Home Assistant | built-in DNS server | Or the DNS records on the router |
   | Pictures of rings and motion | on | See [Event pictures](#event-pictures) |
   | Picture folder | `<config>/aiwit` | See [Picture folder](#picture-folder) |
   | Watch limit | `10` | Minutes of continuous viewing after which the camera goes back to sleep, `0` = unlimited |
   | *Advanced settings* | | |
   | IP address of Home Assistant | detected | The address the camera can reach; a main setting if it is uncertain, for example in Docker |
   | Upstream DNS server | `1.1.1.1` | Only for the built-in DNS server, see the DNS loop warning above |
   | RTSP port | `8654` | Port of the local video stream |
   | Expose the RTSP stream on the local network | off | Needed only to watch from another device; the stream has **no password** |
   | Minimum time between extra wakes for motion | `5` | Minutes |
   | A reverse proxy serves port 80 | off | See [Event pictures](#event-pictures) |
   | The camera reaches the storage host | off | Only with DNS records on the router, see [What you need](#what-you-need) |

   The last step shows the DNS records with your address.

4. If you redirected the camera with NAT rules on the router for earlier tests, remove them:
   they conflict with the DNS records.
5. **Restart the camera** (no factory reset). It keeps the
   server addresses it has stored, for minutes even if they do not answer, and a button press
   does not make it ask for new ones.
6. Check that it came: the *Awake* sensor turns on while the camera is awake. If no camera was
   expected before, a notification names the one that is **paired**. Press the button once to test
   the ring.

The first camera that registers is paired and every other one is refused. To replace it:
*Configure* → *Forget the paired camera*, or delete its device. An entry with an Aiwit account
that has exactly one camera expects that camera from the start; the same option lets it pair
another one.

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
- If the camera sends no video for 20 s, the session ends and the camera cannot be woken
  again until every viewer has been gone for 90 s.
- Still images, such as dashboard thumbnails, never wake the camera: they show the last
  image received.
- **A dashboard left open on the live view keeps the camera awake** until the watch limit is
  reached. Every later ring or motion starts the limit again. With the limit set to `0` the
  camera stays awake, and is woken again if the stream drops, until the dashboard is closed.
- Anything that keeps the stream open keeps the camera awake. Do not enable *Preload camera
  stream* for this camera, and do not connect a permanent recorder (NVR) to the RTSP port.
- A start of Home Assistant wakes the camera once only while none is paired. A stop or a reload
  sends an awake camera to sleep.

### Status

Tested on one real camera: DBV5, firmware 3.5.5, SoC Grain Media GM1355-Q2.

- **Works**, with DNS records on the router: live view with sound (sessions of up to two minutes
  without a break or a decoding error), ring, motion, changing the ring volume, the motion reaction
  delay and turning the motion detection off, the SD card sensors, waking the camera and sending it
  back to sleep, also when Home Assistant stops.
- **Works**: event pictures, by upload and by the extra wake, and the media key derived from the UID.
- **Works** in cloud mode: live view with sound, changing the ring volume.
- **Not yet confirmed**: a busy port 80, the reverse proxy, ending a session after 20 s without
  video, waking a sleeping camera to apply a setting, and the *Format SD card* button. They work
  against a camera emulator.
- **Not yet confirmed** either: the built-in DNS server, the watch limit, the notification blueprint
  on a phone, Home Assistant 2025.4 itself, and other models and firmware versions. Please report
  your results.
- **Open question**: the camera also contacts `119.29.29.29`, a public DNS-over-HTTP service.
  Whether it uses it to find the vendor server instead of your DNS record is not known. If
  your camera never comes, see [Troubleshooting](#troubleshooting).

### Limitations

- There is no cloud thumbnail, no *Refresh* button and no setting of the human detection. Without an account
  `aiwit.archive_event_clip` fails with an error.
- The live view has sound, but there is no two-way audio.
- A camera belongs to one entry. You can have an entry with an account next to one without,
  but the second entry does not serve a camera that the first one has: a repair issue names
  the camera. An account whose cameras all have an entry cannot be added. To change the mode of a
  camera use *Configure* on the existing entry, or remove that entry.
- The live view uses the `stream` integration, part of `default_config`.

### Going back to cloud mode

1. Remove the static DNS records, or restore the previous DNS server in your router.
2. *Configure* → *Cloud mode*. An entry without an account asks for the account and the
   client keys. All ports are released without restarting Home Assistant, and the live view
   comes through the cloud.
3. Restart the camera. It shows as online in the phone app again.

### Troubleshooting

- **The camera does not come** (*Awake* never turns on):
  - Restart the camera again after the DNS change; a button press is not enough.
  - Flush the router's DNS cache (MikroTik: `/ip dns cache flush`; OpenWrt: restart dnsmasq).
    Check from a computer: `nslookup api.gdxp.com 192.168.1.1` (your router) must answer the
    IP address of Home Assistant.
  - Make sure DHCP gives the camera only DNS servers that know the record: no second DNS
    server, and no IPv6 DNS server announced by the router that bypasses it.
  - Check that nothing between the camera and Home Assistant blocks the [ports](#ports), and
    that Home Assistant's log does not report a port that cannot be opened.
- **Report a problem** with the diagnostics: *Settings → Devices & services → Aiwit* → ⋮ →
  *Download diagnostics*. Account, keys, UID, MAC and Wi-Fi name are removed from the file.
- ***Connection* is off**: the camera has sent nothing for 3 minutes. Its battery may be empty, or it
  is out of reach of the Wi-Fi. A repair message follows after about 15 minutes.
- **Live view answers 503**: the camera sent no video for 20 s. Close every view, wait about
  90 s and open it again.
- **A repair message** of the integration names the problem: no camera has come, a taken port 53
  or 80, a storage host that leads elsewhere, or a crash of the camera.
- **No event pictures**: check that *Pictures of rings and motion* is on, that
  `britain.oss-eu-west-1.aliyuncs.com` resolves to Home Assistant and that port 80 is open. When
  no upload arrives the camera falls back to an extra wake; motion within the minimum time after
  the last extra wake gets no picture.
- **The IP address of Home Assistant changed**: change the DNS records (or the DHCP DNS server),
  set the new address in *Configure* → *Full-local mode* → *Advanced settings*, and restart the camera. Give
  Home Assistant a fixed address to avoid this.

### Technical notes

- The camera asks `api.gdxp.com` for its servers when it starts (`device_check` on port 8100).
  Home Assistant answers with its own address for every service.
- The camera encrypts its video with the key of the session message and takes any 16 letters and
  digits. Home Assistant derives the key from the UID of the camera.
- On a ring or motion the camera uploads its snapshot to `<bucket>.<endpoint>` on port 80. The
  firmware (DBV5, 3.5.5, SoC Grain Media GM1355-Q2) crashed with other endpoints than an
  `aliyuncs.com` host or a name that never resolves. The credentials only need the vendor's
  shape; Home Assistant sends made-up ones that open nothing. Without a receiver the storage is a
  `.invalid` name, so no upload is attempted. The camera applies this setting from its next
  session on.
- After a ring or motion the camera stays awake until its picture has arrived, up to 35 s. Without
  uploads it goes back to sleep after about 8 s. The extra wake for a picture streams about 2 s; the
  first key frame at least 1 s after the start is used, because the exposure needs that time. The
  camera has 60 s to answer this wake, after that the event gets no picture.
- After a start Home Assistant learns the address of a sleeping camera from its keepalive, which
  comes every 16 s.
- The sound of the camera comes on port 33423/udp with the same transport and key as the video:
  AAC-LC frames (8 kHz, mono, with an ADTS header) of 128 ms each. The camera pauses the sound
  within a session: recordings have pauses of 0.4 to 6.7 s while the video goes on. Its timestamps are in
  milliseconds on the clock of the video. In nine recorded sessions of 1 to 6 minutes the sound
  arrived a constant 0.1 s after video with the same timestamp, without drift.
- The RTSP stream passes the sound on as a second track (`MPEG4-GENERIC`). Where the sound is more
  than 0.5 s behind the video, silent frames fill the pause, because the live view of Home Assistant
  holds back the video until sound arrives. The first client waits up to 1.5 s for the sound. Once the
  camera has sent any, the track is offered at once until Home Assistant restarts. If none came in
  that time, later clients do not wait, and get the track only after some sound has arrived.
- `119.29.29.29` was seen by the router, never in captures of the traffic to Home
  Assistant.

## Thumbnails in automations

`aiwit_event` / the ring and motion sensors fire immediately, **before** there is a picture.
Trigger notifications on `aiwit_thumbnail_ready` instead; it carries `image_path`
(absolute filesystem path) and `image_url` (only for a folder below `<config>/www`). The event is
fired in both modes; in full-local mode it comes once per ring or motion that has a picture.

### Doorbell notification blueprint

A ready automation for the Home Assistant app: a push for every ring, and for motion if you like, with
the picture of the event and a button that opens the live view.

[![Import the blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fsteph30j%2FAiwit-HA%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Faiwit%2Fdoorbell_notification.yaml)

HACS does not install blueprints. Use the button, or *Settings* → *Automations & scenes* →
*Blueprints* → *Import blueprint* with the address
`https://github.com/steph30j/Aiwit-HA/blob/main/blueprints/automation/aiwit/doorbell_notification.yaml`.
You can also copy the file to `<config>/blueprints/automation/aiwit/`. Then create an automation from it
and choose the entities of one camera and your phones.

- **The push comes at once**, without a picture. The picture usually arrives 10 to 30 s later and then
  replaces the notification silently. Turn off *Notify before the picture is there* to get one push
  with the picture, or without it after 35 s (*Wait for the picture*).
- *Critical notification on iOS* applies to rings only. The update with the picture is not critical, and
  iOS does not replace critical notifications, so an iPhone may show two.
- *Cooldown* ignores repeated rings and motion. Motion never holds back a ring.
- Up to 10 phones. A phone that cannot be reached does not hold back the others. After you rename a phone
  in the app, check that it still gets the push: the action is found by the name of the device.

### Picture folder

**Default** (empty option): the pictures go to the private folder `<config>/aiwit`, which Home
Assistant does not serve. `image_path` is like `/config/aiwit/<id>_last.jpg`. Actions such as
`telegram_bot.send_photo` need the folder in the allowlist:

```yaml
homeassistant:
  allowlist_external_dirs:
    - /config/aiwit
```

For a notification of the mobile app no file is needed, use the image entity:
`image: /api/image_proxy/image.<your_camera>_last_event_image`.

The folder keeps the last 20 pictures of the full-local mode and the last 100 thumbnails of the
cloud for each camera.

**Another folder** (*Configure* → the mode → *Picture folder*): an absolute path such as
`/media/your_storage/aiwit/thumbnails`. With a folder below `<config>/www`, for example
`/config/www/aiwit`, `image_url` is set to `/local/aiwit/<id>_last.jpg`. Everyone who reaches Home
Assistant can open such a file **without signing in**. Thumbnails of the cloud are never deleted from
a folder of your own.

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

Cloud clips can be archived automatically; storage and retention policy stay outside the integration. The integration emits a Home Assistant event named `aiwit_event` whenever a RING or PIR event is received. The event data contains:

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

The integration bundles the `aiwit_ts2_decode.py` decoder and relies on the `cryptography` package already provided by Home Assistant. The Home Assistant host/container must also provide the `ffmpeg` executable because the decoder uses it to remux the H.264/AAC streams into MP4.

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
3. Paste both values in the integration setup form (or later in *Configure* → *Cloud mode* →
   *Client keys*).

If you upgrade from a version older than 0.7.12, Home Assistant will ask you
for the password and the two keys once (a "reconfigure required" notification appears on the
integration).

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

Needs Home Assistant 2025.4 or later.

1. In HACS → menu ⋮ (top right) → **Custom repositories**.
2. Paste the repository URL (`https://github.com/steph30j/Aiwit-HA`), category **Integration**.
3. Search for "Aiwit" in HACS → Integrations, then **Download**.
4. Restart Home Assistant, then configure the integration (Settings → Devices & services).

## Recommendation: secondary account

Like CloudEdge, the cloud may allow only one active session. Prefer:

1. Create a second Aiwit account  
2. Share the doorbell with it  
3. Use that account in Home Assistant  

When another client signs in with the account of Home Assistant, the cloud ends the session of Home
Assistant. The log says so, and Home Assistant connects again after 2 minutes.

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
    triggers:
      - trigger: state
        entity_id: event.aiwit_xxxxxxxx_doorbell
        not_from: unavailable
        not_to:
          - unavailable
          - unknown
    actions:
      - action: notify.mobile_app_phone
        data:
          title: Doorbell
          message: Somebody is at the door
```

## Credits

Protocol reverse-engineered from `com.eken.doorbell` APK and live socket captures.  
Structure inspired by [fradaloisio/cloudedge-ha](https://github.com/fradaloisio/cloudedge-ha).
