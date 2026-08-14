from __future__ import annotations

import ast
import json
from pathlib import Path
import unittest


COMPONENT_DIR = Path(__file__).parents[1] / "custom_components" / "local_doorbell"


class InitImportTests(unittest.TestCase):
    def test_forwards_new_number_platform(self) -> None:
        source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        self.assertIn("Platform.NUMBER", source)
        self.assertTrue((COMPONENT_DIR / "number.py").is_file())

    def test_default_api_values_are_imported(self) -> None:
        tree = ast.parse((COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8"))
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "const"
            for alias in node.names
        }

        self.assertIn("DEFAULT_HOST", imported)
        self.assertIn("DEFAULT_PORT", imported)

    def test_ota_schema_supplies_versions_required_by_device(self) -> None:
        tree = ast.parse((COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8"))
        constants = {
            target.id: ast.literal_eval(node.value)
            for node in tree.body
            if isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance((target := node.targets[0]), ast.Name)
            and target.id
            in {"DEFAULT_OTA_FIRMWARE_VERSION", "DEFAULT_OTA_MCU_VERSION"}
        }

        self.assertEqual("9.9.9", constants["DEFAULT_OTA_FIRMWARE_VERSION"])
        self.assertEqual("1.1.2", constants["DEFAULT_OTA_MCU_VERSION"])

    def test_frontend_module_is_registered_automatically_and_idempotently(self) -> None:
        init_source = (COMPONENT_DIR / "__init__.py").read_text(encoding="utf-8")
        const_source = (COMPONENT_DIR / "const.py").read_text(encoding="utf-8")
        card_source = (COMPONENT_DIR / "frontend" / "local-doorbell-call-card.js").read_text(
            encoding="utf-8"
        )
        manifest = json.loads(
            (COMPONENT_DIR / "manifest.json").read_text(encoding="utf-8")
        )

        self.assertIn("add_extra_js_url(hass, FRONTEND_CARD_URL)", init_source)
        self.assertIn("await _async_ensure_frontend_resource(hass)", init_source)
        self.assertIn("await resources.async_get_info()", init_source)
        self.assertIn("await resources.async_create_item(desired)", init_source)
        self.assertIn("await resources.async_update_item(primary[CONF_ID], desired)", init_source)
        self.assertIn("await resources.async_delete_item(duplicate[CONF_ID])", init_source)
        self.assertIn("async_register_built_in_panel(", init_source)
        self.assertIn('require_admin=False', init_source)
        self.assertIn('frontend_url_path="local-doorbell"', init_source)
        self.assertIn('require_admin=True', init_source)
        self.assertIn('frontend_url_path="local-doorbell-pairing"', init_source)
        self.assertIn(f'FRONTEND_CARD_VERSION = "{manifest["version"]}"', const_source)
        self.assertIn(f'const CARD_VERSION = "{manifest["version"]}";', card_source)
        self.assertIn('customElements.get("local-doorbell-call-card")', card_source)
        self.assertIn(
            'customElements.get("ha-panel-local-doorbell-call-card")',
            card_source,
        )
        self.assertIn('customElements.get("local-doorbell-pairing-card")', card_source)
        self.assertIn(
            'customElements.get("ha-panel-local-doorbell-pairing-card")',
            card_source,
        )
        self.assertIn("lovelace", manifest["dependencies"])


if __name__ == "__main__":
    unittest.main()
