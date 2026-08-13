from __future__ import annotations

import ast
from pathlib import Path
import unittest


COMPONENT_DIR = Path(__file__).parents[1] / "custom_components" / "local_doorbell"


def _module_constant(tree: ast.Module, name: str):
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == name
        ):
            return node.value
    raise AssertionError(f"module-level constant {name!r} not found")


def _seconds_kwarg(call: ast.Call) -> int:
    (seconds_kw,) = [kw for kw in call.keywords if kw.arg == "seconds"]
    assert isinstance(seconds_kw.value, ast.Constant)
    return seconds_kw.value.value


class RingCooldownTests(unittest.TestCase):
    """Ring must re-trigger on every press; motion may keep a long window.

    A shared 45s "recently happened" window meant a second doorbell press
    within 45s of the first never produced a fresh off->on transition on
    binary_sensor.local_doorbell_recent_ring, so the ring-notification
    automation (trigger: state, to: 'on') silently never re-fired for the
    second call. Fixed 2026-08-07 by giving ring its own short window,
    independent of motion's.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.source = (COMPONENT_DIR / "binary_sensor.py").read_text(encoding="utf-8")
        cls.tree = ast.parse(cls.source)

    def test_ring_window_is_much_shorter_than_motion_window(self) -> None:
        motion_window_call = _module_constant(self.tree, "EVENT_WINDOW")
        ring_window_call = _module_constant(self.tree, "RING_EVENT_WINDOW")
        self.assertIsInstance(motion_window_call, ast.Call)
        self.assertIsInstance(ring_window_call, ast.Call)

        motion_seconds = _seconds_kwarg(motion_window_call)
        ring_seconds = _seconds_kwarg(ring_window_call)

        self.assertEqual(motion_seconds, 45)
        self.assertGreater(ring_seconds, 0)
        self.assertLess(ring_seconds, 10)
        self.assertLess(ring_seconds, motion_seconds)

    def test_setup_entry_wires_ring_window_to_ring_sensor_only(self) -> None:
        setup_entry = next(
            node
            for node in ast.walk(self.tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "async_setup_entry"
        )
        sensor_calls = [
            node
            for node in ast.walk(setup_entry)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "LocalDoorbellCounterEventSensor"
        ]
        self.assertEqual(len(sensor_calls), 2)

        def label_arg(call: ast.Call) -> str:
            # label is positional arg index 3 (entry_id, coordinator, key, label, ...)
            value = call.args[3]
            assert isinstance(value, ast.Constant)
            return value.value

        def event_window_kwarg(call: ast.Call) -> str | None:
            for kw in call.keywords:
                if kw.arg == "event_window":
                    assert isinstance(kw.value, ast.Name)
                    return kw.value.id
            return None

        by_label = {label_arg(call): call for call in sensor_calls}
        self.assertIn("Ring", by_label)
        self.assertIn("Motion", by_label)

        self.assertEqual(event_window_kwarg(by_label["Ring"]), "RING_EVENT_WINDOW")
        # Motion intentionally keeps the class default (EVENT_WINDOW) --
        # no explicit override.
        self.assertIsNone(event_window_kwarg(by_label["Motion"]))

    def test_is_on_uses_the_per_instance_window_not_the_module_constant(self) -> None:
        sensor_class = next(
            node
            for node in self.tree.body
            if isinstance(node, ast.ClassDef)
            and node.name == "LocalDoorbellCounterEventSensor"
        )
        is_on = next(
            node
            for node in sensor_class.body
            if isinstance(node, ast.FunctionDef) and node.name == "is_on"
        )
        names_used = {
            node.attr
            for node in ast.walk(is_on)
            if isinstance(node, ast.Attribute) and node.attr == "_event_window"
        }
        self.assertIn("_event_window", names_used)

        bare_module_constant_refs = [
            node
            for node in ast.walk(is_on)
            if isinstance(node, ast.Name) and node.id == "EVENT_WINDOW"
        ]
        self.assertEqual(bare_module_constant_refs, [])


if __name__ == "__main__":
    unittest.main()
