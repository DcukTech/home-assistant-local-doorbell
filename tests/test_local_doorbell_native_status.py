from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, patch


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "native_status.py"
)
SPEC = importlib.util.spec_from_file_location(
    "local_doorbell_native_status", MODULE_PATH
)
assert SPEC is not None and SPEC.loader is not None
NATIVE_STATUS = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = NATIVE_STATUS
SPEC.loader.exec_module(NATIVE_STATUS)


def cmd_status(**overrides):
    values = {
        "listening": True,
        "port": 8891,
        "connections": 1,
        "peers": ("192.168.1.250",),
        "last_peer": "192.168.1.250",
        "last_device_status": {
            "what": 131087,
            "info": {"ring_count": 4, "rssi": -55},
        },
        "last_device_status_at": 1785585600.0,
        "connection_generation": 3,
        "last_device_status_generation": 3,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def wow_status(**overrides):
    values = {
        "listening": True,
        "port": 9307,
        "connections": 1,
        "peers": ("192.168.1.250",),
        "reports": 8,
        "last_report_at": 1785585600.0,
        "wakes": 2,
        "last_wake_sent_at": 1785585500.0,
        "verified_pir_generation": 1,
        "last_verified_pir_at": 1785585400.0,
        "last_verified_pir_source": "status_probe",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class NativeStatusTest(unittest.TestCase):
    def test_builds_entity_contract_without_pc_api(self) -> None:
        result = NATIVE_STATUS.build_native_status(
            cmd_status(),
            wow_status(),
            {
                "service": "m500-native",
                "video_source": True,
                "audio_source": True,
                "talk_peer": True,
            },
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["device"]["info"]["ring_count"], 4)
        self.assertTrue(result["stream"]["viewer"]["running"])
        self.assertEqual(
            result["stream"]["sidecar"]["rtsp_av_url"],
            "rtsp://192.168.1.250:8554/live",
        )
        self.assertEqual(result["native"]["wow"]["wakes"], 2)
        self.assertEqual(result["native"]["command"]["connection_generation"], 3)
        self.assertEqual(result["native"]["wow"]["verified_pir_generation"], 1)

    def test_sleeping_device_keeps_url_but_is_not_running(self) -> None:
        result = NATIVE_STATUS.build_native_status(
            cmd_status(connections=0, peers=(), last_peer=None), wow_status(), {}
        )
        self.assertFalse(result["stream"]["viewer"]["running"])
        self.assertEqual(
            result["stream"]["sidecar"]["snapshot_url"],
            "http://192.168.1.250:8080/snapshot.jpg",
        )

    def test_owned_session_keeps_camera_on_during_status_gap(self) -> None:
        result = NATIVE_STATUS.build_native_status(
            cmd_status(), wow_status(), {}, session_expected=True
        )

        self.assertTrue(result["stream"]["viewer"]["running"])
        self.assertFalse(
            result["stream"]["sidecar"]["listeners"]["native_rtsp_8554"]
        )

    def test_no_known_device_does_not_invent_an_address(self) -> None:
        result = NATIVE_STATUS.build_native_status(
            cmd_status(
                connections=0,
                peers=(),
                last_peer=None,
                last_device_status=None,
                last_device_status_at=None,
            ),
            wow_status(connections=0, peers=()),
            {},
        )
        self.assertFalse(result["device"]["available"])
        self.assertNotIn("rtsp_av_url", result["stream"]["sidecar"])


class NativeStatusProviderTest(unittest.IsolatedAsyncioTestCase):
    async def test_bounded_fallback_probe_uses_wow_peer(self) -> None:
        command = SimpleNamespace(
            status=lambda: cmd_status(connections=0, peers=(), last_peer=None)
        )
        wow = SimpleNamespace(status=lambda: wow_status())
        provider = NATIVE_STATUS.NativeStatusProvider(None, command, wow)
        provider._fetch_media_status = AsyncMock(
            return_value={
                "service": "m500-native",
                "video_source": True,
                "audio_source": True,
                "talk_peer": True,
            }
        )

        sleeping = await provider.async_status()
        provider._fetch_media_status.assert_not_awaited()
        self.assertFalse(sleeping["stream"]["viewer"]["running"])

        provider.mark_media_active(30)
        active = await provider.async_status()
        provider._fetch_media_status.assert_awaited_once_with("192.168.1.250")
        self.assertTrue(active["stream"]["viewer"]["running"])

        provider.clear_media_active()
        provider._fetch_media_status.reset_mock()
        stopped = await provider.async_status()
        provider._fetch_media_status.assert_not_awaited()
        self.assertFalse(stopped["stream"]["viewer"]["running"])

    async def test_bounded_session_latch_survives_transient_probe_failure(self) -> None:
        command = SimpleNamespace(status=lambda: cmd_status())
        wow = SimpleNamespace(status=lambda: wow_status())
        provider = NATIVE_STATUS.NativeStatusProvider(None, command, wow)
        provider._fetch_media_status = AsyncMock(return_value={})

        provider.mark_media_active(30)
        active = await provider.async_status()

        self.assertTrue(provider.media_active)
        self.assertTrue(active["stream"]["viewer"]["running"])
        provider._fetch_media_status.assert_awaited_once_with("192.168.1.250")

    async def test_media_readiness_waits_for_all_http_status_peers(self) -> None:
        provider = NATIVE_STATUS.NativeStatusProvider(None, None, None)
        provider._fetch_media_status = AsyncMock(
            side_effect=[
                {"service": "m500-native", "video_source": True},
                {
                    "service": "m500-native",
                    "video_source": True,
                    "audio_source": True,
                    "talk_peer": True,
                },
            ]
        )

        with patch.object(
            NATIVE_STATUS,
            "NATIVE_MEDIA_READY_INTERVAL_SECONDS",
            0,
        ):
            ready = await provider.async_wait_for_media_ready(
                "192.168.1.250", timeout_seconds=0.1
            )

        self.assertTrue(ready)
        self.assertEqual(provider._fetch_media_status.await_count, 2)

    async def test_media_readiness_never_probes_rtsp(self) -> None:
        provider = NATIVE_STATUS.NativeStatusProvider(None, None, None)
        provider._fetch_media_status = AsyncMock(
            return_value={
                "service": "m500-native",
                "video_source": True,
                "audio_source": True,
                "talk_peer": True,
            }
        )

        self.assertTrue(
            await provider.async_wait_for_media_ready("192.168.1.250", 0.1)
        )
        provider._fetch_media_status.assert_awaited_once_with("192.168.1.250")


if __name__ == "__main__":
    unittest.main()
