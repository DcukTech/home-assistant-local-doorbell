from __future__ import annotations

import ast
from pathlib import Path
import unittest


COMPONENT_DIR = Path(__file__).parents[1] / "custom_components" / "local_doorbell"


class CameraProviderRefreshTests(unittest.TestCase):
    def test_dynamic_stream_source_refreshes_webrtc_provider(self) -> None:
        source = (COMPONENT_DIR / "camera.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        camera_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "LocalDoorbellCamera"
        )
        methods = {
            node.name: node
            for node in camera_class.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

        self.assertIn("_handle_coordinator_update", methods)
        self.assertIn("async_refresh_stream_provider", methods)
        self.assertIn("async_recycle_stream_provider", methods)
        refresh_calls = {
            node.func.attr
            for node in ast.walk(methods["async_refresh_stream_provider"])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        }
        self.assertIn("async_refresh_providers", refresh_calls)

        refresh_method = methods["async_refresh_stream_provider"]
        self.assertTrue(
            any(
                isinstance(node, ast.Compare)
                and any(
                    isinstance(comparator, ast.Attribute)
                    and comparator.attr == "_provider_source"
                    for comparator in node.comparators
                )
                for node in ast.walk(refresh_method)
            )
        )

        recycle_calls = {
            node.func.id
            for node in ast.walk(methods["async_recycle_stream_provider"])
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        self.assertIn("token_hex", recycle_calls)
        self.assertIn("ha_session", source)

    def test_camera_is_a_stable_wakeable_endpoint(self) -> None:
        source = (COMPONENT_DIR / "camera.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        camera_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "LocalDoorbellCamera"
        )
        methods = {
            node.name: node
            for node in camera_class.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertNotIn("is_on", methods)

        init = methods["__init__"]
        assignments = [
            node
            for node in ast.walk(init)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Attribute)
                and target.attr == "_attr_is_on"
                for target in node.targets
            )
        ]
        self.assertEqual(len(assignments), 1)
        self.assertIsInstance(assignments[0].value, ast.Constant)
        self.assertTrue(assignments[0].value.value)

    def test_service_refresh_waits_for_camera_provider(self) -> None:
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        refresh_all = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "refresh_all"
        )
        awaited_calls = {
            node.value.func.attr
            for node in ast.walk(refresh_all)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
        }

        self.assertIn("async_request_refresh", awaited_calls)
        self.assertIn("async_refresh_stream_provider", awaited_calls)

    def test_talk_start_and_retry_can_replace_stale_go2rtc_producer(self) -> None:
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
        }

        start_talk = functions["handle_start_talk"]
        refresh_call = next(
            node
            for node in ast.walk(start_talk)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "refresh_all"
        )
        recycle_stream = next(
            keyword.value
            for keyword in refresh_call.keywords
            if keyword.arg == "recycle_stream"
        )
        self.assertIsInstance(recycle_stream, ast.Constant)
        self.assertTrue(recycle_stream.value)

        retry_service = functions["handle_recycle_stream"]
        retry_calls = {
            node.value.func.attr
            for node in ast.walk(retry_service)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
        }
        self.assertEqual(retry_calls, {"async_recycle_stream_provider"})

    def test_talk_uses_cold_native_wake_grace(self) -> None:
        # handle_start_talk deliberately gives cold wakes more patience than
        # the shared FALLBACK_NATIVE_WAKE_GRACE_SECONDS=10s default -- this
        # is the card's own Answer press (manual or notification auto-
        # answer), the case most likely to race a device that already went
        # back to standby, and there's no HA-imposed ceiling forcing a tight
        # bound here the way camera.snapshot's 10s service timeout does.
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        start_talk = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "handle_start_talk"
        )
        arm_call = next(
            node
            for node in ast.walk(start_talk)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_native_arm_session"
        )
        wake_wait = next(
            keyword.value
            for keyword in arm_call.keywords
            if keyword.arg == "wake_wait_seconds"
        )

        self.assertIsInstance(wake_wait, ast.Constant)

        constants = ast.parse(
            (COMPONENT_DIR / "const.py").read_text(encoding="utf-8")
        )
        grace = next(
            node.value
            for node in constants.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name)
                and target.id == "FALLBACK_NATIVE_WAKE_GRACE_SECONDS"
                for target in node.targets
            )
        )
        self.assertIsInstance(grace, ast.Constant)
        self.assertEqual(grace.value, 10)
        self.assertGreater(wake_wait.value, grace.value)

    def test_stop_talk_never_reaches_dead_pc_fallback(self) -> None:
        # The PC control API has been permanently stopped since the 2026-08-
        # 04 cutover -- reaching for it on hangup only guarantees a ~30s hang
        # for a call that can never succeed. Confirmed live: this exact
        # fallback (192.168.1.101:8093/talk/stop) hung and errored during a
        # real Answer/hangup cycle before this fix.
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        stop_talk = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "handle_stop_talk"
        )
        api_calls = {
            node.value.func.attr
            for node in ast.walk(stop_talk)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and isinstance(node.value.func.value, ast.Subscript)
        }
        self.assertNotIn("stop_talk", api_calls)

    def test_native_talk_waits_for_media_readiness(self) -> None:
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        native_arm = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_native_arm_session"
        )
        awaited_names = {
            node.value.func.id
            for node in ast.walk(native_arm)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
        }
        awaited_attributes = {
            node.value.func.attr
            for node in ast.walk(native_arm)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
        }
        called_attributes = {
            node.func.attr
            for node in ast.walk(native_arm)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
        }
        self.assertNotIn("wait_for_rtsp_ready", awaited_names)
        self.assertIn("async_wait_for_media_ready", awaited_attributes)
        self.assertIn("mark_media_active", called_attributes)
        bounded_start = next(
            node
            for node in ast.walk(native_arm)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "start_bounded_session"
        )
        self.assertFalse(bounded_start.keywords)

        start_talk = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "handle_start_talk"
        )
        arm_call = next(
            node
            for node in ast.walk(start_talk)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_native_arm_session"
        )
        require_media = next(
            keyword.value
            for keyword in arm_call.keywords
            if keyword.arg == "require_media"
        )
        self.assertIsInstance(require_media, ast.Constant)
        self.assertTrue(require_media.value)

    def test_product_stop_and_failed_start_use_immediate_session_stop(self) -> None:
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
        }

        product_stop = functions["_native_stop_session"]
        stop_calls = {
            node.value.func.attr
            for node in ast.walk(product_stop)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
        }
        self.assertEqual(stop_calls, {"session_stop"})

        native_arm = functions["_native_arm_session"]
        arm_calls = {
            node.value.func.attr
            for node in ast.walk(native_arm)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
        }
        self.assertIn("session_stop", arm_calls)
        self.assertNotIn("defer_session_stop", arm_calls)

    def test_snapshot_is_self_contained_and_leaves_other_sessions_alone(self) -> None:
        source = (COMPONENT_DIR / "camera.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        camera_class = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "LocalDoorbellCamera"
        )
        methods = {
            node.name: node
            for node in camera_class.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        snapshot = methods["async_camera_image"]

        # Must not unconditionally arm/tear down a session -- only when
        # nothing else already has media active (guards against snapshot.jpg
        # requests silently interrupting a real viewer's session).
        media_active_checks = [
            node
            for node in ast.walk(snapshot)
            if isinstance(node, ast.Attribute) and node.attr == "media_active"
        ]
        self.assertTrue(media_active_checks)

        arm_call = next(
            node
            for node in ast.walk(snapshot)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_native_arm_session"
        )
        require_media = next(
            keyword.value
            for keyword in arm_call.keywords
            if keyword.arg == "require_media"
        )
        self.assertIsInstance(require_media, ast.Constant)
        self.assertTrue(require_media.value)

        # The arm call must be guarded against HomeAssistantError so a
        # failed wake never propagates out of async_camera_image as an
        # unhandled exception.
        try_nodes = [node for node in ast.walk(snapshot) if isinstance(node, ast.Try)]
        self.assertTrue(
            any(
                arm_call in ast.walk(t)
                and any(
                    isinstance(handler.type, ast.Name)
                    and handler.type.id == "HomeAssistantError"
                    for handler in t.handlers
                )
                for t in try_nodes
            )
        )

        # The release must only fire conditionally (i.e. inside an if,
        # keyed off whatever flag the arm attempt set), never bare. It must
        # also *defer* rather than hard-close: a same-boot Answer/start_talk
        # racing this background snapshot needs to be able to reuse the
        # still-open command connection instead of finding it slammed shut
        # mid-chime and having to WOW-wake the device from scratch within
        # its own wait budget (UART-confirmed race, 2026-08-07).
        stop_calls = [
            node
            for node in ast.walk(snapshot)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "defer_session_stop"
        ]
        self.assertEqual(len(stop_calls), 1)
        no_hard_stop_calls = [
            node
            for node in ast.walk(snapshot)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_native_stop_session"
        ]
        self.assertEqual(no_hard_stop_calls, [])
        finally_blocks = [
            node
            for node in ast.walk(snapshot)
            if isinstance(node, ast.Try) and node.finalbody
        ]
        self.assertTrue(
            any(stop_calls[0] in ast.walk(node) for node in finally_blocks)
        )


if __name__ == "__main__":
    unittest.main()
