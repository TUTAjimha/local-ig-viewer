import hashlib
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from scripts import updater, updater_exe

BASE_URL = "https://github.com/TUTAjimha/local-ig-viewer/releases/download/v3.1.0"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hot_entry(path, data, url=None):
    return {
        "path": path,
        "sha256": sha(data),
        "size": len(data),
        "url": url or f"{BASE_URL}/{path}",
    }


def manifest_for(files, version="3.1.0", **extra):
    manifest = {"version": version, "hot_files": [hot_entry(p, d) for p, d in files]}
    manifest.update(extra)
    return manifest


def fake_downloader(contents_by_name):
    """downloader(url, dest) serving bytes keyed by the URL's last segment."""
    def download(url, dest):
        name = url.rsplit("/", 1)[-1]
        Path(dest).write_bytes(contents_by_name[name])
    return download


class VersionTest(unittest.TestCase):
    def test_parse_version(self):
        self.assertEqual(updater.parse_version("3.0.65"), (3, 0, 65))
        self.assertEqual(updater.parse_version("v3.1.0"), (3, 1, 0))
        self.assertEqual(updater.parse_version(" 3.1 "), (3, 1))

    def test_parse_version_rejects_garbage(self):
        for bad in ("", "3.x.0", "3.1.0-beta", "-1.0", "v", None, 310):
            with self.assertRaises(ValueError, msg=repr(bad)):
                updater.parse_version(bad)

    def test_compare_version(self):
        self.assertEqual(updater.compare_version("3.1.0", "3.0.65"), 1)
        self.assertEqual(updater.compare_version("3.0.65", "3.1.0"), -1)
        self.assertEqual(updater.compare_version("3.1", "3.1.0"), 0)
        self.assertEqual(updater.compare_version("v3.1.0", "3.1.0"), 0)
        self.assertTrue(updater.is_newer_version("3.1.0", "3.0.65"))
        self.assertFalse(updater.is_newer_version("3.0.65", "3.0.65"))


class ManifestValidationTest(unittest.TestCase):
    def test_valid_manifest_normalized(self):
        manifest = manifest_for(
            [("local-ig.html", b"<html>new</html>")],
            min_exe_version="3.0.65",
            exe={"file": "LocalAlbum-3.1.0-win64.zip", "sha256": sha(b"zip"),
                 "url": f"{BASE_URL}/LocalAlbum-3.1.0-win64.zip"},
        )
        normalized = updater.validate_manifest(manifest)
        self.assertEqual(normalized["version"], "3.1.0")
        self.assertEqual(normalized["min_exe_version"], "3.0.65")
        self.assertEqual(normalized["exe"]["file"], "LocalAlbum-3.1.0-win64.zip")

    def test_rejects_non_https_and_foreign_hosts(self):
        for url in (
            "http://github.com/TUTAjimha/local-ig-viewer/releases/download/v3.1.0/local-ig.html",
            "https://evil.example.com/local-ig.html",
            "https://github.com.evil.example.com/local-ig.html",
            "https://user:pass@github.com/x/local-ig.html",
            "ftp://github.com/x/local-ig.html",
        ):
            manifest = {"version": "3.1.0",
                        "hot_files": [hot_entry("local-ig.html", b"x", url=url)]}
            with self.assertRaises(updater.ManifestError, msg=url):
                updater.validate_manifest(manifest)

    def test_allows_github_release_asset_hosts(self):
        for host in ("github.com", "objects.githubusercontent.com",
                     "release-assets.githubusercontent.com"):
            url = f"https://{host}/releases/download/v3.1.0/local-ig.html"
            self.assertEqual(updater.validate_url(url), url)

    def test_rejects_path_traversal_and_non_whitelist(self):
        for path in ("../local-ig.html", "..\\local-ig.html", "/etc/passwd",
                     "scripts/evil.py", "xhs_cookie.txt", "LocalAlbum.exe",
                     ".git/config", ""):
            manifest = {"version": "3.1.0",
                        "hot_files": [hot_entry(path, b"x", url=f"{BASE_URL}/f")]}
            with self.assertRaises(updater.ManifestError, msg=path):
                updater.validate_manifest(manifest)

    def test_rejects_duplicate_paths_and_bad_sha(self):
        dup = manifest_for([("VERSION", b"3.1.0"), ("VERSION", b"3.1.0")])
        with self.assertRaises(updater.ManifestError):
            updater.validate_manifest(dup)
        bad = manifest_for([("VERSION", b"3.1.0")])
        bad["hot_files"][0]["sha256"] = "not-a-hash"
        with self.assertRaises(updater.ManifestError):
            updater.validate_manifest(bad)

    def test_rejects_bad_exe_block(self):
        manifest = manifest_for(
            [("VERSION", b"3.1.0")],
            exe={"file": "../evil.zip", "sha256": sha(b"z"), "url": f"{BASE_URL}/e.zip"},
        )
        with self.assertRaises(updater.ManifestError):
            updater.validate_manifest(manifest)


