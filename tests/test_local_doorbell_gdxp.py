from __future__ import annotations

import importlib.util
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "gdxp.py"
)
SPEC = importlib.util.spec_from_file_location("local_doorbell_gdxp", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
GDXP = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = GDXP
SPEC.loader.exec_module(GDXP)


class GdxpResponseTest(unittest.TestCase):
    def test_new_server_reports_not_listening(self) -> None:
        status = GDXP.GdxpServer(port=443).status()
        self.assertFalse(status.listening)
        self.assertEqual(status.port, 443)
        self.assertFalse(status.ota_armed)

    def test_check_response_uses_supplied_native_endpoints(self) -> None:
        content = GDXP.build_check_server_ip_response(
            "192.168.50.10", 8891, 9307
        )["content"]
        self.assertEqual(content["cmd_servers"][0]["ip"], "192.168.50.10")
        self.assertEqual(content["cmd_servers"][0]["tls_port"], 8891)
        self.assertEqual(
            content["tcp_xor_servers"],
            [{"ip": "192.168.50.10", "port": 9307}],
        )
        self.assertEqual(
            content["push_servers_https"],
            ["https://192.168.50.10:9443"],
        )

    def test_all_local_runtime_endpoints_use_supplied_address(self) -> None:
        ip = "10.20.30.40"
        content = GDXP.build_check_server_ip_response(
            ip, 18891, 19307, 19443
        )["content"]

        self.assertEqual(content["cmd_servers"][0]["ip"], ip)
        self.assertEqual(content["cmd_servers"][0]["tls_port"], 18891)
        self.assertEqual(content["p2p_encrypt_servers"][0]["ip"], ip)
        self.assertEqual(content["p2p_servers"][0]["ip"], ip)
        self.assertEqual(content["reverse_proxy_servers"][0]["ip"], ip)
        self.assertEqual(content["stun_servers"][0]["ip"], ip)
        self.assertEqual(content["tcp_servers"][0]["ip"], ip)
        self.assertEqual(content["tcp_servers"][0]["xor_port"], 19307)
        self.assertEqual(content["tcp_xor_servers"], [{"ip": ip, "port": 19307}])
        self.assertEqual(content["udp_servers"][0]["ip"], ip)
        self.assertEqual(content["push_servers"], [f"http://{ip}:58720"])
        self.assertEqual(content["push_servers_https"], [f"https://{ip}:19443"])

        serialized = repr(content)
        self.assertNotIn("192.168.1.101", serialized)
        self.assertNotIn("api.v2.gdxp.com", serialized)
        self.assertNotIn("push.gdxp.com", serialized)

    def test_standard_https_registration_port_is_omitted_from_url(self) -> None:
        content = GDXP.build_check_server_ip_response(
            "192.168.50.10", 8891, 9307, 443
        )["content"]
        self.assertEqual(
            content["push_servers_https"], ["https://192.168.50.10"]
        )

    def test_registration_response_does_not_move_bootstrap_url(self) -> None:
        content = GDXP.build_dev_register_qr_response(
            "10.20.30.40", 8891, 9307, 9443
        )["content"][0]
        self.assertEqual(content["ip"], "10.20.30.40")
        self.assertEqual(
            content["push_servers_https"], ["https://10.20.30.40:9443"]
        )
        self.assertNotIn("api_server", content)
        self.assertNotIn("bootstrap_url", content)

    def test_wire_response_matches_working_http_10_profile(self) -> None:
        payload = {"resultCode": 0, "msg": "", "content": {"ip": "192.168.1.1"}}
        response = GDXP._encode_http_response(payload, now=0)
        header, body = response.split(b"\r\n\r\n", 1)

        self.assertTrue(header.startswith(b"HTTP/1.0 200 OK\r\n"))
        self.assertIn(b"\r\nContent-Type: application/json\r\n", header)
        self.assertNotIn(b"charset=", header)
        self.assertIn(f"Content-Length: {len(body)}".encode(), header)
        self.assertEqual(json.loads(body), payload)

    def test_request_parser_accepts_device_style_get_and_post(self) -> None:
        get_header = (
            b"GET /device_check/doorbell HTTP/1.1\r\nHost: 192.168.1.1\r\n\r\n"
        )
        post_header = (
            b"POST /device_replenish_v3/doorbell HTTP/1.0\r\n"
            b"Content-Length: 12\r\n\r\n"
        )

        self.assertEqual(GDXP._request_path(get_header), "/device_check/doorbell")
        self.assertEqual(
            GDXP._request_path(post_header), "/device_replenish_v3/doorbell"
        )
        self.assertEqual(GDXP._content_length(get_header), 0)
        self.assertEqual(GDXP._content_length(post_header), 12)

    def test_hash_pinned_ota_is_claimed_exactly_once(self) -> None:
        payload = b"signed-test-ota"
        digest = hashlib.sha256(payload).hexdigest()
        server = GDXP.GdxpServer()
        path = server.arm_ota(payload, "firmware.bin", digest, ttl_seconds=60)

        status = server.status()
        self.assertTrue(status.ota_armed)
        self.assertEqual(status.ota_size, len(payload))
        self.assertEqual(status.ota_sha256, digest)
        self.assertNotIn(path, repr(status))

        artifact = server._claim_ota(path)
        self.assertIsNotNone(artifact)
        self.assertIsNone(server._claim_ota(path))
        self.assertFalse(server.status().ota_armed)

        response = GDXP._encode_ota_response(artifact, now=0)
        header, body = response.split(b"\r\n\r\n", 1)
        self.assertTrue(header.startswith(b"HTTP/1.0 200 OK"))
        self.assertIn(f"Content-Length: {len(payload)}".encode(), header)
        self.assertIn(digest.encode(), header)
        self.assertEqual(body, payload)

    def test_pairing_secret_expires_and_valid_claim_is_consumed_once(self) -> None:
        server = GDXP.GdxpServer()
        with patch.object(GDXP.time, "monotonic", return_value=100.0):
            token = server.arm_pairing(ttl_seconds=60)

        self.assertRegex(token, r"^[a-z0-9]{8}$")
        fields = ["doorbell", token, "chipdid", "1.2.3", "4.5.6", "500"]
        signature = hashlib.md5(
            ("/".join(fields) + GDXP.PAIRING_SIGNATURE_SALT).encode("ascii"),
            usedforsecurity=False,
        ).hexdigest()
        path = f"{GDXP.PAIRING_PATH_PREFIX}{'/'.join((*fields, signature))}"

        with patch.object(GDXP.time, "monotonic", return_value=159.0):
            self.assertEqual(server._claim_pairing(path), ("doorbell", "chipdid"))
            self.assertIsNone(server._claim_pairing(path))
            self.assertFalse(server.status().pairing_armed)

        with patch.object(GDXP.time, "monotonic", return_value=200.0):
            expired_token = server.arm_pairing(ttl_seconds=30)
        expired_fields = [
            "doorbell",
            expired_token,
            "chipdid",
            "1.2.3",
            "4.5.6",
            "500",
        ]
        expired_signature = hashlib.md5(
            ("/".join(expired_fields) + GDXP.PAIRING_SIGNATURE_SALT).encode("ascii"),
            usedforsecurity=False,
        ).hexdigest()
        expired_path = (
            f"{GDXP.PAIRING_PATH_PREFIX}"
            f"{'/'.join((*expired_fields, expired_signature))}"
        )
        with patch.object(GDXP.time, "monotonic", return_value=230.0):
            self.assertIsNone(server._claim_pairing(expired_path))
            self.assertFalse(server.status().pairing_armed)

    def test_local_ota_loader_rejects_hash_mismatch_and_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            payload = b"ota-package"
            (root / "firmware.bin").write_bytes(payload)
            digest = hashlib.sha256(payload).hexdigest()
            loaded, filename, actual = GDXP.load_ota_artifact(
                root, "firmware.bin", digest
            )
            self.assertEqual(loaded, payload)
            self.assertEqual(filename, "firmware.bin")
            self.assertEqual(actual, digest)

            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                GDXP.load_ota_artifact(root, "firmware.bin", "0" * 64)
            with self.assertRaisesRegex(ValueError, "stay inside"):
                GDXP.load_ota_artifact(root, "../firmware.bin", digest)


if __name__ == "__main__":
    unittest.main()
