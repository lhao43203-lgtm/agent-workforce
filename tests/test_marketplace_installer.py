from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts.install_personal_marketplace import (
    MarketplaceInstallError,
    canonical_plugin_entry,
    install_personal_marketplace,
    main,
)


class PersonalMarketplaceInstallerTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.profile = Path(self.temp_dir.name)
        self.marketplace = self.profile / ".agents" / "plugins" / "marketplace.json"

    def tearDown(self):
        self.temp_dir.cleanup()

    def write_raw(self, value: bytes) -> None:
        self.marketplace.parent.mkdir(parents=True, exist_ok=True)
        self.marketplace.write_bytes(value)

    def write_json(self, value: object) -> bytes:
        raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.write_raw(raw)
        return raw

    def test_missing_marketplace_is_created_atomically_with_canonical_personal_entry(self):
        result = install_personal_marketplace(self.marketplace)

        self.assertEqual(result["code"], "MARKETPLACE_CREATED")
        self.assertEqual(result["data"]["plugin_count"], 1)
        self.assertEqual(
            json.loads(self.marketplace.read_text(encoding="utf-8")),
            {
                "name": "personal",
                "interface": {"displayName": "Personal"},
                "plugins": [canonical_plugin_entry()],
            },
        )
        self.assertEqual(list(self.marketplace.parent.glob(".*.tmp")), [])

    def test_missing_entry_is_appended_without_losing_unknown_fields_or_order(self):
        existing_plugin = {
            "name": "another-plugin",
            "source": {"source": "local", "path": "./plugins/another-plugin"},
            "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
            "category": "Developer Tools",
            "vendorExtension": {"keep": True},
        }
        existing = {
            "name": "personal",
            "interface": {"displayName": "My Local Plugins", "theme": "custom"},
            "plugins": [existing_plugin],
            "unknownRoot": ["preserve", 7],
        }
        self.write_json(existing)

        result = install_personal_marketplace(self.marketplace)
        updated = json.loads(self.marketplace.read_text(encoding="utf-8"))

        self.assertEqual(result["code"], "MARKETPLACE_UPDATED")
        self.assertEqual(updated["unknownRoot"], existing["unknownRoot"])
        self.assertEqual(updated["interface"], existing["interface"])
        self.assertEqual(updated["plugins"][0], existing_plugin)
        self.assertEqual(updated["plugins"][1], canonical_plugin_entry())

    def test_correct_existing_entry_is_byte_for_byte_idempotent(self):
        document = {
            "name": "personal",
            "plugins": [
                {
                    **canonical_plugin_entry(),
                    "unknownEntryField": {"preserve": "exactly"},
                }
            ],
            "unknownRoot": True,
        }
        before = json.dumps(document, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self.write_raw(before)

        first = install_personal_marketplace(self.marketplace)
        second = install_personal_marketplace(self.marketplace)

        self.assertEqual(first["code"], "MARKETPLACE_UNCHANGED")
        self.assertEqual(second["code"], "MARKETPLACE_UNCHANGED")
        self.assertEqual(self.marketplace.read_bytes(), before)

    def test_invalid_or_ambiguous_existing_marketplace_is_rejected_unchanged(self):
        cases = {
            "invalid-json": (b'{"name":"personal",', "MARKETPLACE_INVALID_JSON"),
            "non-object": (b"[]", "MARKETPLACE_INVALID_STRUCTURE"),
            "non-personal": (
                json.dumps({"name": "team", "plugins": []}).encode("utf-8"),
                "MARKETPLACE_NOT_PERSONAL",
            ),
            "plugins-not-list": (
                json.dumps({"name": "personal", "plugins": {}}).encode("utf-8"),
                "MARKETPLACE_INVALID_STRUCTURE",
            ),
            "duplicate-workforce": (
                json.dumps(
                    {
                        "name": "personal",
                        "plugins": [canonical_plugin_entry(), canonical_plugin_entry()],
                    }
                ).encode("utf-8"),
                "MARKETPLACE_DUPLICATE_PLUGIN",
            ),
            "duplicate-other-plugin": (
                json.dumps(
                    {
                        "name": "personal",
                        "plugins": [
                            {"name": "same"},
                            {"name": "SAME"},
                        ],
                    }
                ).encode("utf-8"),
                "MARKETPLACE_DUPLICATE_PLUGIN",
            ),
            "wrong-source-path": (
                json.dumps(
                    {
                        "name": "personal",
                        "plugins": [
                            {
                                **canonical_plugin_entry(),
                                "source": {
                                    "source": "local",
                                    "path": "./plugins/not-agent-workforce",
                                },
                            }
                        ],
                    }
                ).encode("utf-8"),
                "MARKETPLACE_ENTRY_CONFLICT",
            ),
            "non-local-source": (
                json.dumps(
                    {
                        "name": "personal",
                        "plugins": [
                            {
                                **canonical_plugin_entry(),
                                "source": {
                                    "source": "github",
                                    "path": "./plugins/agent-workforce",
                                },
                            }
                        ],
                    }
                ).encode("utf-8"),
                "MARKETPLACE_ENTRY_CONFLICT",
            ),
            "duplicate-json-key": (
                b'{"name":"personal","name":"personal","plugins":[]}',
                "MARKETPLACE_DUPLICATE_JSON_KEY",
            ),
        }
        for label, (before, expected_code) in cases.items():
            with self.subTest(label=label):
                self.write_raw(before)
                with self.assertRaises(MarketplaceInstallError) as raised:
                    install_personal_marketplace(self.marketplace)
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(self.marketplace.read_bytes(), before)

    def test_replace_failure_leaves_existing_file_and_removes_temporary_file(self):
        before = self.write_json({"name": "personal", "plugins": []})

        with mock.patch(
            "scripts.install_personal_marketplace.os.replace",
            side_effect=OSError("simulated replace failure"),
        ):
            with self.assertRaises(MarketplaceInstallError) as raised:
                install_personal_marketplace(self.marketplace)

        self.assertEqual(raised.exception.code, "MARKETPLACE_WRITE_FAILED")
        self.assertEqual(self.marketplace.read_bytes(), before)
        self.assertEqual(list(self.marketplace.parent.glob(".*.tmp")), [])

    def test_symlink_target_is_rejected_without_changing_its_referent(self):
        referent = self.profile / "elsewhere.json"
        referent.write_text('{"name":"personal","plugins":[]}', encoding="utf-8")
        self.marketplace.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.marketplace.symlink_to(referent)
        except OSError as exc:
            self.skipTest(f"Symlink creation unavailable: {exc}")

        before = referent.read_bytes()
        with self.assertRaises(MarketplaceInstallError) as raised:
            install_personal_marketplace(self.marketplace)

        self.assertEqual(raised.exception.code, "MARKETPLACE_UNSAFE_PATH")
        self.assertEqual(referent.read_bytes(), before)
        self.assertTrue(self.marketplace.is_symlink())

    def test_cli_uses_userprofile_default_and_returns_structured_json(self):
        stdout = io.StringIO()
        with mock.patch.dict(os.environ, {"USERPROFILE": str(self.profile)}):
            exit_code = main([], stdout=stdout)

        result = json.loads(stdout.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["code"], "MARKETPLACE_CREATED")
        self.assertEqual(
            Path(result["data"]["marketplace_path"]), self.marketplace.absolute()
        )


if __name__ == "__main__":
    unittest.main()