class FetchAndCheckTest(unittest.TestCase):
    def test_fetch_manifest_with_fake_opener(self):
        payload = json.dumps(manifest_for([("VERSION", b"3.1.0")])).encode()
        seen = []

        def opener(url):
            seen.append(url)
            return payload

        manifest = updater.fetch_manifest(f"{BASE_URL}/update-manifest.json",
                                          opener=opener)
        self.assertEqual(manifest["version"], "3.1.0")
        self.assertEqual(seen, [f"{BASE_URL}/update-manifest.json"])

    def test_fetch_manifest_rejects_bad_url_before_opening(self):
        def opener(url):  # pragma: no cover - must not be called
            raise AssertionError("opener called for a rejected URL")

        with self.assertRaises(updater.ManifestError):
            updater.fetch_manifest("https://evil.example.com/manifest.json",
                                   opener=opener)

    def test_fetch_manifest_rejects_invalid_json(self):
        with self.assertRaises(updater.ManifestError):
            updater.fetch_manifest(f"{BASE_URL}/update-manifest.json",
                                   opener=lambda url: b"not json")

    def test_check_update_newer_version(self):
        result = updater.check_update("3.0.65", manifest_for([("VERSION", b"3.1.0")]))
        self.assertTrue(result["needs_update"])
        self.assertFalse(result["needs_exe_update"])
        self.assertTrue(result["can_hot_update"])

    def test_check_update_same_version(self):
        result = updater.check_update("3.1.0", manifest_for([("VERSION", b"3.1.0")]))
        self.assertFalse(result["needs_update"])
        self.assertFalse(result["can_hot_update"])

    def test_check_update_requires_exe_below_min(self):
        manifest = manifest_for([("VERSION", b"3.1.0")], min_exe_version="3.1.0")
        result = updater.check_update("3.0.65", manifest)
        self.assertTrue(result["needs_update"])
        self.assertTrue(result["needs_exe_update"])
        self.assertFalse(result["can_hot_update"])


class ApplyHotUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = Path(self.tmp.name)
        (self.target / "local-ig.html").write_bytes(b"<html>old</html>")
        (self.target / "VERSION").write_bytes(b"3.0.65")

    def tearDown(self):
        self.tmp.cleanup()

    def test_successful_update_replaces_backs_up_and_records(self):
        new_files = {
            "local-ig.html": b"<html>new</html>",
            "VERSION": b"3.1.0",
            "_common.py": b"# newly added\n",
        }
        manifest = manifest_for(list(new_files.items()))
        result = updater.apply_hot_update(manifest, self.target,
                                          downloader=fake_downloader(new_files))
        self.assertTrue(result["success"])
        self.assertEqual(result["previous_version"], "3.0.65")
        for name, data in new_files.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        backup = Path(result["backup_dir"])
        self.assertEqual(backup.parent.name, "backup")
        self.assertEqual(backup.name, "3.0.65")
        self.assertEqual((backup / "local-ig.html").read_bytes(), b"<html>old</html>")
        self.assertEqual((backup / "VERSION").read_bytes(), b"3.0.65")
        record = json.loads((self.target / "update-record.json").read_text())
        self.assertEqual(record["version"], "3.1.0")
        self.assertEqual(record["previous_version"], "3.0.65")
        self.assertEqual(sorted(record["files"]), sorted(new_files))
        # No temp dirs left behind.
        self.assertEqual(list(self.target.glob(".update-tmp-*")), [])

    def test_hash_mismatch_replaces_nothing(self):
        manifest = manifest_for([("local-ig.html", b"<html>expected</html>")])
        downloader = fake_downloader({"local-ig.html": b"<html>tampered!</html>"})
        with self.assertRaises(updater.ChecksumError):
            updater.apply_hot_update(manifest, self.target, downloader=downloader)
        self.assertEqual((self.target / "local-ig.html").read_bytes(), b"<html>old</html>")
        self.assertFalse((self.target / "update-record.json").exists())

    def test_size_mismatch_replaces_nothing(self):
        manifest = manifest_for([("local-ig.html", b"<html>new</html>")])
        manifest["hot_files"][0]["size"] += 1
        downloader = fake_downloader({"local-ig.html": b"<html>new</html>"})
        with self.assertRaises(updater.ChecksumError):
            updater.apply_hot_update(manifest, self.target, downloader=downloader)
        self.assertEqual((self.target / "local-ig.html").read_bytes(), b"<html>old</html>")

    def test_download_failure_replaces_nothing(self):
        new_files = {"local-ig.html": b"<html>new</html>", "VERSION": b"3.1.0"}
        manifest = manifest_for(list(new_files.items()))

        def flaky(url, dest):
            if url.endswith("VERSION"):
                raise OSError("network down")
            Path(dest).write_bytes(new_files["local-ig.html"])

        with self.assertRaises(updater.UpdateError):
            updater.apply_hot_update(manifest, self.target, downloader=flaky)
        self.assertEqual((self.target / "local-ig.html").read_bytes(), b"<html>old</html>")
        self.assertEqual((self.target / "VERSION").read_bytes(), b"3.0.65")

    def test_replace_failure_rolls_back_already_replaced(self):
        new_files = {"local-ig.html": b"<html>new</html>", "VERSION": b"3.1.0"}
        manifest = manifest_for(list(new_files.items()))
        real_replace = os.replace

        def failing_replace(src, dst):
            if Path(dst).name == "VERSION" and ".update-tmp-" in str(src):
                raise OSError("simulated replace failure")
            return real_replace(src, dst)

        with mock.patch("scripts.updater.os.replace", side_effect=failing_replace):
            with self.assertRaises(updater.UpdateError):
                updater.apply_hot_update(manifest, self.target,
                                         downloader=fake_downloader(new_files))
        # local-ig.html was replaced first, then must have been rolled back.
        self.assertEqual((self.target / "local-ig.html").read_bytes(), b"<html>old</html>")
        self.assertEqual((self.target / "VERSION").read_bytes(), b"3.0.65")

    def test_explicit_rollback_restores_and_removes_added(self):
        new_files = {"local-ig.html": b"<html>new</html>", "_common.py": b"# added\n"}
        manifest = manifest_for(list(new_files.items()))
        result = updater.apply_hot_update(manifest, self.target,
                                          downloader=fake_downloader(new_files))
        outcome = updater.rollback(self.target, result["backup_dir"])
        self.assertEqual(outcome["restored"], ["local-ig.html"])
        self.assertEqual(outcome["removed"], ["_common.py"])
        self.assertEqual((self.target / "local-ig.html").read_bytes(), b"<html>old</html>")
        self.assertFalse((self.target / "_common.py").exists())

    def test_rollback_rejects_backup_outside_target(self):
        with tempfile.TemporaryDirectory() as outside:
            with self.assertRaises(updater.UpdateError):
                updater.rollback(self.target, outside)

    def test_bytes_returning_downloader_supported(self):
        data = b"3.1.0"
        manifest = manifest_for([("VERSION", data)])
        result = updater.apply_hot_update(manifest, self.target,
                                          downloader=lambda url: data)
        self.assertTrue(result["success"])
        self.assertEqual((self.target / "VERSION").read_bytes(), data)


class ExeUpdateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.install = Path(self.tmp.name) / "install"
        self.install.mkdir()
        (self.install / "LocalAlbum.exe").write_bytes(b"OLD-EXE")

    def tearDown(self):
        self.tmp.cleanup()

    def make_zip(self, members, name="update.zip"):
        zip_path = Path(self.tmp.name) / name
        with zipfile.ZipFile(zip_path, "w") as zf:
            for member, data in members.items():
                zf.writestr(member, data)
        return zip_path

    def test_plan_finds_nested_exe(self):
        zip_path = self.make_zip({"LocalAlbum/LocalAlbum.exe": b"NEW-EXE",
                                  "readme.txt": b"hi"})
        plan = updater_exe.plan_exe_update(zip_path, self.install, "LocalAlbum.exe")
        self.assertEqual(plan["member_name"], "LocalAlbum/LocalAlbum.exe")
        self.assertTrue(plan["has_existing_exe"])
        # Planning changes nothing.
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"OLD-EXE")

    def test_apply_replaces_exe_and_keeps_old(self):
        zip_path = self.make_zip({"LocalAlbum.exe": b"NEW-EXE"})
        launched = []
        result = updater_exe.apply_exe_update(
            zip_path, self.install, "LocalAlbum.exe",
            runner=lambda path: launched.append(path) or True,
        )
        self.assertTrue(result["success"])
        self.assertTrue(result["restarted"])
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"NEW-EXE")
        self.assertEqual((self.install / "LocalAlbum.exe.old").read_bytes(), b"OLD-EXE")
        self.assertEqual(launched, [str(self.install / "LocalAlbum.exe")])

    def test_runner_failure_swaps_old_exe_back(self):
        zip_path = self.make_zip({"LocalAlbum.exe": b"NEW-EXE"})

        def bad_runner(path):
            raise RuntimeError("new exe crashed on startup")

        with self.assertRaises(updater_exe.ExeUpdateError):
            updater_exe.apply_exe_update(zip_path, self.install, "LocalAlbum.exe",
                                         runner=bad_runner)
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"OLD-EXE")
        self.assertFalse((self.install / "LocalAlbum.exe.old").exists())

    def test_runner_returning_false_swaps_old_exe_back(self):
        zip_path = self.make_zip({"LocalAlbum.exe": b"NEW-EXE"})
        with self.assertRaises(updater_exe.ExeUpdateError):
            updater_exe.apply_exe_update(zip_path, self.install, "LocalAlbum.exe",
                                         runner=lambda path: False)
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"OLD-EXE")

    def test_zip_without_exe_rejected_and_old_untouched(self):
        zip_path = self.make_zip({"readme.txt": b"hi"})
        with self.assertRaises(updater_exe.ExeUpdateError):
            updater_exe.apply_exe_update(zip_path, self.install, "LocalAlbum.exe")
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"OLD-EXE")

    def test_zip_sha256_mismatch_rejected(self):
        zip_path = self.make_zip({"LocalAlbum.exe": b"NEW-EXE"})
        with self.assertRaises(updater_exe.ExeUpdateError):
            updater_exe.apply_exe_update(zip_path, self.install, "LocalAlbum.exe",
                                         expected_sha256=sha(b"other zip"))
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"OLD-EXE")

    def test_exe_name_traversal_rejected(self):
        zip_path = self.make_zip({"LocalAlbum.exe": b"NEW-EXE"})
        with self.assertRaises(updater_exe.ExeUpdateError):
            updater_exe.apply_exe_update(zip_path, self.install, "../LocalAlbum.exe")

    def test_fresh_install_without_existing_exe(self):
        (self.install / "LocalAlbum.exe").unlink()
        zip_path = self.make_zip({"LocalAlbum.exe": b"NEW-EXE"})
        result = updater_exe.apply_exe_update(zip_path, self.install, "LocalAlbum.exe")
        self.assertTrue(result["success"])
        self.assertIsNone(result["old_path"])
        self.assertEqual((self.install / "LocalAlbum.exe").read_bytes(), b"NEW-EXE")


if __name__ == "__main__":
    unittest.main()
