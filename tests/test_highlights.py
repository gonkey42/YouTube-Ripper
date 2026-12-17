"""Check the highlights report, its Claude call, and its place in the pipeline."""

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import app as webapp
import highlights
from media_types import Transcript, TranscriptSegment, TranscriptionOptions
import ripper

URL = "https://youtu.be/abcdefghijk"
METADATA = {"id": "abcdefghijk", "title": "A <b>big</b> test", "channel": "Chan", "upload_date": "20261214", "duration": 95}
TRANSCRIPT = Transcript(
    (TranscriptSegment(0, 5, "Hello"), TranscriptSegment(5, 10, "world."), TranscriptSegment(65, 70, "More talk.")),
    "en", "YouTube uploaded captions",
)
CAPTIONS = TranscriptionOptions(language="en", prefer_captions=True)


def point(text, *times, label=""):
    return {"label": label, "text": text, "times": list(times)}


def report(**changes):
    return {
        "overview": "An overview.",
        "summary": [point("Main point", "00:00:00")],
        "sections": [{"heading": "Topic", "points": [point("Detail <script>alert(1)</script>", "[00:01:05]", "00:09:09")]}],
        "takeaways": [],
        "limitations": ["Garbled name."],
        **changes,
    }


class ReportTests(unittest.TestCase):
    def render(self, **changes):
        lines = highlights.transcript_lines(TRANSCRIPT)
        return highlights.render(report(**changes), lines, ripper._media_info(METADATA), TRANSCRIPT)

    def test_short_cues_merge_into_stamped_lines(self):
        self.assertEqual(highlights.transcript_lines(TRANSCRIPT), ["[00:00:00] Hello world.", "[00:01:05] More talk."])

    def test_parts_cover_every_line_in_order(self):
        lines = [f"[00:00:{n:02d}] words" for n in range(20)]
        with patch.object(highlights, "PART_CHARS", 60):
            parts = highlights.split_parts(lines)
        self.assertGreater(len(parts), 1)
        self.assertEqual("\n".join(parts).split("\n"), lines)

    def test_page_escapes_content_and_links_only_real_timestamps(self):
        page = self.render()
        self.assertNotIn("<script", page)
        self.assertNotIn("<b>big", page)
        self.assertIn("watch?v=abcdefghijk&amp;t=65s", page)
        self.assertIn(">1:05</a>", page)
        self.assertNotIn("9:09", page)
        self.assertIn("Published December 14, 2026", page)

    def test_report_without_real_timestamps_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "timestamps"):
            self.render(sections=[{"heading": "Topic", "points": [point("Detail", "00:09:09")]}])


