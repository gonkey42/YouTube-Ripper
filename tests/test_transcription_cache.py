import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import transcription
from media_types import TranscriptionOptions


class MlxCacheLimitTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.mx = Mock()
        self.mx.set_cache_limit.side_effect = self._set_limit
        self.mx.clear_cache.side_effect = lambda: self.calls.append("clear_cache")
        self.mlx = Mock()
        self.mlx.transcribe.side_effect = self._inference
        holder = SimpleNamespace(model=None, model_path=None)
        patches = [
            patch.dict(sys.modules, {
                "mlx": SimpleNamespace(core=self.mx),
                "mlx.core": self.mx,
                "mlx_whisper": self.mlx,
                "mlx_whisper.transcribe": SimpleNamespace(ModelHolder=holder),
            }),
            patch.dict("os.environ", {}, clear=True),
            patch.object(transcription.platform, "system", return_value="Darwin"),
            patch.object(transcription.platform, "machine", return_value="arm64"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _set_limit(self, limit):
        self.calls.append(("set_cache_limit", limit))
        return 0 if limit == transcription.MLX_CACHE_LIMIT_BYTES else transcription.MLX_CACHE_LIMIT_BYTES

    def _inference(self, *args, **kwargs):
        self.calls.append("transcribe")
        return {"segments": [{"start": 0.0, "end": 1.0, "text": "Hi."}], "language": "en"}

    def test_limit_is_set_before_inference_and_restored_after_release(self):
        transcription.transcribe(Path("audio.m4a"), TranscriptionOptions())
        self.assertEqual(self.calls, [
            ("set_cache_limit", transcription.MLX_CACHE_LIMIT_BYTES),
            "transcribe",
            "clear_cache",
            ("set_cache_limit", 0),
        ])

    def test_limit_is_restored_when_inference_fails(self):
        self.mlx.transcribe.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            transcription.transcribe(Path("audio.m4a"), TranscriptionOptions())
        self.assertEqual(self.calls[-1], ("set_cache_limit", 0))

    def test_failure_to_set_limit_does_not_stop_transcription(self):
        self.mx.set_cache_limit.side_effect = AttributeError("old mlx")
        result = transcription.transcribe(Path("audio.m4a"), TranscriptionOptions())
        self.assertEqual(result.segments[0].text, "Hi.")
        self.assertEqual(self.mx.set_cache_limit.call_count, 1)


if __name__ == "__main__":
    unittest.main()
