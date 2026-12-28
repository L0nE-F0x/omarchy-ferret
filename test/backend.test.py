#!/usr/bin/python3
"""Supply-chain tests for ferret-search: trusted binaries, caps, groups."""

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELPER = os.path.join(ROOT, "ferret-search")


def load_backend():
    loader = SourceFileLoader("ferret_search", HELPER)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class ResolveBinTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_backend()

    def test_plocate_is_absolute_and_trusted(self):
        path = self.mod.resolve_bin("plocate")
        self.assertEqual(path, "/usr/bin/plocate")
        self.assertTrue(os.path.isabs(path))

    def test_python3_is_absolute(self):
        path = self.mod.resolve_bin("python3")
        self.assertEqual(path, "/usr/bin/python3")

    def test_rejects_slash_names(self):
        self.assertIsNone(self.mod.resolve_bin("../etc/passwd"))
        self.assertIsNone(self.mod.resolve_bin("/usr/bin/plocate"))
        self.assertIsNone(self.mod.resolve_bin("."))

    def test_ignores_path_shadow(self):
        tmp = tempfile.mkdtemp(prefix="ferret-shadow-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        shadow = os.path.join(tmp, "plocate")
        with open(shadow, "w", encoding="utf-8") as fh:
            fh.write("#!/bin/sh\necho shadowed\n")
        os.chmod(shadow, 0o755)
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = tmp + ":" + old
        self.addCleanup(os.environ.__setitem__, "PATH", old)
        self.assertEqual(self.mod.resolve_bin("plocate"), "/usr/bin/plocate")

    def test_missing_binary(self):
        self.assertIsNone(self.mod.resolve_bin("ferret-no-such-bin"))


class RunCapTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_backend()
        self.python = "/usr/bin/python3"

    def test_stdout_cap_truncates_and_kills(self):
        script = (
            "import sys, time\n"
            "sys.stdout.write(('A' * 80 + '\\n') * 40000)\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n"
        )
        started = time.monotonic()
        paths = self.mod.run([self.python, "-c", script], timeout=4.0)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 8.0)
        joined = "\n".join(paths).encode("utf-8")
        self.assertLessEqual(len(joined), self.mod.STDOUT_CAP)
        self.assertGreater(len(paths), 0)
        self.assertTrue(all(p == "A" * 80 for p in paths))

    def test_timeout_kills_process_group(self):
        script = (
            "import os, time, sys\n"
            "if os.fork() == 0:\n"
            "    time.sleep(60)\n"
            "time.sleep(60)\n"
        )
        started = time.monotonic()
        paths = self.mod.run([self.python, "-c", script], timeout=0.4)
        elapsed = time.monotonic() - started
        self.assertEqual(paths, [])
        self.assertLess(elapsed, 3.0)

    def test_rejects_relative_argv0(self):
        self.assertEqual(self.mod.run(["plocate", "ferret"]), [])


class DesktopValidationTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_backend()

    def test_rejects_desktop_id(self):
        self.assertFalse(self.mod._valid_desktop("omawrite.desktop"))
        self.assertFalse(self.mod._valid_desktop("vlc"))

    def test_rejects_missing_file(self):
        self.assertFalse(self.mod._valid_desktop("/tmp/ferret-missing.desktop"))

    def test_accepts_system_desktop_file(self):
        sample = "/usr/share/applications/omawrite.desktop"
        if not os.path.isfile(sample):
            self.skipTest("omawrite.desktop not installed")
        self.assertTrue(self.mod._valid_desktop(sample))


