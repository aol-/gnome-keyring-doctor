# GNOME Keyring Doctor (`gnome-keyring-doctor`)

Diagnose and fix **GNOME Keyring `SystemPrompter` prompt deadlocks**, **duplicate keyrings (`Default_Keyring` + `Login`)**, **systemd user environment & `xdg-desktop-portal` keyring drift**, and **Chrome / Brave / Chromium startup lockups** on Linux (Arch, EndeavourOS, Fedora, Ubuntu, GNOME 46–51+).

## What's New in `v1.2.0`

- **Structured JSON Health Report (`--json` / `status --json`):** Machine-readable diagnostics covering `org.freedesktop.secrets` collections, keyring file SHA-256 digests, stuck D-Bus prompts, GDM auto-login, systemd user environment variables, `xdg-desktop-portal` Secret backend readiness, autostart delays, and browser `.desktop` conflicts — degrading cleanly even when the Secret Service daemon is down.
- **Systemd User Environment & `xdg-desktop-portal` Keyring Checks:** Audits `DBUS_SESSION_BUS_ADDRESS` and `SSH_AUTH_SOCK` across both the active shell and `systemctl --user show-environment` (verifying socket paths exist on disk and match), and checks `xdg-desktop-portal.service`, `xdg-desktop-portal-gnome.service`, `gnome-keyring-daemon.service`, D-Bus `org.freedesktop.impl.portal.Secret` availability, and `portals.conf` overrides.
- **SHA-256 Backup Verification Before Repairs:** Every repair (`consolidate --apply`, `fix-chrome-desktop --apply`, `delay-autostart --apply`, `backup-sessions`) creates an integrity-verified backup (`BACKUP_MANIFEST.sha256.json` for directories, per-file SHA-256 + byte-size verification for `.desktop` files) and writes modified files atomically — aborting immediately before touching live keyrings or deleting source `.keyring` files if any checksum mismatches.

## Why Browsers Stop Loading Pages After a Reboot

On Linux systems using **GDM auto-login** (`AutomaticLoginEnable=True`) or a passworded keyring that PAM did not unlock at login:

1. **Chromium `os_crypt` Deadlock:** Chrome, Brave, Vivaldi, Discord, and Electron apps call `org.freedesktop.secrets` (`libsecret`) at startup to fetch `Chrome Safe Storage` / `Brave Safe Storage` before initializing their cookie store and network service. If the default keyring is locked, **new tabs hang indefinitely** and websites fail to load.
2. **Stuck `SystemPrompter` Queue (`/org/freedesktop/secrets/prompt/u1`):** Autostarted Chromium/Electron apps race `gnome-shell` at login before the shell prompt handler is ready, leaving stuck prompt objects (`u1`, `u2`, `u4`, ...) in `org.freedesktop.secrets`. Every subsequent unlock attempt silently queues behind the dead prompt and **no password dialog ever appears**.
3. **Duplicate Keyrings (`Default_Keyring` vs `Login`):** Some desktop setups end up with two persistent keyrings — `Login` (often blank-passworded and auto-unlocked) and `Default_Keyring` (password-protected and set as `default`). Browser keys end up in `Default_Keyring` while CLI tools (like `gh`) use `Login`.
4. **Systemd / Portal Environment Drift:** Missing or mismatched `DBUS_SESSION_BUS_ADDRESS` or `SSH_AUTH_SOCK` in `systemctl --user show-environment`, or an inactive `xdg-desktop-portal` / `org.freedesktop.impl.portal.Secret` backend, prevents sandboxed apps and systemd user services from reaching the unlocked keyring.
5. **Lost Chrome Tabs After a Locked Reboot:** Launching Chrome while the keyring is locked writes an empty `Session_*` file. Chrome only keeps the two newest `Session_*` files, so restarting Chrome a second time rotates out your intact pre-reboot tabs unless you back up `Sessions/` first.
6. **Conflicting `--ozone-platform` Flags on GNOME Wayland:** Having `--ozone-platform=wayland` in `~/.config/chrome-flags.conf` while `~/.local/share/applications/google-chrome.desktop` or `~/.config/autostart/google-chrome.desktop` passes `--ozone-platform=x11` causes the `.desktop` argument to override `chrome-flags.conf`, forcing Chrome onto XWayland.

## Install `gnome-keyring-doctor`

### Prerequisites
- Python 3
- PyGObject + `libsecret` GObject introspection bindings:
  - **Arch / EndeavourOS:** `sudo pacman -S python-gobject libsecret`
  - **Debian / Ubuntu:** `sudo apt install python3-gi gir1.2-secret-1`
  - **Fedora:** `sudo dnf install python3-gobject libsecret`

### Install
```bash
install -Dm755 gnome-keyring-doctor ~/.local/bin/gnome-keyring-doctor
```

## Usage

```bash
# 1. Full diagnostic report (human-readable or structured JSON)
gnome-keyring-doctor status
gnome-keyring-doctor status --json
gnome-keyring-doctor --json

# 2. Dismiss jammed D-Bus prompts, restart gnome-keyring-daemon.service, and open a clean unlock prompt
gnome-keyring-doctor unjam

# 3. Preview consolidating a duplicate keyring (e.g. Default_Keyring) into Login (dry-run by default)
gnome-keyring-doctor consolidate

# 4. Execute consolidation (creates SHA-256 verified ~/.local/share/keyrings.bak-*, preserves exact xdg:schema and newer tokens, updates default alias)
gnome-keyring-doctor consolidate --apply --remove-source --restart-daemon

# 5. Add X-GNOME-Autostart-Delay=10 to Chromium/Electron autostart .desktop files (with SHA-256 verified backups)
gnome-keyring-doctor delay-autostart --apply

# 6. Back up Chrome/Chromium/Brave/Vivaldi Sessions/ directories with SHA-256 verification
gnome-keyring-doctor backup-sessions

# 7. Preview and strip conflicting --ozone-platform=x11 overrides from user .desktop / autostart launchers
gnome-keyring-doctor fix-chrome-desktop
gnome-keyring-doctor fix-chrome-desktop --apply
```

## Testing

Run the isolated `/tmp` unit & mocked-fixture test suite (never touches live user keyrings, systemd services, or `~/.config`):

```bash
python3 -m unittest discover -s tests -v
```

## How `consolidate` Protects Your Secrets

- **Zero secret printing:** Only item labels, attributes, and timestamps are ever printed (and `--json` never includes secret payloads).
- **SHA-256 backup verification:** Computes and verifies SHA-256 checksums for every file in `~/.local/share/keyrings` into `BACKUP_MANIFEST.sha256.json` (`0700` permissions) before modifying any collection, and re-verifies the manifest prior to deleting any source `.keyring` file.
- **Timestamp conflict guard:** Keeps the newer item when both collections have identical attributes unless `--force-overwrite` is passed.
- **Exact `xdg:schema` preservation:** Recreates `chrome_libsecret_os_crypt_password_v2`, `_chrome_dummy_schema_for_unlocking`, and `org.freedesktop.portal.Secret` items with their exact schema and attributes, verifying each item immediately after creation.

## License

GPL-3.0-or-later — [labs.yuup.com](https://yuup.com/labs)
