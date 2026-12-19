# Changelog

All notable changes to this project are documented here.

## [Unreleased]

### Breaking changes
- *PIR sensitivity* (select) and the old *Motion detection* switch of the cloud mode are replaced by
  *Motion reaction delay* and a new *Motion detection* switch. Change them in your automations.
- The sensors *PIR level* and *Ring volume* are gone, and the update removes them from Home Assistant.
  Use *Motion detection*, *Motion reaction delay* and the *Ring volume* slider. Their attributes
  `confirmed_level`, `reported_level` and `reported_volume` have the values of the camera.

### Added
- *Motion detection* (on/off) and *Motion reaction delay* (1 to 25) in both modes. In full-local mode
  the camera gets its own level at every wake, not always the fastest one.
- *SD card size* and *SD card free*.
- *Format SD card*, a button that [erases the card](README.md#format-the-sd-card) in both modes. Disabled
  by default.
- *MCU version*, disabled by default.
- The device page shows the serial number of the app if the entry has an Aiwit account.
- An automation [blueprint](README.md#doorbell-notification-blueprint) for notifications of rings and
  motion with the picture and a live view button.
- Cloud: the live view has sound, taken from the audio port of the vendor's relay. The log says so if the
  vendor's cloud asks for KCP on the relay, which is not supported.
- Full-local: the live view has sound, with silence where the camera pauses it. A camera with an unsupported audio format is named in the log.
- Full-local: a *Connection* sensor that turns off when the camera has sent nothing for 3 minutes, for
  example with an empty battery. The repair message for a missing camera also comes while Home
  Assistant runs.
- *The camera reaches the storage host* in the advanced settings, for a Home Assistant that uses another
  DNS server than the camera.

### Changed
- An account whose cameras all belong to other entries is not added: the setup names the entry whose
  mode you can change instead.
- Home Assistant 2025.4 or later is required.
- With DNS records on the router the camera uploads pictures only once the storage host leads to Home
  Assistant. The built-in DNS server answers the storage host also with the pictures turned off, and
  what the camera still uploads is dropped.
- The default picture folder keeps the last 100 cloud thumbnails of each camera. Older ones are
  deleted; a folder of your own keeps them all.
- Full-local: a change of the motion detection, its delay or the ring volume
  [wakes a sleeping camera](README.md#changes-while-the-camera-sleeps) for a moment, without video. It is
  shown at once, with the attribute `pending` until the camera confirms it. If the camera does not wake
  up, the change waits for the next session and a notification says so.
- *Human detection* is disabled by default in new installations, and shows what the camera reports.
- *Charging* is unknown until the camera has reported it. Ring volume, SSID and motion level survive a
  restart.
- Notifications, errors of the archive action and its description are translated.

### Fixed
- The MAC address of the camera is stored without a device registry call that Home Assistant 2027.9 drops.
- Cloud: the setup, a change of the account and a reload keep the session of the last login. A second
  login right after the first could leave the account without cameras.
- Cloud: the camera list is read again after every new login, and every 2 minutes until it is known.
- Cloud: when another client takes over the account, Home Assistant connects again after 2 minutes
  and shows its cameras as disconnected until then.
- Cloud: a session that ends while its relay is being opened sends no more pings, and a relay with an
  invalid port ends the session.
- A camera that the account already has gets its live view as soon as it is paired.
- A late camera gets 60 s to answer the wake for a picture.
- The picture of a ring that arrives during the next motion does not end that session.
- The repair messages for the storage host and for a crash go away as described.
- The last picture after a restart is the newest one, also after a change of the mode.
- The picture folder is checked before it is stored.
- The address of a Docker container is not suggested as the address of Home Assistant.
- Ports that Home Assistant may not open are told apart from ports in use.
- Diagnostics work for an entry that cannot start.

## [0.8.0]

### Breaking changes
- The options of *PIR sensitivity* and *Humanoid detection* are `low`, `standard` and `high`
  instead of `Faible`, `Standard` and `Haut`, and are shown in your language. Change them in your
  automations and scripts. The `label` attributes of the two level sensors use the same names.
- Pictures are kept in the private folder `<config>/aiwit` unless you have chosen a folder. The
  files of the public folder `<config>/www/aiwit` are moved there, and `image_url` of
  `aiwit_thumbnail_ready` is set only for a folder below `<config>/www`. To keep the old
  behaviour set the picture folder to `/config/www/aiwit`. To send `image_path` with an action
  add `/config/aiwit` to `allowlist_external_dirs`.
- The *Connection* sensor (`online` / `offline`) is a binary sensor; in full-local mode it is
  called *Awake*.
- The `charging` attribute of the battery sensor is gone: use the *Charging* binary sensor.
- The *Ring* binary sensor has no device class.
- The selects, switches and buttons of the cloud are removed from an entry in full-local mode.
- The *Ring volume* sensor and *Test image fetch* are disabled by default in new installations.

### Added
- Full-local: *Last event image* with a picture of each ring and of motion, also shown as the
  camera's still image. The camera uploads the snapshot over HTTP on the event (received on
  port 80; `britain.oss-eu-west-1.aliyuncs.com` must lead to Home Assistant, the built-in DNS
  server answers it). The last 20 pictures are kept. When no
  upload arrives a short extra wake after the event provides the frame instead (for motion at
  most every 5 min).
- Full-local: the camera gets the server configuration that ran without a crash on a real
  camera (encryption flags, IPv6 fields, a silent stun server on 17052/udp).
- **Ring volume control**: a `number` slider in both modes that shows only what the camera
  confirmed.
- **Live view through the vendor cloud**: entries with an Aiwit account have a `camera` entity
  too. Home Assistant watches through the vendor's relay, wakes the camera only for a viewer
  and applies the same 30 s release and watch limit as the full-local mode. No router change.
- A repair message when the Aiwit account of an entry does not have its camera, for example
  after the account was changed.
- The battery level in cloud mode: the camera is asked for it when it is awake. A camera that does
  not answer after a start is woken again after 1, 5 and 15 minutes, unless somebody watches it.
- **Setup without an Aiwit account**: the first setup step offers *Full-local, no account*.
  Such an entry never contacts the vendor cloud.
- **Full-local mode**: Home Assistant replaces the vendor cloud for the camera and provides a
  live view (`camera` entity, RTSP). Ring/PIR events, battery and Wi-Fi signal come directly
  from the camera. Opening the live view wakes the camera, which goes back to sleep after
  30 s without a viewer. A *watch limit* (10 minutes by default) sends it to sleep even if a
  view stays open; every ring or motion starts it anew. Entries with an account select the
  mode in *Configure*. See the README for the setup and the limitations.
- The first camera that registers in full-local mode is paired, every other one is refused.
  *Forget the paired camera* in the options opens the pairing again, also for the only camera
  of an account.
- A camera belongs to one Aiwit entry. Another entry that meets it does not serve it and
  reports it as a repair issue.
- The built-in DNS server is optional: two static DNS records on the router do the same.
- Port 80 is optional too: if it is taken the rest works. A reverse proxy can forward the uploads.
- No media key is asked for: it is derived from the UID of the camera.
- Event entities *Doorbell* and *Motion*.
- Diagnostics without private data, and repair messages for a camera that does not come, a taken
  port 53 or 80, a storage host that leads elsewhere, and a crash of the camera.
- The last picture, battery level, Wi-Fi signal and firmware version survive a restart.
- The device page shows the model, the firmware, the serial number and the MAC address.

### Changed
- The options start with a menu of the two modes. Rarely needed settings are in a section of
  their own, the ports are checked before they are stored, and *Forget the paired camera* has its
  own step. The device of a camera that the account does not have can be deleted.
- A paired camera is not woken when Home Assistant starts. An awake one is sent to sleep when
  Home Assistant stops or reloads the integration.
- Names of entities are translated.

### Security
- The servers of the full-local mode limit the connections of each host and check the format of
  the camera UID and of uploaded pictures. An exposed RTSP stream serves local addresses only.
- No session id, UID or address of the cloud is written to the log.

### Fixed
- A wrong password is reported as such. Home Assistant asks for the password again when the cloud
  refuses the login.
- A change that the cloud refuses shows an error.
- Cameras shared with the Aiwit account are found: the camera list comes from the cloud's REST API
  as well, and is read again every 10 minutes.
- Home Assistant no longer ends its own cloud session: work of an unloaded entry is cancelled, a
  stopped client never contacts the cloud again, and rejected requests share one new login, at
  most one every 2 minutes. A reconnect keeps a session that is still valid.
- The thumbnail directory was lost as soon as the options form was closed: the
  options were replaced by an empty set.
- Saving the options reloads the integration at most once.
- Every entity was refreshed twice a second for ever, even when nothing changed.
- A failed clip archive no longer writes the media key (`pk`) to disk, and its first
  characters are logged at debug level only. Existing `*.ts2.pk` and `*.error.txt` files
  in the archive folder may contain the key: you can delete them.

## [0.7.14]

### Fixed
- Hassfest: removed `requests` and `cryptography` from the manifest requirements
  (both are provided by Home Assistant itself).
- Hassfest: translation texts no longer contain `<...>` (read as HTML).

## [0.7.13]

### Fixed
- Hassfest validation: manifest keys sorted (`domain`, `name`, then alphabetical)
  and `CONFIG_SCHEMA` declared (`cv.config_entry_only_config_schema`).
- Added the `unknown` abort message used by the reconfiguration flow.

## [0.7.12]

### Changed
- The two vendor client keys (login signature key and socket login key) are no
  longer embedded in the integration. They are now entered in the setup form and
  stored in the config entry.
- Existing installations are asked for the keys once (reauth flow) after the update.

### Added
- `tools/extract_keys.py`: extracts both keys from the official app package
  (`.xapk`, `.apk` or `classes.dex`). Pure standard library.
- Keys can be changed later in *Configure*.

## [0.7.11]

### Changed
- Public release cleanup: removed host-specific paths, example device identifiers
  and personal references from documentation, examples and metadata.
  No functional change.

## [0.7.10]

### Added
- Service `aiwit.archive_event_clip` accepts optional **`require_mount`** again.
  When set (e.g. `/media/your_storage`), the service waits until that path is a
  directory before downloading/converting the clip (same `retries` /
  `retry_delay` as cloud list). Prevents archive failures when external media
  is still mounting after reboot.
- Documented in `services.yaml` for the UI service call form.

## [0.7.9]

### Added
- **Configurable thumbnail directory** (`thumbnail_path` in integration options).
  - Empty (default): keep previous behaviour — write under `<config>/www/aiwit`
    and expose `image_url` as `/local/aiwit/...`.
  - Absolute path (e.g. `/media/your_storage/aiwit/thumbnails`): write there;
    `image_path` in `aiwit_thumbnail_ready` is the absolute file path (usable
    with allowlisted notification services). `image_url` is then omitted.
- Options UI documents both credentials and the thumbnail path.

### Changed
- Options flow no longer re-validates cloud login when only the thumbnail
  path changed.

## [0.7.8]

### Added
- **Options flow**: username and password can now be changed after installation
  (Configure → integration options) without removing the config entry.
  Credentials remain stored in `entry.data` (same location as initial setup).
  The client UDID is preserved. Changing credentials triggers a reload of the
  integration so the live client picks up the new login.
- Password field is optional: leave it empty to keep the current password
  (no need to re-type if nothing changed). If neither login nor password
  changed, the form closes without reload.

## [0.7.7]

### Added
- Event `aiwit_thumbnail_ready` fired once the event's thumbnail is really available
  (`device_udid`, `event_type`, `timestamp`, `clip_name`, `image_path`, `image_url`).
  Thumbnails are also written to `<config>/www/aiwit/` (`*_last.jpg` + one file per clip).
- `switch.*_human_detection` (property `nn_label`, on/off).
- Service `aiwit.archive_event_clip`: new `retry_delay` field.
- A `<clip>.jpg` thumbnail is saved next to each archived `<clip>.mp4` (best effort).

### Changed
- `select.*_humanoid_detection` now has **3 levels** (Faible / Standard / Haut). The app's
  `nn_sens` is a 15..50 slider (not 0/1/5/10): <27 low accuracy, 27-38 standard, >=39 high.
  Written values: 20 / 33 / 45. "Désactivé" removed (use the new switch).
- Archive defaults: `retries` 3 -> 8, `retry_delay` 5 s -> 15 s (the cloud often publishes the
  clip 30-90 s after the event). Thumbnail retries 8 -> 16.
- Cloud REST calls re-login once when the session is rejected; non-zero `resultCode` is logged.
- Property writes check `resultCode` and update the entity immediately (optimistic).
- `aiwit.archive_event_clip` waits with `asyncio.sleep`: no executor thread is pinned while the cloud publishes the clip.
- Coalesced socket notifications no longer trigger extra thumbnail polling; `aiwit_thumbnail_ready` is fired once per (clip, event type).
- One lock per target clip: concurrent PIR events pointing at the same clip no longer race.

## [0.7.2]

- Sélection des clips/vignettes basée sur le timestamp de l’événement, pas uniquement sur le dernier clip cloud visible.
- Recherche avec fenêtre temporelle et nouvelles tentatives lorsque le cloud Aiwit publie le clip en retard.
- Contrôle secondaire des éventuels timestamps fournis dans les métadonnées cloud.
- La sélection commune est réutilisée par la vignette et l’archivage des clips.

## [0.7.1] - 2026-09-29

### Changed
- Clip archiving now matches a cloud `.ts2` to the timestamp of the triggering Aiwit event instead of blindly selecting the latest clip.
- RING and PIR events are independent: a motion event followed by a doorbell press can archive two distinct clips.
- Removed the per-device archive lock; duplicate socket notifications are still coalesced by event type, while distinct RING/PIR events are preserved.
- The archive directory is derived from the clip filename (`YYYYMMDDHHMMSS.ts2`), so delayed processing still stores the MP4 under the clip's actual `YYYYMMDD` directory.
- Removed the `aiwit.purge_clips` service. Retention and purge policy are intentionally left to Home Assistant automations.

### Fixed
- Repeated processing of the same clip is avoided when its target MP4 already exists.
- No host-specific storage path or retention period is embedded in the integration.

### Documentation
- Updated README and service documentation for the separate archive and purge automations.
- Bumped integration version to `0.7.1`.

## [0.7.0] - 2026-09-29

### Added
- Initial automatic cloud clip archiving through the `aiwit.archive_event_clip` Home Assistant service.
- `aiwit_event` Home Assistant events for RING and PIR notifications.
- Bundled `aiwit_ts2_decode.py` support for `.ts2` to MP4 conversion.

## [0.6.0]

Previous release.