class ExternalRootTests(unittest.TestCase):
    """Plugged-in drives are discovered from mountinfo and walked live."""

    def setUp(self):
        self.mod = load_backend()
        self.tmp = tempfile.mkdtemp(prefix="ferret-mnt-")
        self.media = os.path.join(self.tmp, "media")
        for name in ("Ame 2TB", "usb", "usb/inner", "nas", "remote", "ntfs"):
            os.makedirs(os.path.join(self.media, name), exist_ok=True)
        self.addCleanup(shutil.rmtree, self.tmp)

    def _mountinfo(self, entries):
        path = os.path.join(self.tmp, "mountinfo")
        with open(path, "w", encoding="utf-8") as fh:
            for i, (mnt, fstype) in enumerate(entries):
                esc = mnt.replace(" ", "\\040")
                fh.write(f"{100 + i} 29 8:{i} / {esc} rw,relatime shared:1 - "
                         f"{fstype} /dev/sd{i} rw\n")
        return path

    def roots(self, entries):
        return self.mod.external_roots(
            self._mountinfo(entries), prefixes=(self.media + "/",))

    def test_unescapes_spaces(self):
        mnt = os.path.join(self.media, "Ame 2TB")
        self.assertEqual(self.roots([(mnt, "ntfs3")]), [mnt])

    def test_ignores_mounts_outside_prefixes(self):
        self.assertEqual(self.roots([("/boot", "vfat"), ("/", "btrfs")]), [])

    def test_skips_network_and_remote_fuse(self):
        nas = os.path.join(self.media, "nas")
        remote = os.path.join(self.media, "remote")
        self.assertEqual(
            self.roots([(nas, "nfs4"), (remote, "fuse.sshfs")]), [])

    def test_keeps_local_fuse(self):
        ntfs = os.path.join(self.media, "ntfs")
        self.assertEqual(self.roots([(ntfs, "fuseblk")]), [ntfs])

    def test_nested_mount_collapses_into_parent(self):
        usb = os.path.join(self.media, "usb")
        inner = os.path.join(usb, "inner")
        self.assertEqual(self.roots([(usb, "ext4"), (inner, "vfat")]), [usb])

    def test_skips_missing_mountpoint(self):
        gone = os.path.join(self.media, "unplugged")
        self.assertEqual(self.roots([(gone, "exfat")]), [])

    def test_unreadable_mountinfo_is_empty(self):
        self.assertEqual(self.mod.external_roots(
            os.path.join(self.tmp, "nope")), [])

    def test_drive_files_rank_as_user_files(self):
        drive = os.path.join(self.media, "Ame 2TB")
        self.mod.EXTERNAL_ROOTS[:] = [drive]
        on_drive = self.mod.score(drive + "/Films/budget.xlsx", ["budget"], "budget")
        system = self.mod.score("/opt/x/Films/budget.xlsx", ["budget"], "budget")
        recycle = self.mod.score(
            drive + "/$RECYCLE.BIN/Films/budget.xlsx", ["budget"], "budget")
        self.assertGreater(on_drive, system)
        self.assertGreater(on_drive, recycle)

    def test_drive_walk_finds_files(self):
        if not self.mod.BIN.get("fd"):
            self.skipTest("fd not installed")
        drive = os.path.join(self.media, "Ame 2TB")
        target = os.path.join(drive, "ferret-drive-probe.txt")
        open(target, "w").close()
        self.mod.EXTERNAL_ROOTS[:] = [drive]
        self.assertIn(target, self.mod.external_source(["ferret-drive-probe"]))


