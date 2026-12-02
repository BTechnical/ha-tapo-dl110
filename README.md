# Tapo DL-Series Home Assistant Integration

Custom Home Assistant integration for TP-Link Tapo DL-series locks.

## Features

- Adds supported DL-series locks as Home Assistant `lock` entities
- Adds a battery `sensor` entity for battery percentage
- Supports lock and unlock actions
- Polls lock status and battery information
- Config flow setup from Home Assistant UI

## Installation (HACS Custom Repository)

1. Push this repository to GitHub.
2. Create a release tag (for example `v0.1.0`).
3. In Home Assistant, open HACS.
4. Go to **HACS -> Menu -> Custom repositories**.
5. Add your repository URL and choose **Integration** as category.
6. Install **Tapo DL-Series** from HACS.
7. Restart Home Assistant.

## Manual Installation

1. Copy `custom_components/tapo_dl100` to your Home Assistant config directory under `custom_components`.
2. Restart Home Assistant.
3. Go to **Settings -> Devices & Services -> Add Integration**.
4. Search for **Tapo DL100** (integration domain is `tapo_dl100` for compatibility).
5. Enter:
   - lock name
   - lock local IP
   - TP-Link cloud username
   - TP-Link cloud password

## Notes

- If your TP-Link account has multiple DL-series locks, the integration `name` must match the lock alias in the Tapo app exactly. If it does not match, the error only says how many locks the account has; enable debug logging for `custom_components.tapo_dl100` to list their names.
- `lock_status` mapping:
  - `0` = locked
  - `1` = unlocked

## Entities and states

- One device per lock (TP-Link, model, firmware, hardware version, MAC, cloud device id as serial), holding:
  - the lock entity, named after the device
  - a battery sensor (diagnostic)
- The lock shows **jammed** when the lock reports `lock_status` 3 (jammed while unlocking) or 4 (jammed while locking).
- After Home Assistant unlocks the door, it checks the lock every 5 s for up to 60 s, so the lock's auto-relock shows up in seconds instead of at the next poll. Unlocks from the keypad, key or Tapo app are still only seen at the normal poll interval.

Not available: who unlocked it (keypad user, key, app), the lock's event history, keypad codes and lock settings. The integration only reads lock state and battery.

## Security

- **TLS is always verified.** The TP-Link cloud login (which carries your account password) uses the normal public certificate checks. The control-key request goes to a host signed by TP-Link's private CA (`tp-link-CA`), so that root is bundled as `custom_components/tapo_dl100/tplink_ca.pem` and pinned; its SHA-256 fingerprint (`8B:54:F0:36:...:FD:EC:19`, see `TPLINK_CA_SHA256` in `api.py`) is checked every time it is loaded. Check it yourself with `openssl x509 -in tplink_ca.pem -noout -fingerprint -sha256`.
- **The lock's replies are authenticated.** The local link to the lock is plain HTTP (the lock's own protocol), so every reply's MAC is verified and a tampered reply is rejected.
- **Secrets stay out of logs and attributes.** Errors show an error code, the exception type and the host, never cloud payloads, tokens or URLs.
- **Wrong credentials stop polling.** A rejected login starts Home Assistant's re-authentication flow instead of retrying, which could lock your TP-Link account.
- **`tapo_dl100.probe_methods` is admin-only** and limited to a list of read-only methods (it cannot operate the lock or read its user list).
- **Diagnostics are redacted.** Download them from the device page (**Download diagnostics**). The account name and password, lock name, IP, device and terminal ids, MAC, Wi-Fi name, location and region are left out. The lock's reply is filtered with an allow list, so new firmware fields stay out until reviewed.
- **Credentials** are stored in Home Assistant's config entry storage (`.storage/core.config_entries`), unencrypted, like every integration that needs a password. Use a TP-Link account dedicated to the lock if you can.
- Unlocking has no PIN of its own. If you expose the lock to a voice assistant, require a PIN there.

## Testing

Three levels, from no hardware to the real thing. All read credentials from a `.env` in the repo or its parent folder:

```
TAPO_USERNAME=you@example.com
TAPO_PASSWORD=...
TAPO_LOCK_IP=192.168.1.50
TAPO_LOCK_NAME=Front Door   # optional, must match the Tapo app name if the account has several locks
```

1. **Offline**, no lock or cloud needed: `scripts/test.sh`. Runs the status mapping, the relock watch, and `api.py` against an in-memory fake lock that checks every handshake step, plus the jam cases and the TLS rule (login verified, only control-key unverified).
2. **Real lock, no Home Assistant**: `scripts/live.sh info | lock | unlock | watch`. `unlock` unlocks the door and then runs the same relock watch Home Assistant uses, printing each poll.
3. **Real lock in a throwaway Home Assistant**: `dev/up.sh` starts HA in Docker on http://127.0.0.1:8123 (loopback only; user `dev`, random password saved in `dev/config/.dev_password`) with this integration mounted and the lock already added. It can operate your real lock, so don't expose that port. `dev/down.sh` removes it. Code changes need a container restart (`docker restart tapo-dl100-dev-ha`).

Needs `uv` and Docker. The jammed state cannot be produced on a real lock on demand, so it is covered by level 1 only.

## Credits

- This integration is based on reverse-engineering and protocol work from Ted Holtz's Homebridge project: [tedholtz/homebridge-tapo-dl100](https://github.com/tedholtz/homebridge-tapo-dl100).