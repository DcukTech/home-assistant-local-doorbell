from __future__ import annotations

import asyncio
import datetime
import importlib.util
import ipaddress
from pathlib import Path
import sys
import tempfile
import unittest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "cmd.py"
)
SPEC = importlib.util.spec_from_file_location("local_doorbell_cmd", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
CMD = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = CMD
SPEC.loader.exec_module(CMD)


class RecordingCmdServer(CMD.CmdServer):
    def __init__(self, results: list[bool] | None = None) -> None:
        super().__init__()
        self.messages: list[dict] = []
        self.results = iter(results or [])

    async def _send_to_newest(self, payload: dict) -> bool:
        self.messages.append(payload)
        return next(self.results, True)


class RecordingWriter:
    def __init__(self, *, fail_drain: bool = False) -> None:
        self.messages: list[bytes] = []
        self.closed = False
        self.fail_drain = fail_drain

    def write(self, message: bytes) -> None:
        self.messages.append(message)

    async def drain(self) -> None:
        if self.fail_drain:
            raise ConnectionError("test send failure")

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass

    def get_extra_info(self, name: str):
        if name == "peername":
            return ("192.168.1.250", 12345)
        if name == "sockname":
            return ("192.168.1.1", 8891)
        return None


class CmdServerTest(unittest.IsolatedAsyncioTestCase):
    def test_registration_origin_preserves_nonstandard_port(self) -> None:
        self.assertEqual(
            CMD.build_registration_origin("192.168.1.1", 9443),
            "https://192.168.1.1:9443",
        )
        self.assertEqual(
            CMD.build_registration_origin("ha.local", 443),
            "https://ha.local",
        )

    async def test_endpoint_payload_uses_complete_normalized_origin(self) -> None:
        server = RecordingCmdServer()
        self.assertTrue(await server.set_server_endpoint(" HTTPS://HA.Local:9443/ "))
        self.assertEqual(
            server.messages,
            [{"what": CMD.WHAT_SET_WOW_IP, "server_url": "https://ha.local:9443"}],
        )

    async def test_endpoint_payload_rejects_unsafe_origins(self) -> None:
        server = RecordingCmdServer()
        for origin in (
            "http://ha.local:9443",
            "https://ha.local:9443/path",
            "https://user:password@ha.local:9443",
            "https://ha_local:9443",
            "https://ha.local:99999",
        ):
            with self.subTest(origin=origin):
                with self.assertRaises(ValueError):
                    await server.set_server_endpoint(origin)
        self.assertEqual(server.messages, [])

    async def test_bounded_session_orders_start_then_hold(self) -> None:
        server = RecordingCmdServer()
        self.assertTrue(await server.start_bounded_session(75))
        self.assertEqual(
            server.messages,
            [
                {"what": CMD.WHAT_SESSION_START},
                {"what": CMD.WHAT_MAINTENANCE_HOLD, "seconds": 75},
            ],
        )
        server._cancel_auto_release()

    async def test_bounded_session_stops_if_hold_fails(self) -> None:
        server = RecordingCmdServer([True, False, True])
        self.assertFalse(await server.start_bounded_session(60))
        self.assertEqual(
            server.messages,
            [
                {"what": CMD.WHAT_SESSION_START},
                {"what": CMD.WHAT_MAINTENANCE_HOLD, "seconds": 60},
                {"what": CMD.WHAT_SESSION_STOP},
            ],
        )

    async def test_rapid_reconnect_cancels_stop_and_reuses_session(self) -> None:
        server = RecordingCmdServer()
        self.assertTrue(await server.start_bounded_session(60))
        self.assertTrue(await server.defer_session_stop(0.05))
        pending_stop = server._session_stop_task

        self.assertTrue(await server.start_bounded_session(60))
        await asyncio.sleep(0.06)

        self.assertTrue(pending_stop.cancelled())
        self.assertEqual(
            server.messages,
            [
                {"what": CMD.WHAT_SESSION_START},
                {"what": CMD.WHAT_MAINTENANCE_HOLD, "seconds": 60},
                {"what": CMD.WHAT_MAINTENANCE_HOLD, "seconds": 60},
            ],
        )
        server._cancel_auto_release()

    async def test_deferred_stop_sends_once_and_marks_cooldown(self) -> None:
        server = RecordingCmdServer()
        self.assertTrue(await server.start_bounded_session(60))
        self.assertTrue(await server.defer_session_stop(0.01))

        await asyncio.sleep(0.03)

        self.assertFalse(server._session_active)
        self.assertIsNotNone(server._last_session_stop_at)
        self.assertEqual(
            server.messages,
            [
                {"what": CMD.WHAT_SESSION_START},
                {"what": CMD.WHAT_MAINTENANCE_HOLD, "seconds": 60},
                {"what": CMD.WHAT_SESSION_STOP},
            ],
        )

    async def test_inactive_session_rejects_duplicate_deferred_stop(self) -> None:
        server = RecordingCmdServer()
        self.assertTrue(await server.start_bounded_session(60))
        self.assertTrue(await server.defer_session_stop(0.01))
        stop_task = server._session_stop_task
        self.assertIsNotNone(stop_task)
        await stop_task

        self.assertFalse(await server.defer_session_stop(0.01))
        await asyncio.sleep(0.03)

        self.assertEqual(
            [message["what"] for message in server.messages],
            [
                CMD.WHAT_SESSION_START,
                CMD.WHAT_MAINTENANCE_HOLD,
                CMD.WHAT_SESSION_STOP,
            ],
        )

    async def test_session_stop_cancels_polls_and_closes_command_socket(self) -> None:
        server = CMD.CmdServer(status_poll_interval=0.01)
        writer = RecordingWriter()
        peer = CMD._Peer(writer=writer)
        server._peers[writer] = peer
        server._session_active = True
        peer.poll_task = asyncio.create_task(server._status_poll_loop(writer, peer))

        await asyncio.sleep(0.025)
        self.assertTrue(await server.session_stop())
        writes_after_stop = len(writer.messages)
        await asyncio.sleep(0.03)

        payloads = [
            CMD.json.loads(message.decode()) for message in writer.messages
        ]
        self.assertEqual(payloads[-1], {"what": CMD.WHAT_SESSION_STOP})
        self.assertEqual(len(writer.messages), writes_after_stop)
        self.assertTrue(writer.closed)
        self.assertEqual(server.status().connections, 0)
        self.assertFalse(server._session_active)

    async def test_session_stop_closes_dead_command_socket(self) -> None:
        server = CMD.CmdServer()
        writer = RecordingWriter(fail_drain=True)
        server._peers[writer] = CMD._Peer(writer=writer)
        server._session_active = True

        self.assertFalse(await server.session_stop())

        self.assertTrue(writer.closed)
        self.assertEqual(server.status().connections, 0)
        self.assertFalse(server._session_active)

    async def test_idle_command_connection_is_bounded(self) -> None:
        server = CMD.CmdServer(
            status_poll_interval=0,
            idle_connection_timeout=0.01,
        )
        writer = RecordingWriter()
        server._peers[writer] = CMD._Peer(writer=writer)

        server._arm_idle_connection_timeout()
        await asyncio.sleep(0.03)

        payloads = [
            CMD.json.loads(message.decode()) for message in writer.messages
        ]
        self.assertEqual(payloads, [{"what": CMD.WHAT_SESSION_STOP}])
        self.assertTrue(writer.closed)
        self.assertEqual(server.status().connections, 0)

    async def test_session_start_cancels_idle_connection_timeout(self) -> None:
        server = RecordingCmdServer()
        server._idle_connection_timeout = 0.01
        writer = RecordingWriter()
        server._peers[writer] = CMD._Peer(writer=writer)
        server._arm_idle_connection_timeout()

        self.assertTrue(await server.start_bounded_session(60))
        await asyncio.sleep(0.03)

        self.assertEqual(
            [message["what"] for message in server.messages],
            [CMD.WHAT_SESSION_START, CMD.WHAT_MAINTENANCE_HOLD],
        )
        self.assertFalse(writer.closed)
        await server.stop()

    async def test_real_stop_allows_immediate_restart(self) -> None:
        """No artificial delay between a real stop and a fresh restart.

        A cooldown sleep here was removed on request (2026-08-07, no
        documented firmware requirement for it) -- a real Answer landing
        right after a stop must not be made to wait on our own account.
        """
        server = RecordingCmdServer()
        self.assertTrue(await server.start_bounded_session(60))
        self.assertTrue(await server.session_stop())

        loop = asyncio.get_running_loop()
        started_at = loop.time()
        self.assertTrue(await server.start_bounded_session(60))
        self.assertLess(loop.time() - started_at, 0.2)
        self.assertEqual(
            [message["what"] for message in server.messages],
            [
                CMD.WHAT_SESSION_START,
                CMD.WHAT_MAINTENANCE_HOLD,
                CMD.WHAT_SESSION_STOP,
                CMD.WHAT_SESSION_START,
                CMD.WHAT_MAINTENANCE_HOLD,
            ],
        )
        server._cancel_auto_release()

    def test_restart_cooldown_constant_is_gone(self) -> None:
        self.assertFalse(hasattr(CMD, "SESSION_RESTART_COOLDOWN_SECONDS"))

    async def test_new_hold_replaces_old_auto_release(self) -> None:
        server = RecordingCmdServer()
        await server.maintenance_hold(1)
        old_handle = server._release_handle
        await server.maintenance_hold(2)
        self.assertTrue(old_handle.cancelled())
        self.assertIsNot(server._release_handle, old_handle)
        server._cancel_auto_release()

    async def test_non_releasing_hold_cancels_old_auto_release(self) -> None:
        server = RecordingCmdServer()
        await server.maintenance_hold(1)
        old_handle = server._release_handle
        await server.maintenance_hold(2, auto_release=False)
        self.assertTrue(old_handle.cancelled())
        self.assertIsNone(server._release_handle)


class CertificateTest(unittest.TestCase):
    def test_registration_host_prefers_home_assistant_internal_url(self) -> None:
        self.assertEqual(
            CMD.derive_registration_host(
                "http://192.168.1.1:8123", "192.168.1.101"
            ),
            "192.168.1.1",
        )

    def test_ip_certificate_is_reused_then_rotated_for_new_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cert_path = root / "cmd_cert.pem"
            key_path = root / "cmd_key.pem"

            CMD.ensure_self_signed_cert(cert_path, key_path, "192.168.1.1")
            first = x509.load_pem_x509_certificate(cert_path.read_bytes())
            self.assertEqual(len(first.extensions), 3)
            with self.assertRaises(x509.ExtensionNotFound):
                first.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            basic_constraints = first.extensions.get_extension_for_class(
                x509.BasicConstraints
            )
            self.assertTrue(basic_constraints.critical)
            self.assertTrue(basic_constraints.value.ca)
            self.assertIsNone(basic_constraints.value.path_length)
            subject_key_identifier = first.extensions.get_extension_for_class(
                x509.SubjectKeyIdentifier
            )
            authority_key_identifier = first.extensions.get_extension_for_class(
                x509.AuthorityKeyIdentifier
            )
            expected_key_identifier = x509.SubjectKeyIdentifier.from_public_key(
                first.public_key()
            ).digest
            self.assertFalse(subject_key_identifier.critical)
            self.assertFalse(authority_key_identifier.critical)
            self.assertEqual(subject_key_identifier.value.digest, expected_key_identifier)
            self.assertEqual(
                authority_key_identifier.value.key_identifier, expected_key_identifier
            )

            CMD.ensure_self_signed_cert(cert_path, key_path, "192.168.1.1")
            reused = x509.load_pem_x509_certificate(cert_path.read_bytes())
            self.assertEqual(reused.serial_number, first.serial_number)

            CMD.ensure_self_signed_cert(cert_path, key_path, "192.168.1.2")
            rotated = x509.load_pem_x509_certificate(cert_path.read_bytes())
            self.assertNotEqual(rotated.serial_number, first.serial_number)
            self.assertEqual(
                rotated.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value,
                "192.168.1.2",
            )
            with self.assertRaises(x509.ExtensionNotFound):
                rotated.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            self.assertTrue((root / "cmd_cert.pem.pre_identity_rotation").exists())
            self.assertTrue((root / "cmd_key.pem.pre_identity_rotation").exists())

    def test_matching_identity_with_extra_san_extension_is_rotated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cert_path = root / "cmd_cert.pem"
            key_path = root / "cmd_key.pem"
            common_name = "192.168.1.1"
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            name = x509.Name(
                [x509.NameAttribute(NameOID.COMMON_NAME, common_name)]
            )
            now = datetime.datetime.now(datetime.timezone.utc)
            incomplete = (
                x509.CertificateBuilder()
                .subject_name(name)
                .issuer_name(name)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - datetime.timedelta(days=1))
                .not_valid_after(now + datetime.timedelta(days=3650))
                .add_extension(
                    x509.SubjectKeyIdentifier.from_public_key(key.public_key()),
                    critical=False,
                )
                .add_extension(
                    x509.AuthorityKeyIdentifier.from_issuer_public_key(
                        key.public_key()
                    ),
                    critical=False,
                )
                .add_extension(
                    x509.BasicConstraints(ca=True, path_length=None),
                    critical=True,
                )
                .add_extension(
                    x509.SubjectAlternativeName(
                        [x509.IPAddress(ipaddress.ip_address(common_name))]
                    ),
                    critical=False,
                )
                .sign(key, hashes.SHA256())
            )
            cert_path.write_bytes(incomplete.public_bytes(serialization.Encoding.PEM))
            key_path.write_bytes(
                key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.TraditionalOpenSSL,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            )

            CMD.ensure_self_signed_cert(cert_path, key_path, common_name)

            rotated = x509.load_pem_x509_certificate(cert_path.read_bytes())
            self.assertNotEqual(rotated.serial_number, incomplete.serial_number)
            self.assertTrue(
                rotated.extensions.get_extension_for_class(
                    x509.BasicConstraints
                ).value.ca
            )
            self.assertEqual(len(rotated.extensions), 3)
            with self.assertRaises(x509.ExtensionNotFound):
                rotated.extensions.get_extension_for_class(x509.SubjectAlternativeName)
            self.assertTrue((root / "cmd_cert.pem.pre_identity_rotation").exists())
            self.assertTrue((root / "cmd_key.pem.pre_identity_rotation").exists())


if __name__ == "__main__":
    unittest.main()