class LiveFdWalkTests(unittest.TestCase):
    """Live fd walks find gitignored outputs and multi-token/path queries."""

    def setUp(self):
        self.mod = load_backend()
        if not self.mod.BIN.get("fd"):
            self.skipTest("fd not installed")
        self.tmp = tempfile.mkdtemp(prefix="ferret-fd-")
        self.addCleanup(shutil.rmtree, self.tmp)

        # Simulated git repo whose .gitignore hides generated output dirs.
        self.repo = os.path.join(self.tmp, "Blood Review", "parallax")
        os.makedirs(os.path.join(self.repo, ".git"), exist_ok=True)
        with open(os.path.join(self.repo, ".gitignore"), "w", encoding="utf-8") as fh:
            fh.write("/bin/\n/dist/\n*.mp4\n")
        with open(os.path.join(self.repo, ".ignore"), "w", encoding="utf-8") as fh:
            fh.write("/generated/\n")

        self.tempest = os.path.join(self.repo, "bin", "tempest", "Tempest.mp4")
        self.flight = os.path.join(self.repo, "bin", "horizon", "Flight.mp4")
        self.generated = os.path.join(self.repo, "generated", "Report.html")
        self.special = os.path.join(self.tmp, "Base Reality?", "a+b(1).txt")
        self.git_obj = os.path.join(self.repo, ".git", "tempest-ref")
        self.nm_file = os.path.join(self.repo, "node_modules", "pkg", "tempest.js")
        self.cache_file = os.path.join(self.tmp, ".cache", "tempest-blob")

        for path in (
            self.tempest, self.flight, self.generated, self.special,
            self.git_obj, self.nm_file, self.cache_file,
        ):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w", encoding="utf-8").close()

    def walk(self, tokens):
        return self.mod._fd_walk(tokens, [self.tmp])

    def test_finds_gitignored_and_dotignored_outputs(self):
        hits = self.walk(["tempest.mp4"])
        self.assertIn(self.tempest, hits)
        self.assertIn(self.generated, self.walk(["report.html"]))

    def test_prunes_vcs_and_cache_plumbing_by_default(self):
        hits = self.walk(["tempest"])
        self.assertIn(self.tempest, hits)
        self.assertNotIn(self.git_obj, hits)
        self.assertNotIn(self.nm_file, hits)
        self.assertNotIn(self.cache_file, hits)

    def test_explicit_query_unprunes_matching_plumbing_dir(self):
        self.assertIn(self.nm_file, self.walk(["node_modules", "tempest"]))
        self.assertIn(self.cache_file, self.walk([".cache", "tempest"]))

    def test_generic_tokens_do_not_unprune_nested_plumbing(self):
        excludes = self.mod._fd_excludes(["local", "share", "index"])
        self.assertIn(".local/share/Trash", excludes)
        self.assertIn(".local/share/containers", excludes)
        self.assertIn("IndexedDB", excludes)
        trash_excludes = self.mod._fd_excludes(["trash"])
        self.assertNotIn(".local/share/Trash", trash_excludes)
        self.assertNotIn(".Trash-*", trash_excludes)

    def test_multi_token_matches_across_parent_directories(self):
        # Longest token ('parallax' / 'horizon') is in a parent dir, not basename.
        self.assertIn(self.tempest, self.walk(["parallax", "tempest"]))
        self.assertIn(self.flight, self.walk(["horizon", "flight"]))
        self.assertIn(self.tempest, self.walk(["blood", "review", "mp4"]))

    def test_slash_query_matches_full_path(self):
        self.assertIn(self.tempest, self.walk(["tempest/tempest.mp4"]))
        self.assertIn(self.tempest, self.walk(["bin/tempest"]))

    def test_dedupes_substrings_and_escapes_regex_metacharacters(self):
        self.assertEqual(
            self.mod._fd_match_args(["temp", "tempest"]),
            ["--fixed-strings", "--", "tempest"],
        )
        self.assertEqual(
            self.mod._fd_match_args(["foo", "foo"]),
            ["--fixed-strings", "--", "foo"],
        )
        self.assertIn(self.special, self.walk(["base", "reality?", "a+b(1).txt"]))

    def test_flag_like_token_cannot_inject_fd_options(self):
        args = self.mod._fd_match_args(["--exec"])
        self.assertEqual(args, ["--fixed-strings", "--", "--exec"])
        self.assertEqual(self.walk(["--exec"]), [])


class CliTests(unittest.TestCase):
    def test_search_returns_json(self):
        out = subprocess.check_output(
            ["/usr/bin/python3", HELPER, "--", "ferret-search"],
            timeout=8,
        )
        self.assertTrue(out.startswith(b"[") or out == b"[]")
        self.assertLessEqual(len(out), 1 * 1024 * 1024)

    def test_empty_query(self):
        out = subprocess.check_output(
            ["/usr/bin/python3", HELPER],
            timeout=4,
        )
        self.assertEqual(out, b"[]")

    def test_shebang_is_absolute_python(self):
        with open(HELPER, "r", encoding="utf-8") as fh:
            first = fh.readline().strip()
        self.assertEqual(first, "#!/usr/bin/python3")
        self.assertNotIn("env python", first)


if __name__ == "__main__":
    unittest.main()
