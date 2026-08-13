from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "api.py"
)
SPEC = importlib.util.spec_from_file_location("local_doorbell_api", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
API = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = API
SPEC.loader.exec_module(API)


class RtspReadyTest(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_successful_describe(self) -> None:
        attempts = 0

        async def probe(_url: str) -> bool:
            nonlocal attempts
            attempts += 1
            return attempts == 3

        original_probe = API._rtsp_stream_ready
        original_interval = API.RTSP_PROBE_INTERVAL_SECONDS
        API._rtsp_stream_ready = probe
        API.RTSP_PROBE_INTERVAL_SECONDS = 0
        self.addCleanup(setattr, API, "_rtsp_stream_ready", original_probe)
        self.addCleanup(
            setattr,
            API,
            "RTSP_PROBE_INTERVAL_SECONDS",
            original_interval,
        )

        self.assertTrue(
            await API.wait_for_rtsp_ready("rtsp://192.0.2.1:8554/live", 0.1)
        )
        self.assertEqual(attempts, 3)


if __name__ == "__main__":
    unittest.main()
