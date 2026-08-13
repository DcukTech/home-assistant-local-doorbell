from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest


COMPONENT_DIR = Path(__file__).parents[1] / "custom_components" / "local_doorbell"


def load_module(name: str):
    path = COMPONENT_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"local_doorbell_{name}_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BATTERY = load_module("battery")
EVENTS = load_module("events")
NETWORKING = load_module("networking")
PAIRING = load_module("pairing")


class BatteryHelpersTest(unittest.TestCase):
    def test_prefers_stock_status_string(self) -> None:
        info = {"mcu_powerup_time": "boot [BAT: 1 83 3920]", "battery_level": 17}
        self.assertEqual(BATTERY.battery_percent_from_info(info), 83)
        self.assertTrue(BATTERY.battery_charging_from_info(info))

    def test_falls_back_to_valid_direct_percentage(self) -> None:
        self.assertEqual(BATTERY.battery_percent_from_info({"battery_level": "42"}), 42)
        self.assertIsNone(BATTERY.battery_percent_from_info({"battery_level": 273}))
        self.assertIsNone(BATTERY.battery_charging_from_info({}))

    def test_rejects_unknown_charge_flag(self) -> None:
        info = {"mcu_powerup_time": "[BAT: 7 50 3800]"}
        self.assertIsNone(BATTERY.charge_flag_from_info(info))
        self.assertEqual(BATTERY.battery_percent_from_info(info), 50)


class EventHelpersTest(unittest.TestCase):
    def test_emits_one_event_for_each_explicit_pir_generation(self) -> None:
        command = {"last_device_status_generation": 4}
        self.assertEqual(EVENTS.pir_event_generation({"wakeup_type": "pir"}, command, 3), 4)
        self.assertIsNone(EVENTS.pir_event_generation({"wakeup_type": "PIR"}, command, 4))

    def test_rejects_motion_during_other_wake_types(self) -> None:
        command = {"last_device_status_generation": 5}
        for wakeup_type in ("WIFI", "RING", "BATTERY", ""):
            with self.subTest(wakeup_type=wakeup_type):
                self.assertIsNone(
                    EVENTS.pir_event_generation(
                        {"wakeup_type": wakeup_type}, command, None
                    )
                )


class NetworkingHelpersTest(unittest.TestCase):
    def test_normalizes_and_filters_supported_mac_family(self) -> None:
        self.assertEqual(NETWORKING.normalize_mac("10:B5:50:29:00:40"), "10b550290040")
        self.assertTrue(NETWORKING.is_supported_doorbell_mac("10-b5-50-29-00-40"))
        self.assertFalse(NETWORKING.is_supported_doorbell_mac("10:b5:51:29:00:40"))
        self.assertIsNone(NETWORKING.normalize_mac("not-a-mac"))

    def test_ranks_internal_url_then_default_adapter(self) -> None:
        adapters = [
            {"enabled": True, "default": False, "ipv4": [{"address": "10.0.0.4"}]},
            {"enabled": True, "default": True, "ipv4": [{"address": "192.168.1.1"}]},
            {"enabled": False, "default": True, "ipv4": [{"address": "172.16.0.1"}]},
        ]
        self.assertEqual(
            NETWORKING.registration_host_candidates("https://ha.local:8123", adapters),
            ("ha.local", "192.168.1.1", "10.0.0.4"),
        )

    def test_ignores_unusable_addresses(self) -> None:
        adapters = [{"enabled": True, "default": True, "ipv4": [
            {"address": "127.0.0.1"},
            {"address": "169.254.1.1"},
        ]}]
        self.assertEqual(NETWORKING.select_registration_host(None, adapters), "")


class PairingHelpersTest(unittest.TestCase):
    def test_builds_exact_stock_six_line_payload(self) -> None:
        payload = PAIRING.build_pairing_payload(
            "https://192.168.1.1:9443/", "wifi", "secret", "lp000001"
        )
        self.assertEqual(
            payload.splitlines(),
            ["https://192.168.1.1:9443", "wifi", "secret", "lp000001", "en", "1.0"],
        )
        self.assertTrue(payload.endswith("\n"))

    def test_rejects_unsafe_pairing_fields(self) -> None:
        cases = (
            ("http://192.168.1.1", "wifi", "secret", "lp000001", "en", "1.0"),
            ("https://user:pw@192.168.1.1", "wifi", "secret", "lp000001", "en", "1.0"),
            ("https://192.168.1.1/path", "wifi", "secret", "lp000001", "en", "1.0"),
            ("https://192.168.1.1", "bad\nssid", "secret", "lp000001", "en", "1.0"),
            ("https://192.168.1.1", "wifi", "secret", "BADTOKEN", "en", "1.0"),
            ("https://192.168.1.1", "wifi", "secret", "lp000001", "en", "15"),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                with self.assertRaises(ValueError):
                    PAIRING.build_pairing_payload(*arguments)


if __name__ == "__main__":
    unittest.main()
