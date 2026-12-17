"""Check how a yt-dlp set is chosen, updated and undone, and what /status says."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import app as webapp
import jobs
import ripper
import update_ytdlp
import ytdlp_sets

ROOT = Path(__file__).parent.parent
OLD = {"yt_dlp": "2026.1.1", "yt_dlp_ejs": "0.1.0", "plugin": "2.0.0", "generator": "2.0.0"}


FILES = [{"yanked": False}]
WITHDRAWN = [{"yanked": True}]


class SetsCase(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.sets = Path(temp.name)
        for module in (ytdlp_sets, update_ytdlp):
            patcher = patch.object(module, "SETS_DIR", self.sets)
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_set(self, name, python=ytdlp_sets.PYTHON, source="class YoutubeDL: pass\n"):
        site = self.sets / name / "site"
        for package in ("yt_dlp", "yt_dlp_ejs"):
            (site / package).mkdir(parents=True)
            (site / package / "__init__.py").write_text(source)
        (self.sets / name / "set.json").write_text(json.dumps({"python": python}))
        return self.sets / name


class LoadingTests(SetsCase):
    def load(self, folder):
        """Load a set in a new process, as the app does at start."""
        code = (
            "import json, ytdlp_sets as s, yt_dlp; "
            "print(json.dumps([s.ACTIVE.set_id, s.ACTIVE.fallback, yt_dlp.__file__]))"
        )
        run = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
            env={**os.environ, ytdlp_sets.OVERRIDE: str(folder)},
        )
        return json.loads(run.stdout)

    def test_chosen_set_is_used(self):
        folder = self.make_set("good")
        set_id, fallback, origin = self.load(folder)
        self.assertEqual((set_id, fallback), (str(folder), None))
        self.assertTrue(Path(origin).is_relative_to(folder))

    def test_unusable_sets_fall_back_to_the_locked_version(self):
        partial = self.make_set("partial")
        (partial / "site/yt_dlp_ejs/__init__.py").write_text("raise ImportError('broken')")
        for folder, reason in (
            (self.sets / "missing", "FileNotFoundError"),
            (self.make_set("broken", source="raise ImportError('broken')"), "broken"),
            (partial, "broken"),
            (self.make_set("other-python", python="3.1"), "Python 3.1"),
        ):
            with self.subTest(folder=folder.name):
                set_id, fallback, origin = self.load(folder)
                self.assertIsNone(set_id)
                self.assertIn(reason, fallback)
                self.assertFalse(Path(origin).is_relative_to(self.sets))

    def test_unreadable_state_means_locked(self):
        (self.sets / "state.json").write_text("{")
        with self.assertLogs(ytdlp_sets.logger, "WARNING"):
            self.assertIsNone(ytdlp_sets.read_state()["current"])

    def test_cleanup_keeps_current_and_previous(self):
        for name in ("a", "b", "c", ".new"):
            self.make_set(name)
        ytdlp_sets.write_state(current="c", previous="b", skipped=None)
        ytdlp_sets.remove_old_sets()
        self.assertEqual({p.name for p in self.sets.iterdir() if p.is_dir()}, {"b", "c"})

    def test_cleanup_waits_for_a_running_update(self):
        self.make_set(".new")
        with ytdlp_sets.lock():
            ytdlp_sets.remove_old_sets()
        self.assertTrue((self.sets / ".new").is_dir())


class UpdateTests(SetsCase):
    def setUp(self):
        super().setUp()
        self.releases = {
            "yt-dlp": {"2026.1.1": FILES, "2026.1.15": FILES, "2026.2.1": FILES},
            "bgutil-ytdlp-pot-provider": {"2.0.0": FILES},
        }
        for patcher in (
            patch.object(update_ytdlp, "_releases", side_effect=lambda package: self.releases[package]),
            patch.object(update_ytdlp, "set_versions", side_effect=self.versions),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        builder = patch.object(update_ytdlp, "_build")
        self.builder = builder.start()
        self.addCleanup(builder.stop)
        tester = patch.object(update_ytdlp, "_test", return_value={"warnings": []})
        self.tester = tester.start()
        self.addCleanup(tester.stop)

    @staticmethod
    def versions(set_id):
        if not set_id:
            return OLD
        yt_dlp, plugin, _ = set_id.split("-")
        return {"yt_dlp": yt_dlp, "yt_dlp_ejs": "0.2.0", "plugin": plugin, "generator": plugin}

    def test_previews_and_withdrawn_releases_are_ignored(self):
        releases = {"1.10": FILES, "1.9": FILES, "1.12": WITHDRAWN, "2.0.dev1": FILES, "3.0": []}
        self.assertEqual(update_ytdlp.stable(releases), ["1.9", "1.10"])

    def test_want_installs_exactly_that_version(self):
        code, result = update_ytdlp.update(want="2026.01.15")
        self.assertEqual((code, result["new"]["yt_dlp"]), (0, "2026.1.15"))
        for unknown in ("2026.9.9", "2026.2.1.dev0", "; rm -rf /"):
            with self.subTest(want=unknown), self.assertRaisesRegex(update_ytdlp.UpdateError, "no stable"):
                update_ytdlp.update(want=unknown)

    def test_update_then_back_then_skip_until_a_newer_release(self):
        code, result = update_ytdlp.update()
        self.assertEqual((code, result["new"]["yt_dlp"]), (0, "2026.2.1"))

        code, result = update_ytdlp.update()
        self.assertEqual((code, result["result"]), (10, "already newest"))

        code, result = update_ytdlp.go_back()
        self.assertEqual((code, result["new"]), (0, OLD))
        code, result = update_ytdlp.update(want="2026.2.1")
        self.assertEqual((code, result["result"]), (10, "skipped"))

        self.releases["yt-dlp"]["2026.3.1"] = FILES
        self.assertEqual(update_ytdlp.update()[1]["new"]["yt_dlp"], "2026.3.1")

    def test_force_installs_a_skipped_release(self):
        update_ytdlp.update()
        update_ytdlp.go_back()
        self.assertEqual(update_ytdlp.update(force=True)[0], 0)

    def test_failed_test_changes_nothing(self):
        self.tester.side_effect = update_ytdlp.UpdateError("lookup", "blocked", "bot_check")
        with self.assertRaises(update_ytdlp.UpdateError):
            update_ytdlp.update()
        self.assertIsNone(ytdlp_sets.read_state()["current"])
        self.assertEqual(list(self.sets.iterdir()), [])

    def test_bad_plugin_release_does_not_hold_back_yt_dlp(self):
        self.releases["bgutil-ytdlp-pot-provider"]["2.1.0"] = FILES

        def build(folder, yt_dlp, plugin):
            if plugin == "2.1.0":
                raise update_ytdlp.UpdateError("generator", "wrong commit")

        self.builder.side_effect = build
        code, result = update_ytdlp.update()
        self.assertEqual((code, result["new"]["yt_dlp"], result["new"]["plugin"]), (0, "2026.2.1", "2.0.0"))
        self.assertIn("wrong commit", result["warnings"][0])
        # Nothing but the bad plugin is left to install, so that is a plain failure.
        with self.assertRaisesRegex(update_ytdlp.UpdateError, "wrong commit"):
            update_ytdlp.update()

    def test_release_commit_comes_from_the_right_repository(self):
        commit = "a" * 40
        field = b"\x2b\x06\x01\x04\x01\x83\xbf\x30\x01\x0d\x04\x2a\x0c\x28" + commit.encode() + b"0"
        bundle = {
            "publisher": {"kind": "GitHub", "repository": update_ytdlp.GENERATOR_REPO},
            "attestations": [{"verification_material": {"certificate": base64.b64encode(field).decode()}}],
        }
        with patch.object(update_ytdlp, "urlopen") as web:
            read = web.return_value.__enter__.return_value.read
            read.return_value = json.dumps({"attestation_bundles": [bundle]})
            self.assertEqual(update_ytdlp.release_commit("2.0.2"), commit)
            read.return_value = json.dumps({"attestation_bundles": []})
            with self.assertRaisesRegex(ValueError, "no single source commit"):
                update_ytdlp.release_commit("2.0.2")
            bundle["publisher"]["repository"] = "someone/else"
            read.return_value = json.dumps({"attestation_bundles": [bundle]})
            with self.assertRaisesRegex(ValueError, "somewhere else"):
                update_ytdlp.release_commit("2.0.2")

    def test_cannot_go_back_from_the_locked_versions(self):
        with self.assertRaisesRegex(update_ytdlp.UpdateError, "nothing to go back to"):
            update_ytdlp.go_back()


class AddressTests(SetsCase):
    def setUp(self):
        super().setUp()
        self.client = webapp.app.test_client()
        # Other tests leave responses open, so start from zero here.
        for patcher in (
            patch.object(jobs, "_count", 0), patch.object(jobs, "_closed", False),
            patch.dict(webapp._selftest, answer=None), patch.dict(os.environ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        os.environ.pop(ytdlp_sets.OVERRIDE, None)

    def test_status_reports_versions_and_a_job_until_it_ends(self):
        self.assertFalse(self.client.get("/status").json["job_running"])
        with (
            patch.object(webapp, "dependency_issues", return_value=[]),
            patch.object(ripper, "process", return_value=iter([("status", "hi")])),
        ):
            response = self.client.post("/rip", json={"url": "https://youtu.be/abc", "mode": "audio"})
            status = self.client.get("/status").json
            response.close()
        self.assertTrue(status["job_running"])
        self.assertEqual(status["versions"], ytdlp_sets.ACTIVE.versions)
        self.assertFalse(self.client.get("/status").json["job_running"])

    def test_work_still_counts_after_the_browser_leaves(self):
        seen = []
        events = ripper._run_with_keepalive(lambda: seen.append(jobs.any_running()), "", "")
        self.assertEqual(list(events)[-1][0], "_done")
        self.assertEqual(seen, [True])
        self.assertFalse(jobs.any_running())

    def test_status_asks_for_a_restart_after_an_update(self):
        with patch.object(ytdlp_sets, "ACTIVE", ytdlp_sets.Active(None)):
            self.assertFalse(self.client.get("/status").json["restart_needed"])
            ytdlp_sets.write_state(current="new", previous=None, skipped=None)
            self.assertTrue(self.client.get("/status").json["restart_needed"])

    def test_restart_waits_for_the_job_and_then_refuses_new_ones(self):
        ytdlp_sets.write_state(current="new", previous=None, skipped=None)
        waits = []

        def wait(seconds):
            waits.append(seconds)
            jobs.finish()

        jobs.start()
        with (
            patch.object(ytdlp_sets, "ACTIVE", ytdlp_sets.Active(None)),
            patch.object(webapp.time, "sleep", side_effect=wait),
            patch.object(webapp.os, "_exit") as leave,
            patch.object(webapp, "dependency_issues", return_value=[]),
            self.assertLogs(webapp.app.logger, "WARNING"),
        ):
            webapp.restart_for_new_set()
            response = self.client.post("/rip", json={"url": "https://youtu.be/abc", "mode": "audio"})
        self.assertEqual(len(waits), 1)
        leave.assert_called_once_with(0)
        self.assertEqual(response.status_code, 503)

    def test_selftest_repeats_its_answer_for_ten_minutes(self):
        with patch.object(ripper, "check_lookup", return_value={"ok": True}) as check:
            first, second = self.client.get("/selftest").json, self.client.get("/selftest").json
            webapp._selftest["asked"] -= webapp.SELFTEST_SECONDS
            third = self.client.get("/selftest").json
        self.assertEqual([first["cached"], second["cached"], third["cached"]], [False, True, False])
        self.assertEqual(first["checked_at"], second["checked_at"])
        self.assertEqual(check.call_count, 2)

    def test_selftest_tells_a_block_from_a_failure(self):
        audio = {"title": "Zoo", "formats": [{"url": "https://x", "acodec": "opus"}]}
        for outcome, ok, reason in (
            ([audio], True, None),
            ([Exception("you\u2019re not a bot"), audio], True, None),
            ([Exception("you\u2019re not a bot")] * 2, False, "bot_check"),
            ([Exception("Video unavailable")], False, "failed"),
            ([ripper.TransportError("timed out")], False, "no_network"),
            ([{"title": "Zoo", "formats": []}], False, "failed"),
        ):
            webapp._selftest["answer"] = None
            with (
                self.subTest(reason=reason, calls=len(outcome)),
                patch.object(ripper.yt_dlp, "YoutubeDL") as ydl, patch.object(ripper.socket, "create_connection"),
            ):
                ydl.return_value.__enter__.return_value.extract_info.side_effect = outcome
                ydl.return_value.__exit__.return_value = False
                answer = self.client.get("/selftest").json
                self.assertEqual((answer["ok"], answer["reason"]), (ok, reason))


if __name__ == "__main__":
    unittest.main()
