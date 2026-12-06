# GNOME Keyring Doctor (`gnome-keyring-doctor`)

Diagnose and fix **GNOME Keyring `SystemPrompter` prompt deadlocks**, **duplicate keyrings (`Default_Keyring` + `Login`)**, and **Chrome / Brave / Chromium startup lockups** on Linux (Arch, EndeavourOS, Fedora, Ubuntu, GNOME 46–51+).

## Why Browsers Stop Loading Pages After a Reboot

On Linux systems using **GDM auto-login** (`AutomaticLoginEnable=True`) or a passworded keyring that PAM did not unlock at login:

1. **Chromium `os_crypt` Deadlock:** Chrome, Brave, Vivaldi, Discord, and Electron apps call `org.freedesktop.secrets` (`libsecret`) at startup to fetch `Chrome Safe Storage` / `Brave Safe Storage` before initializing their cookie store and network service. If the default keyring is locked, **new tabs hang indefinitely** and websites fail to load.
2. **Stuck `SystemPrompter` Queue (`/org/freedesktop/secrets/prompt/u1`):** Autostarted Chromium/Electron apps race `gnome-shell` at login before the shell prompt handler is ready, leaving stuck prompt objects (`u1`, `u2`, `u4`, ...) in `org.freedesktop.secrets`. Every subsequent unlock attempt silently queues behind the dead prompt and **no password dialog ever appears**.
3. **Duplicate Keyrings (`Default_Keyring` vs `Login`):** Some desktop setups end up with two persistent keyrings — `Login` (often blank-passworded and auto-unlocked) and `Default_Keyring` (password-protected and set as `default`). Browser keys end up in `Default_Keyring` while CLI tools (like `gh`) use `Login`.
4. **Lost Chrome Tabs After a Locked Reboot:** Launching Chrome while the keyring is locked writes an empty `Session_*` file. Chrome only keeps the two newest `Session_*` files, so restarting Chrome a second time rotates out your intact pre-reboot tabs unless you back up `Sessions/` first.
5. **Conflicting `--ozone-platform` Flags on GNOME Wayland:** Having `--ozone-platform=wayland` in `~/.config/chrome-flags.conf` while `~/.local/share/applications/google-chrome.desktop` or `~/.config/autostart/google-chrome.desktop` passes `--ozone-platform=x11` causes the `.desktop` argument to override `chrome-flags.conf`, forcing Chrome onto XWayland (leading to tab-click/input glitches and GPU mailbox errors).

## Emergency One-Line Commands

Run any of these directly in a terminal (each is a single executable line):

- **Check if the keyring is locked or prompts are jammed:**
  ```bash
  busctl --user get-property org.freedesktop.secrets /org/freedesktop/secrets/aliases/default org.freedesktop.Secret.Collection Locked && busctl --user tree org.freedesktop.secrets
  ```
- **Check which ozone platform (`wayland` vs `x11`) Chrome/Brave GPU processes are actually using:**
  ```bash
  ps -eo pid,args | grep -E 'chrome|brave' | grep 'type=gpu-process'
  ```
- **Unjam stuck prompts and force the GNOME unlock dialog to appear:**
  ```bash
  for p in $(busctl --user tree --list org.freedesktop.secrets | grep '/org/freedesktop/secrets/prompt/'); do busctl --user call org.freedesktop.secrets "$p" org.freedesktop.Secret.Prompt Dismiss 2>/dev/null || true; done; pkill -f "gnome-keyring-daemon --unlock" || true; systemctl --user restart gnome-keyring-daemon.service; python3 -c 'import gi; gi.require_version("Secret", "1"); from gi.repository import Secret; svc = Secret.Service.get_sync(Secret.ServiceFlags.NONE); col = Secret.Collection.for_alias_sync(svc, "default", Secret.CollectionFlags.NONE); col and col.get_locked() and svc.unlock_sync([col])'
  ```
- **Back up Chrome `Sessions/` before a second restart overwrites your pre-reboot tabs:**
  ```bash
  for d in ~/.config/google-chrome/*/Sessions; do [ -d "$d" ] && cp -a "$d" "${d}.bak-$(date +%Y%m%d-%H%M%S)"; done
  ```
- **Quickly test whether Chromium networking works without `libsecret`:**
  ```bash
  google-chrome-stable --password-store=basic --headless=new --dump-dom https://example.com
  ```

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
# 1. Full diagnostic report (collections, default alias, stuck prompts, GDM auto-login, autostart delays, Chrome flags)
gnome-keyring-doctor status

# 2. Dismiss jammed D-Bus prompts, restart gnome-keyring-daemon.service, and open a clean unlock prompt
gnome-keyring-doctor unjam

# 3. Preview consolidating a duplicate keyring (e.g. Default_Keyring) into Login (dry-run by default)
gnome-keyring-doctor consolidate

# 4. Execute consolidation (creates ~/.local/share/keyrings.bak-*, preserves exact xdg:schema and newer tokens, updates default alias)
gnome-keyring-doctor consolidate --apply --remove-source --restart-daemon

# 5. Add X-GNOME-Autostart-Delay=10 to Chromium/Electron autostart .desktop files so they don't race gnome-shell
gnome-keyring-doctor delay-autostart --apply

# 6. Back up Chrome/Chromium/Brave/Vivaldi Sessions/ directories and inspect Session_* sizes
gnome-keyring-doctor backup-sessions

# 7. Preview and strip conflicting --ozone-platform=x11 overrides from user .desktop / autostart launchers
gnome-keyring-doctor fix-chrome-desktop
gnome-keyring-doctor fix-chrome-desktop --apply
```

## How `consolidate` Protects Your Secrets

- **Zero secret printing:** Only item labels, attributes, and timestamps are ever printed.
- **Timestamp conflict guard:** If both `Login` and `Default_Keyring` contain an item with identical attributes (for example, an OAuth token actively refreshed by a CLI tool in `Login`), `consolidate` keeps the newer item unless `--force-overwrite` is passed.
- **Exact `xdg:schema` preservation:** Recreates `chrome_libsecret_os_crypt_password_v2`, `_chrome_dummy_schema_for_unlocking`, and `org.freedesktop.portal.Secret` items with their exact schema and attributes, verifying each item immediately after creation before updating the `default` alias.

## License

GPL-3.0-or-later — [labs.yuup.com](https://yuup.com/labs)