class ClaudeCallTests(unittest.TestCase):
    def ask(self, stdout, code=0, schema=None):
        run = subprocess.CompletedProcess([], code, stdout, "")
        with patch.object(highlights, "_claude_path", return_value="/bin/claude"), \
                patch.object(highlights.subprocess, "run", return_value=run) as call:
            return highlights._ask_claude("prompt", schema), call

    def test_runs_without_tools_and_returns_structured_answer(self):
        answer, call = self.ask('{"is_error": false, "structured_output": {"a": 1}}', schema={"type": "object"})
        self.assertEqual(answer, {"a": 1})
        command = call.call_args.args[0]
        self.assertEqual(command[command.index("--tools") + 1], "")
        self.assertEqual(call.call_args.kwargs["input"], "prompt")

    def test_failures_carry_the_reason(self):
        for stdout, code, message in (
            ('{"is_error": true, "result": "Please run /login"}', 1, "login"),
            ("not json", 2, "not json"),
            ('{"is_error": false, "result": ""}', 0, "empty answer"),
        ):
            with self.subTest(stdout=stdout), self.assertRaisesRegex(RuntimeError, message):
                self.ask(stdout, code)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        for patcher in (
            patch.object(ripper, "OUTPUT_DIR", self.output),
            patch.object(ripper, "dependency_issues", return_value=[]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_local(self, ask, saved_before=False):
        info = ripper.MediaInfo("Example", "abcdefghijk")
        media = self.output / "Example [abcdefghijk].m4a"
        if saved_before:
            media.write_bytes(b"audio")

        def download(url, progress_queue=None):
            media.write_bytes(b"audio")
            return ripper.DownloadedMedia(media, info)

        with (
            patch.object(ripper, "_fetch_media_info", return_value=info),
            patch.object(ripper, "download_audio", side_effect=download),
            patch.object(ripper.transcription, "transcribe", return_value=TRANSCRIPT),
            patch.object(highlights, "_ask_claude", side_effect=ask),
        ):
            return media, list(ripper.process(URL, "highlights", options=TranscriptionOptions(language="en")))

    def test_captions_produce_only_the_html_report(self):
        with (
            patch.object(ripper, "fetch_captions", return_value=(METADATA, TRANSCRIPT)),
            patch.object(ripper, "download_audio") as download,
            patch.object(highlights, "_ask_claude", return_value=report()),
        ):
            events = list(ripper.process(URL, "highlights", options=CAPTIONS))
        download.assert_not_called()
        self.assertEqual(events[-1], ("result", {"html": "A bbigb test [abcdefghijk].html"}))
        self.assertEqual([p.name for p in self.output.iterdir()], ["A bbigb test [abcdefghijk].html"])

    def test_long_transcripts_are_noted_part_by_part(self):
        with (
            patch.object(ripper, "fetch_captions", return_value=(METADATA, TRANSCRIPT)),
            patch.object(highlights, "PART_CHARS", 10),
            patch.object(highlights, "_ask_claude", side_effect=["note one", "note two", report()]) as ask,
        ):
            events = list(ripper.process(URL, "highlights", options=CAPTIONS))
        self.assertEqual(events[-1][0], "result")
        self.assertIn("Hello world.", ask.call_args_list[0].args[0])
        self.assertIn("More talk.", ask.call_args_list[1].args[0])
        self.assertIn("note one\n\nnote two", ask.call_args_list[2].args[0])

    def test_local_transcription_removes_its_audio(self):
        media, events = self.run_local([report()])
        self.assertEqual(events[-1][0], "result")
        self.assertFalse(media.exists())

    def test_audio_saved_by_an_earlier_run_is_kept(self):
        media, events = self.run_local([report()], saved_before=True)
        self.assertEqual(events[-1][0], "result")
        self.assertTrue(media.exists())

    def test_claude_failure_is_an_error_with_no_report(self):
        _, events = self.run_local(RuntimeError("limit reached"))
        self.assertEqual(events[-1], ("error", "Highlights failed: limit reached"))
        self.assertEqual(list(self.output.iterdir()), [])

    def test_live_video_is_refused(self):
        live = {**METADATA, "live_status": "is_live"}
        with patch.object(ripper, "fetch_captions", return_value=(live, TRANSCRIPT)), \
                patch.object(highlights, "_ask_claude") as ask:
            events = list(ripper.process(URL, "highlights", options=CAPTIONS))
        ask.assert_not_called()
        self.assertEqual(events[-1][0], "error")


class RequestTests(unittest.TestCase):
    def test_menu_offers_highlights(self):
        page = webapp.app.test_client().get("/").get_data(as_text=True)
        self.assertIn('value="highlights"> HTML Highlights', page)

    def test_missing_cli_is_reported_before_work_starts(self):
        with patch.object(webapp, "dependency_issues", return_value=[]), \
                patch.object(highlights, "_claude_path", return_value=None), \
                patch.object(ripper, "process") as process:
            response = webapp.app.test_client().post("/rip", json={"url": URL, "mode": "highlights"})
        self.assertEqual(response.status_code, 503)
        self.assertIn("Claude Code CLI", response.get_data(as_text=True))
        process.assert_not_called()

    def test_reports_open_in_the_browser(self):
        with TemporaryDirectory() as temp, patch.object(ripper, "OUTPUT_DIR", Path(temp)):
            (Path(temp) / "a.html").write_text("<p>hi</p>")
            response = webapp.app.test_client().get("/files/a.html")
            self.assertNotIn("attachment", response.headers.get("Content-Disposition", ""))
            response.close()


if __name__ == "__main__":
    unittest.main()
