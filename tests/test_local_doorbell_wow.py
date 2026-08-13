from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import time
import unittest


MODULE_PATH = (
    Path(__file__).parents[1]
    / "custom_components"
    / "local_doorbell"
    / "wow.py"
)
SPEC = importlib.util.spec_from_file_location("local_doorbell_wow", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
WOW = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = WOW
SPEC.loader.exec_module(WOW)


def build_report(counter: int = 0xA7) -> bytes:
    body = (
        b'{"what":131081,"state":2,"mode":3,"no_reply":1,'
        b'"uid":"EKDB_TEST"}'
    )
    body += b" " * (WOW.WOW_REPORT_BYTES - 12 - len(body))
    plain = WOW.WOW_FRAME_FIXED + bytes((counter, 0x67)) + body
    return WOW.wow_crypt(plain)


class WowProtocolTest(unittest.TestCase):
    def test_cipher_round_trip(self) -> None:
        raw = bytes(range(255))
        self.assertEqual(WOW.wow_crypt(WOW.wow_crypt(raw)), raw)

    def test_real_ack_matches_vendor_transformation(self) -> None:
        report = build_report()
        reply = WOW.build_real_ack(report)
        self.assertEqual(len(reply), 180)
        self.assertEqual(reply[:10], report[:10])
        self.assertEqual(reply[10], (report[10] + 1) & 0xFF)
        self.assertEqual(reply[11:-1], report[11:])
        self.assertEqual(reply[-1], 0x5F)

    def test_wake_packet_matches_validated_capture(self) -> None:
        self.assertEqual(
            WOW.build_wake_packet().hex(),
            "4b547e4a265d3b6a504f1000115328394214626f5848147e480a",
        )

    def test_rejects_invalid_report(self) -> None:
        with self.assertRaisesRegex(ValueError, "valid 179-byte"):
            WOW.build_real_ack(b"not a report")

    def test_extracts_fragmented_and_coalesced_reports(self) -> None:
        first = build_report(0xA7)
        second = build_report(0xA8)
        buffer = bytearray(first[:80])
        self.assertEqual(WOW.extract_wow_messages(buffer), [])
        buffer.extend(first[80:] + second)
        self.assertEqual(WOW.extract_wow_messages(buffer), [first, second])
        self.assertEqual(buffer, b"")


class WowServerTest(unittest.IsolatedAsyncioTestCase):
    async def test_ack_and_wake_over_live_connection(self) -> None:
        server = WOW.WowServer(host="127.0.0.1", port=0)
        await server.start()
        socket = server._server.sockets[0]
        port = socket.getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0)

        self.assertIsNone(server.status().last_report_at)

        report = build_report()
        writer.write(report)
        await writer.drain()
        self.assertEqual(await reader.readexactly(180), WOW.build_real_ack(report))
        first_report_at = server.status().last_report_at
        self.assertIsNotNone(first_report_at)
        self.assertLessEqual(abs(time.time() - first_report_at), 5)
        self.assertEqual(await server.wake(), 1)
        self.assertEqual(await reader.readexactly(26), WOW.build_wake_packet())

        writer.write(build_report(0xA8))
        await writer.drain()
        self.assertEqual(
            await reader.readexactly(180), WOW.build_real_ack(build_report(0xA8))
        )
        self.assertEqual(server.status().reports, 2)
        self.assertGreaterEqual(server.status().last_report_at, first_report_at)
        self.assertEqual(server.status().wake_requests, 1)
        self.assertFalse(server.status().wake_pending)

        writer.close()
        await writer.wait_closed()
        await server.stop()

    async def test_new_connection_replaces_stale_writer_from_same_peer(self) -> None:
        server = WOW.WowServer(host="127.0.0.1", port=0)
        await server.start()
        socket = server._server.sockets[0]
        port = socket.getsockname()[1]

        first_reader, first_writer = await asyncio.open_connection(
            "127.0.0.1", port
        )
        await asyncio.sleep(0)
        self.assertEqual(server.status().connections, 1)

        second_reader, second_writer = await asyncio.open_connection(
            "127.0.0.1", port
        )
        for _ in range(20):
            if server.status().connections == 1 and first_reader.at_eof():
                break
            await asyncio.sleep(0)

        self.assertEqual(server.status().connections, 1)
        self.assertEqual(await asyncio.wait_for(first_reader.read(1), 1), b"")
        self.assertEqual(await server.wake(), 1)
        self.assertEqual(
            await second_reader.readexactly(26), WOW.build_wake_packet()
        )
        second_report = build_report(0xA9)
        second_writer.write(second_report)
        await second_writer.drain()
        self.assertEqual(
            await second_reader.readexactly(180),
            WOW.build_real_ack(second_report),
        )

        first_writer.close()
        second_writer.close()
        await asyncio.gather(
            first_writer.wait_closed(),
            second_writer.wait_closed(),
            return_exceptions=True,
        )
        await server.stop()

    async def test_wake_queue_is_bounded(self) -> None:
        server = WOW.WowServer(host="127.0.0.1", port=0)
        await server.start()
        socket = server._server.sockets[0]
        port = socket.getsockname()[1]

        self.assertEqual(await server.wake(), 1)
        server._wake_pending_until = asyncio.get_running_loop().time() - 1
        await asyncio.sleep(WOW.WOW_WAKE_POLL_SECONDS * 2)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.sleep(0)
        report = build_report()
        writer.write(report)
        await writer.drain()
        self.assertEqual(await reader.readexactly(180), WOW.build_real_ack(report))
        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(reader.readexactly(1), 0.02)
        self.assertEqual(server.status().wakes, 0)
        self.assertEqual(server.status().wake_expired, 1)
        self.assertFalse(server.status().wake_pending)

        writer.close()
        await writer.wait_closed()
        await server.stop()

    async def test_queued_wake_uses_next_short_lived_connection(self) -> None:
        server = WOW.WowServer(host="127.0.0.1", port=0)
        await server.start()
        socket = server._server.sockets[0]
        port = socket.getsockname()[1]

        self.assertEqual(await server.wake(), 1)
        self.assertTrue(server.status().wake_pending)
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self.assertEqual(
            await asyncio.wait_for(reader.readexactly(26), 1),
            WOW.build_wake_packet(),
        )
        self.assertEqual(server.status().wakes, 1)
        self.assertFalse(server.status().wake_pending)

        writer.close()
        await writer.wait_closed()
        await server.stop()


if __name__ == "__main__":
    unittest.main()
