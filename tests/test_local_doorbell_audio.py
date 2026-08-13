from __future__ import annotations

import base64
import importlib.util
from pathlib import Path
import unittest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "audio.py"
)
SPEC = importlib.util.spec_from_file_location("local_doorbell_audio", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
AUDIO = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIO)


class DecodeAudioChunkTest(unittest.TestCase):
    def test_accepts_complete_pcm_frames(self) -> None:
        raw = bytes(range(256)) * 5
        encoded = base64.b64encode(raw).decode("ascii")

        self.assertEqual(AUDIO.decode_audio_chunk(encoded), raw)

    def test_rejects_invalid_base64(self) -> None:
        with self.assertRaisesRegex(ValueError, "valid base64"):
            AUDIO.decode_audio_chunk("%%%")

    def test_rejects_empty_audio(self) -> None:
        with self.assertRaisesRegex(ValueError, "empty"):
            AUDIO.decode_audio_chunk("")

    def test_rejects_partial_pcm_frame(self) -> None:
        encoded = base64.b64encode(b"\0" * 639).decode("ascii")

        with self.assertRaisesRegex(ValueError, "whole 640-byte"):
            AUDIO.decode_audio_chunk(encoded)

    def test_rejects_oversized_audio(self) -> None:
        encoded = base64.b64encode(b"\0" * 64_640).decode("ascii")

        with self.assertRaisesRegex(ValueError, "64000-byte limit"):
            AUDIO.decode_audio_chunk(encoded)


if __name__ == "__main__":
    unittest.main()
