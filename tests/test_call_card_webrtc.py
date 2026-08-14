from __future__ import annotations

import json
from pathlib import Path
import unittest


CARD_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "frontend"
    / "local-doorbell-call-card.js"
)


class CallCardWebRTCTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = CARD_PATH.read_text(encoding="ascii")

    def test_uses_home_assistant_webrtc_signaling(self) -> None:
        manifest = json.loads(
            (CARD_PATH.parents[1] / "manifest.json").read_text(encoding="ascii")
        )
        self.assertIn(
            f'const CARD_VERSION = "{manifest["version"]}";', self.source
        )
        self.assertIn('"camera/webrtc/get_client_config"', self.source)
        self.assertIn('"camera/webrtc/offer"', self.source)
        self.assertIn('"camera/webrtc/candidate"', self.source)

    def test_negotiates_receive_media_and_talkback(self) -> None:
        self.assertIn('direction: "sendonly"', self.source)
        self.assertGreaterEqual(self.source.count('direction: "recvonly"'), 2)
        self.assertIn("replaceTrack(track)", self.source)
        self.assertIn("replaceTrack(null)", self.source)

    def test_does_not_send_microphone_to_legacy_pcm_queue(self) -> None:
        self.assertNotIn("local_doorbell/talk_audio", self.source)
        self.assertNotIn("createScriptProcessor", self.source)
        self.assertNotIn("AudioContext", self.source)

    def test_closes_media_and_signaling_on_hangup(self) -> None:
        self.assertIn("peerConnection.close()", self.source)
        self.assertIn("await removeSubscription()", self.source)
        self.assertIn('callService("local_doorbell", "stop_talk")', self.source)
        self.assertIn("this._callRequestId += 1", self.source)
        self.assertIn('new Error("WebRTC session was closed")', self.source)

    def test_hangup_is_atomic_and_blocks_overlapping_answer(self) -> None:
        self.assertIn("this._hangupPending ||", self.source)
        self.assertIn('this._setState("ending")', self.source)
        self.assertIn("await this._stopWebRtc().catch", self.source)
        self.assertIn("HANGUP_SIGNALING_GRACE_MS", self.source)
        self.assertIn('this._setState("idle")', self.source)

    def test_retries_webrtc_without_restarting_the_device_session(self) -> None:
        self.assertIn("WEBRTC_MAX_ATTEMPTS = 2", self.source)
        self.assertIn("await this._startWebRtcWithRetry(requestId)", self.source)
        self.assertEqual(
            self.source.count(
                'callService("local_doorbell", "start_talk"'
            ),
            1,
        )
        self.assertIn("WEBRTC_CONNECT_TIMEOUT_MS = 8000", self.source)
        self.assertIn("await this._stopWebRtc()", self.source)
        self.assertIn("await this._delay(WEBRTC_RETRY_DELAY_MS)", self.source)
        self.assertNotIn(
            'callService("local_doorbell", "recycle_stream")', self.source
        )

    def test_microphone_requires_secure_context_and_has_hold_timeout(self) -> None:
        self.assertIn("window.isSecureContext", self.source)
        self.assertIn("MAX_TALK_HOLD_MS", self.source)
        self.assertIn("setPointerCapture", self.source)

    def test_notification_clear_target_is_configurable(self) -> None:
        self.assertIn("notification_service: null", self.source)
        self.assertIn("notification_tag: \"doorbell\"", self.source)
        self.assertIn("this._hass.services?.notify", self.source)
        self.assertIn(
            "configuredService ? [configuredService] : mobileServices",
            self.source,
        )
        self.assertIn("services.forEach((service) =>", self.source)
        self.assertNotIn("mobile_app_robs_new_phone", self.source)

    def test_preview_retry_state_is_reusable(self) -> None:
        self.assertIn("this._doorbellPreviewCheckScheduled = false", self.source)
        self.assertIn("this._doorbellPreviewLastCheckedUrl", self.source)
        self.assertIn("this._clearDoorbellPreviewTimers()", self.source)

    def test_pairing_panel_wraps_the_reusable_pairing_card(self) -> None:
        self.assertIn(
            "class LocalDoorbellPairingPanel extends HTMLElement", self.source
        )
        self.assertIn(
            'customElements.get("ha-panel-local-doorbell-pairing-card")',
            self.source,
        )
        self.assertIn(
            "<local-doorbell-pairing-card></local-doorbell-pairing-card>",
            self.source,
        )
        self.assertIn("this._card.hass = hass", self.source)

    def test_call_panel_wraps_and_configures_the_reusable_call_card(self) -> None:
        self.assertIn(
            "class LocalDoorbellCallPanel extends HTMLElement", self.source
        )
        self.assertIn(
            'customElements.get("ha-panel-local-doorbell-call-card")',
            self.source,
        )
        self.assertIn(
            "<local-doorbell-call-card></local-doorbell-call-card>",
            self.source,
        )
        self.assertIn('camera_entity: this._findEntity(', self.source)
        self.assertIn('"camera.local_doorbell_camera"', self.source)


if __name__ == "__main__":
    unittest.main()
