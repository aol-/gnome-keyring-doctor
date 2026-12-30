#!/usr/bin/env python3
"""Isolated unit & mock integration tests for gnome-keyring-doctor.

Runs strictly in /tmp with mocked HOME, mocked Secret.Service objects, and
mocked subprocess outputs — never accesses live keyrings, live systemd user
units, or ~/.config.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "gnome-keyring-doctor"


def _load_module():
    loader = importlib.machinery.SourceFileLoader("gnome_keyring_doctor_mod", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader("gnome_keyring_doctor_mod", loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


GKD = _load_module()


class FakeSecretValue:
    def __init__(self, raw: bytes):
        self._raw = raw

    def get(self):
        return self._raw


class FakeItem:
    def __init__(self, label, attrs, secret_bytes, modified=100, path="/org/freedesktop/secrets/collection/x/1"):
        self._label = label
        self._attrs = dict(attrs)
        self._secret = FakeSecretValue(secret_bytes)
        self._modified = modified
        self._path = path
        self.deleted = False

    def get_label(self):
        return self._label

    def get_attributes(self):
        return dict(self._attrs)

    def get_modified(self):
        return self._modified

    def get_object_path(self):
        return self._path

    def load_secret_sync(self, _cancellable):
        return True

    def get_secret(self):
        return self._secret

    def delete_sync(self, _cancellable):
        self.deleted = True
        return True


class FakeCollection:
    def __init__(self, path, label, locked=False, items=None):
        self._path = path
        self._label = label
        self._locked = locked
        self._items = list(items or [])

    def get_object_path(self):
        return self._path

    def get_label(self):
        return self._label

    def get_locked(self):
        return self._locked

    def get_items(self):
        return [i for i in self._items if not i.deleted]


class FakeService:
    def __init__(self, collections, aliases=None):
        self._collections = list(collections)
        self._aliases = dict(aliases or {})

    def get_collections(self):
        return list(self._collections)

    def set_alias_sync(self, alias, col, _cancellable):
        self._aliases[alias] = col
        return True


class FakeSecretModule:
    class ServiceFlags:
        LOAD_COLLECTIONS = 1

    class CollectionFlags:
        NONE = 0

    class SchemaFlags:
        NONE = 0

    class SchemaAttributeType:
        STRING = 0

    class ItemCreateFlags:
        REPLACE = 1

    class Schema:
        @staticmethod
        def new(name, flags, cols):
            return {"name": name, "cols": dict(cols)}

    class Collection:
        @staticmethod
        def for_alias_sync(svc, alias, _flags, _cancellable):
            return svc._aliases.get(alias)

    class Item:
        @staticmethod
        def create_sync(target_col, schema, clean_attrs, label, secret_val, _flags, _cancellable):
            full_attrs = dict(clean_attrs)
            full_attrs["xdg:schema"] = schema["name"]
            item = FakeItem(label, full_attrs, secret_val.get(), modified=999)
            target_col._items.append(item)
            return item


class TestPureHelpers(unittest.TestCase):
    def test_decode_dbus_slug_and_chromium_hints(self):
        self.assertEqual(GKD.decode_dbus_slug("Default_5fKeyring"), "Default_Keyring")
        self.assertEqual(GKD.decode_dbus_slug("login"), "login")
        self.assertTrue(GKD.is_chromium_electron_desktop(Path("discord.desktop"), "Exec=discord"))
        self.assertFalse(GKD.is_chromium_electron_desktop(Path("backup.desktop"), "Exec=/usr/bin/rsync"))

    def test_insert_autostart_delay(self):
        sample = "[Desktop Entry]\nName=Chrome\nExec=google-chrome\n\n[Desktop Action New]\nExec=google-chrome\n"
        updated = GKD.insert_autostart_delay(sample, 10)
        self.assertIn("Exec=google-chrome\nX-GNOME-Autostart-Delay=10\n\n[Desktop Action New]", updated)
        updated2 = GKD.insert_autostart_delay(updated, 15)
        self.assertIn("X-GNOME-Autostart-Delay=15\n", updated2)
        self.assertNotIn("X-GNOME-Autostart-Delay=10", updated2)

    def test_rewrite_exec_ozone_and_transform_desktop(self):
        self.assertEqual(
            GKD.rewrite_exec_ozone("Exec=/usr/bin/google-chrome --ozone-platform=x11 %U\n", "strip"),
            "Exec=/usr/bin/google-chrome %U\n",
        )
        self.assertEqual(
            GKD.rewrite_exec_ozone("Exec=/usr/bin/google-chrome --ozone-platform x11 %U\n", "wayland"),
            "Exec=/usr/bin/google-chrome --ozone-platform=wayland %U\n",
        )
        broken = (
            "[Desktop Entry]\n"
            "Name=Google Chrome\n"
            "Exec=/usr/bin/google-chrome --ozone-platform=x11 %U\n"
            "Actions=new-window;\n"
            "[Desktop Action new-window]\n"
            "Exec=/usr/bin/google-chrome --ozone-platform=x11\n"
            "MimeType=text/html;\n"
        )
        fixed, changes = GKD.transform_desktop_file(broken, "strip")
        self.assertEqual(len(changes), 3)
        self.assertIn("MimeType=text/html;\nActions=new-window;", fixed)
        self.assertNotIn("--ozone-platform=x11", fixed)


class TestIsolatedKeyringDoctor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(prefix="gkd-test-")
        self.home = Path(self.tmpdir.name) / "home"
        self.home.mkdir(parents=True)
        self.kdir = self.home / ".local" / "share" / "keyrings"
        self.kdir.mkdir(parents=True)
        self.dbus_sock = Path(self.tmpdir.name) / "bus"
        self.dbus_sock.write_text("", encoding="utf-8")
        self.ssh_sock = Path(self.tmpdir.name) / "ssh.sock"
        self.ssh_sock.write_text("", encoding="utf-8")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _mock_healthy_run_cmd(self, cmd, check=False, timeout=5.0):
        dbus_addr = f"unix:path={self.dbus_sock}"
        if cmd[:3] == ["systemctl", "--user", "show-environment"]:
            return subprocess.CompletedProcess(
                cmd, 0, f"DBUS_SESSION_BUS_ADDRESS={dbus_addr}\nSSH_AUTH_SOCK={self.ssh_sock}\n", ""
            )
        if cmd[:3] == ["systemctl", "--user", "is-active"]:
            return subprocess.CompletedProcess(cmd, 0, "active\n", "")
        if cmd[:3] == ["busctl", "--user", "tree"]:
            return subprocess.CompletedProcess(cmd, 0, "/org/freedesktop/secrets/collection/login\n", "")
        if cmd[:3] == ["busctl", "--user", "list"]:
            return subprocess.CompletedProcess(
                cmd, 0, "org.freedesktop.portal.Desktop 100\norg.freedesktop.secrets 101\n", ""
            )
        if cmd[:3] == ["busctl", "--user", "call"]:
            return subprocess.CompletedProcess(cmd, 0, 'as 1 "org.freedesktop.impl.portal.Secret"\n', "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def test_systemd_user_env_healthy_vs_unhealthy(self):
        env_ok = {
            "HOME": str(self.home),
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.dbus_sock}",
            "SSH_AUTH_SOCK": str(self.ssh_sock),
        }
        with (
            mock.patch.dict(os.environ, env_ok, clear=True),
            mock.patch.object(GKD, "run_cmd", side_effect=self._mock_healthy_run_cmd),
            mock.patch.object(GKD, "_inspect_portal_secret_configs", return_value=[]),
        ):
            res = GKD.inspect_systemd_user_env()
            self.assertTrue(res["systemd_user_available"])
            self.assertEqual(res["issues"], [])
            self.assertTrue(res["dbus_session_bus_address"]["matches"])
            self.assertTrue(res["dbus_session_bus_address"]["socket_exists"])
            self.assertTrue(res["ssh_auth_sock"]["socket_exists"])
            self.assertTrue(res["xdg_desktop_portal"]["secret_portal_available"])

        # Unhealthy: stale SSH socket, mismatched DBUS, inactive portal, disabled portals.conf
        def broken_run_cmd(cmd, check=False, timeout=5.0):
            if cmd[:3] == ["systemctl", "--user", "show-environment"]:
                return subprocess.CompletedProcess(cmd, 0, "DBUS_SESSION_BUS_ADDRESS=unix:path=/tmp/other\n", "")
            if cmd[:3] == ["systemctl", "--user", "is-active"]:
                return subprocess.CompletedProcess(cmd, 3, "inactive\n", "")
            if cmd[:3] == ["busctl", "--user", "list"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["busctl", "--user", "call"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        env_bad = {
            "HOME": str(self.home),
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.dbus_sock}",
            "SSH_AUTH_SOCK": str(self.tmpdir.name) + "/missing-ssh.sock",
        }
        with (
            mock.patch.dict(os.environ, env_bad, clear=True),
            mock.patch.object(GKD, "run_cmd", side_effect=broken_run_cmd),
            mock.patch.object(
                GKD,
                "_inspect_portal_secret_configs",
                return_value=[{"path": "/tmp/portals.conf", "secret": "none", "default": "gnome"}],
            ),
        ):
            res = GKD.inspect_systemd_user_env()
            joined = "\n".join(res["issues"])
            self.assertIn("DBUS_SESSION_BUS_ADDRESS mismatch", joined)
            self.assertIn("missing/stale socket", joined)
            self.assertIn("xdg-desktop-portal.service is inactive", joined)
            self.assertIn("Secret=none", joined)

    def test_status_json_healthy_and_degraded(self):
        (self.kdir / "login.keyring").write_bytes(b"keyring-data-v1")
        (self.kdir / "default").write_text("login\n", encoding="utf-8")

        login_col = FakeCollection("/org/freedesktop/secrets/collection/login", "Login", locked=False, items=[])
        svc = FakeService([login_col], aliases={"default": login_col})

        env_ok = {
            "HOME": str(self.home),
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.dbus_sock}",
            "SSH_AUTH_SOCK": str(self.ssh_sock),
        }
        with (
            mock.patch.dict(os.environ, env_ok, clear=True),
            mock.patch.object(GKD, "load_secret_module", return_value=FakeSecretModule),
            mock.patch.object(GKD, "get_secret_service", return_value=svc),
            mock.patch.object(GKD, "check_gdm_autologin", return_value=None),
            mock.patch.object(GKD, "_inspect_portal_secret_configs", return_value=[]),
            mock.patch.object(GKD, "run_cmd", side_effect=self._mock_healthy_run_cmd),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = GKD.main(["--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertEqual(data["version"], "1.2.0")
            self.assertTrue(data["healthy"], data)
            self.assertEqual(data["severity"], "ok")
            self.assertEqual(len(data["keyring_files"]["files"]), 1)
            self.assertEqual(len(data["keyring_files"]["files"][0]["sha256"]), 64)

        # Degraded: Secret service raises error -> still emits valid JSON cleanly!
        with (
            mock.patch.dict(os.environ, env_ok, clear=True),
            mock.patch.object(GKD, "load_secret_module", side_effect=RuntimeError("no libsecret")),
            mock.patch.object(GKD, "check_gdm_autologin", return_value=None),
            mock.patch.object(GKD, "_inspect_portal_secret_configs", return_value=[]),
            mock.patch.object(GKD, "run_cmd", side_effect=self._mock_healthy_run_cmd),
        ):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = GKD.main(["status", "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertFalse(data["healthy"])
            self.assertEqual(data["severity"], "error")
            self.assertFalse(data["secret_service"]["available"])
            self.assertIn("no libsecret", data["secret_service"]["error"])

    def test_sha256_backup_verification_and_tamper_detection(self):
        (self.kdir / "login.keyring").write_bytes(b"login-bytes-12345")
        (self.kdir / "Default_Keyring.keyring").write_bytes(b"default-bytes-67890")
        dst = Path(self.tmpdir.name) / "keyrings.bak"

        manifest = GKD.create_verified_dir_backup(self.kdir, dst, restrict_mode=0o700)
        self.assertEqual(manifest["file_count"], 2)
        self.assertEqual(stat.S_IMODE(dst.stat().st_mode), 0o700)
        self.assertTrue((dst / GKD.BACKUP_MANIFEST_NAME).is_file())

        # Re-verification succeeds on untampered backup
        verified = GKD.verify_backup_manifest(dst)
        self.assertEqual(verified["file_count"], 2)

        # Single-byte tamper causes SHA-256 verification failure
        (dst / "login.keyring").write_bytes(b"login-bytes-1234X")
        with self.assertRaises(GKD.BackupVerificationError):
            GKD.verify_backup_manifest(dst)

    def test_backup_manifest_rejects_traversal_malformed_and_handles_dangling_symlinks(self):
        # Dangling symlink in source directory must not crash create_verified_dir_backup
        (self.kdir / "login.keyring").write_bytes(b"login-bytes")
        (self.kdir / "dangling.link").symlink_to("/nonexistent/target/path")
        dst = Path(self.tmpdir.name) / "keyrings-symlink.bak"
        manifest = GKD.create_verified_dir_backup(self.kdir, dst, restrict_mode=0o700)
        self.assertEqual(manifest["file_count"], 1)
        self.assertTrue((dst / "dangling.link").is_symlink())
        GKD.verify_backup_manifest(dst)

        # Path traversal entry ("../outside.txt") MUST be rejected
        outside = Path(self.tmpdir.name) / "outside.txt"
        outside.write_bytes(b"outside-secret")
        outside_hash = GKD.compute_file_sha256(outside)
        mpath = dst / GKD.BACKUP_MANIFEST_NAME
        trav = {
            "schema_version": 1,
            "files": {"../outside.txt": {"size": outside.stat().st_size, "sha256": outside_hash}},
        }
        mpath.write_text(json.dumps(trav), encoding="utf-8")
        with self.assertRaises(GKD.BackupVerificationError):
            GKD.verify_backup_manifest(dst)

        # Non-dict manifest file entry raises BackupVerificationError (never AttributeError)
        mpath.write_text(json.dumps({"schema_version": 1, "files": {"login.keyring": "bad"}}), encoding="utf-8")
        with self.assertRaises(GKD.BackupVerificationError):
            GKD.verify_backup_manifest(dst)

    def test_missing_secret_portal_impl_not_masked_by_host_secret_service(self):
        def missing_portal_impl(cmd, check=False, timeout=5.0):
            if cmd[:3] == ["systemctl", "--user", "show-environment"]:
                return subprocess.CompletedProcess(
                    cmd, 0, f"DBUS_SESSION_BUS_ADDRESS=unix:path={self.dbus_sock}\nSSH_AUTH_SOCK={self.ssh_sock}\n", ""
                )
            if cmd[:3] == ["systemctl", "--user", "is-active"]:
                return subprocess.CompletedProcess(cmd, 0, "active\n", "")
            if cmd[:3] == ["busctl", "--user", "list"]:
                return subprocess.CompletedProcess(
                    cmd, 0, "org.freedesktop.portal.Desktop 100\norg.freedesktop.secrets 101\n", ""
                )
            if cmd[:3] == ["busctl", "--user", "call"]:
                return subprocess.CompletedProcess(cmd, 0, 'as 1 "org.freedesktop.secrets"\n', "")
            return subprocess.CompletedProcess(cmd, 0, "", "")

        env_ok = {
            "HOME": str(self.home),
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.dbus_sock}",
            "SSH_AUTH_SOCK": str(self.ssh_sock),
        }
        with (
            mock.patch.dict(os.environ, env_ok, clear=True),
            mock.patch.object(GKD, "run_cmd", side_effect=missing_portal_impl),
            mock.patch.object(GKD, "_inspect_portal_secret_configs", return_value=[]),
        ):
            res = GKD.inspect_systemd_user_env()
            self.assertFalse(res["xdg_desktop_portal"]["secret_portal_impl_available"])
            self.assertTrue(res["xdg_desktop_portal"]["secret_service_available"])
            self.assertTrue(any("org.freedesktop.impl.portal.Secret" in i for i in res["issues"]))

    def test_consolidate_aborts_on_backup_verification_failure(self):
        src_file = self.kdir / "Default_Keyring.keyring"
        src_file.write_bytes(b"secret-keyring-blob")
        item_src = FakeItem(
            "Chrome Safe Storage",
            {"xdg:schema": "chrome_libsecret_os_crypt_password_v2", "application": "chrome"},
            b"supersecret",
            modified=200,
        )
        login_col = FakeCollection("/org/freedesktop/secrets/collection/login", "Login", locked=False, items=[])
        dup_col = FakeCollection("/org/freedesktop/secrets/collection/Default_5fKeyring", "Default_Keyring", locked=False, items=[item_src])
        svc = FakeService([login_col, dup_col], aliases={"default": dup_col})

        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(GKD, "load_secret_module", return_value=FakeSecretModule),
            mock.patch.object(GKD, "get_secret_service", return_value=svc),
            mock.patch.object(GKD, "backup_keyrings_dir", side_effect=GKD.BackupVerificationError("hash mismatch")),
        ):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = GKD.main(["consolidate", "--apply", "--remove-source"])
            self.assertEqual(rc, 1)
            self.assertIn("SHA-256 backup verification failed", err.getvalue())
            # Crucial invariant: zero items mutated, alias unchanged, source file untouched!
            self.assertEqual(len(login_col.get_items()), 0)
            self.assertIs(svc._aliases["default"], dup_col)
            self.assertTrue(src_file.is_file())

    def test_consolidate_apply_verifies_backup_and_migrates_safely(self):
        src_file = self.kdir / "Default_Keyring.keyring"
        src_file.write_bytes(b"default-keyring-blob")
        (self.kdir / "login.keyring").write_bytes(b"login-keyring-blob")

        item_new = FakeItem(
            "Chrome Safe Storage",
            {"xdg:schema": "chrome_libsecret_os_crypt_password_v2", "application": "chrome"},
            b"chrome-key",
            modified=200,
        )
        item_older = FakeItem(
            "GitHub CLI",
            {"xdg:schema": "org.freedesktop.Secret.Generic", "service": "gh"},
            b"old-token",
            modified=100,
        )
        item_newer_in_login = FakeItem(
            "GitHub CLI",
            {"xdg:schema": "org.freedesktop.Secret.Generic", "service": "gh"},
            b"fresh-token",
            modified=300,
        )
        stale_unlock = FakeItem(
            "Unlock password for Default_Keyring",
            {"keyring": "local/Default_Keyring.keyring"},
            b"pw",
            modified=50,
        )

        login_col = FakeCollection(
            "/org/freedesktop/secrets/collection/login",
            "Login",
            locked=False,
            items=[item_newer_in_login, stale_unlock],
        )
        dup_col = FakeCollection(
            "/org/freedesktop/secrets/collection/Default_5fKeyring",
            "Default_Keyring",
            locked=False,
            items=[item_new, item_older],
        )
        svc = FakeService([login_col, dup_col], aliases={"default": dup_col})

        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(GKD, "load_secret_module", return_value=FakeSecretModule),
            mock.patch.object(GKD, "get_secret_service", return_value=svc),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                rc = GKD.main(["consolidate", "--apply", "--remove-source"])
            self.assertEqual(rc, 0, out.getvalue())
            # Zero secret payload ever leaked to stdout
            self.assertNotIn("chrome-key", out.getvalue())
            self.assertNotIn("fresh-token", out.getvalue())
            # Newer token preserved, missing item copied, stale unlock deleted, alias updated, source removed
            self.assertIs(svc._aliases["default"], login_col)
            self.assertTrue(stale_unlock.deleted)
            self.assertFalse(src_file.is_file())
            labels = [i.get_label() for i in login_col.get_items()]
            self.assertIn("Chrome Safe Storage", labels)
            self.assertIn("GitHub CLI", labels)
            # Verified backup exists with manifest
            baks = list((self.home / ".local" / "share").glob("keyrings.bak-*"))
            self.assertEqual(len(baks), 1)
            self.assertTrue((baks[0] / GKD.BACKUP_MANIFEST_NAME).is_file())

    def test_fix_chrome_desktop_and_delay_autostart_verify_backups(self):
        cfg = self.home / ".config"
        autostart = cfg / "autostart"
        apps = self.home / ".local" / "share" / "applications"
        autostart.mkdir(parents=True)
        apps.mkdir(parents=True)

        (cfg / "chrome-flags.conf").write_text("--ozone-platform=wayland\n", encoding="utf-8")
        desk = apps / "google-chrome.desktop"
        desk.write_text(
            "[Desktop Entry]\nName=Chrome\nExec=/usr/bin/google-chrome --ozone-platform=x11 %U\n",
            encoding="utf-8",
        )
        auto_desk = autostart / "discord.desktop"
        auto_desk.write_text("[Desktop Entry]\nName=Discord\nExec=/usr/bin/discord\n", encoding="utf-8")

        with (
            mock.patch.dict(os.environ, {"HOME": str(self.home)}),
            mock.patch.object(GKD, "run_cmd", return_value=subprocess.CompletedProcess([], 0, "", "")),
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                rc1 = GKD.main(["fix-chrome-desktop", "--apply"])
                rc2 = GKD.main(["delay-autostart", "--apply", "--delay", "12"])
            self.assertEqual(rc1, 0)
            self.assertEqual(rc2, 0)
            self.assertNotIn("--ozone-platform=x11", desk.read_text(encoding="utf-8"))
            self.assertIn("X-GNOME-Autostart-Delay=12", auto_desk.read_text(encoding="utf-8"))
            bak_files = list((self.home / ".local" / "share" / "gnome-keyring-doctor" / "backups").rglob("*.desktop"))
            self.assertEqual(len(bak_files), 2)

    def test_cli_version_and_help(self):
        res = subprocess.run([sys.executable, str(SCRIPT_PATH), "--version"], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn("1.2.0", res.stdout)

        hres = subprocess.run([sys.executable, str(SCRIPT_PATH), "--help"], capture_output=True, text=True)
        self.assertEqual(hres.returncode, 0)
        self.assertIn("--json", hres.stdout)


if __name__ == "__main__":
    unittest.main()
