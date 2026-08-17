import hashlib
import importlib.util
import json
import os
import py_compile
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import publish_plugin
from publish_plugin import PublishError, publish, verify_mirror


PLUGIN_ROOT = Path(__file__).resolve().parents[1]
GIT_BROKER_PATH = "scripts/agent_workforce/git_broker.py"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class SimulatedProcessExit(BaseException):
    pass


class SafePublisherTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source = self.root / "source" / "agent-workforce"
        self.allowed = self.root / "personal-plugins"
        self.target = self.allowed / "agent-workforce"
        (self.source / ".codex-plugin").mkdir(parents=True)
        (self.source / "skills" / "manage-agent-workforce").mkdir(parents=True)
        (self.source / ".codex-plugin" / "plugin.json").write_text(
            json.dumps({"name": "agent-workforce", "version": "0.1.0"}),
            encoding="utf-8",
        )
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: durable workforce\n---\n",
            encoding="utf-8",
        )

    def make_v030_source(self) -> None:
        shutil.copy2(
            PLUGIN_ROOT / ".codex-plugin" / "plugin.json",
            self.source / ".codex-plugin" / "plugin.json",
        )
        plugin = json.loads(
            (self.source / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
        plugin["version"] = "0.3.0"
        (self.source / ".codex-plugin" / "plugin.json").write_text(
            json.dumps(plugin, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        shutil.copy2(PLUGIN_ROOT / ".gitattributes", self.source / ".gitattributes")
        for relative in (
            "LICENSE",
            "README.md",
            "README.zh-CN.md",
            "START_HERE_NEW_DEVICE.txt",
            "portable/NEW_PROJECT_AGENTS.md",
            "portable/marketplace-template.json",
            "scripts/build_portable.py",
            "scripts/install_personal_marketplace.py",
            "scripts/publish_plugin.py",
        ):
            target = self.source / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(PLUGIN_ROOT / relative, target)
        for skill_name in ("manage-agent-workforce", "orchestrate-workforce-skills"):
            shutil.copytree(
                PLUGIN_ROOT / "skills" / skill_name,
                self.source / "skills" / skill_name,
                dirs_exist_ok=True,
            )
        orchestrator = self.source / "skills" / "orchestrate-workforce-skills"
        shutil.rmtree(
            orchestrator / "references" / "vendor" / "grill-me",
            ignore_errors=True,
        )
        template_root = self.source / "templates" / "enterprise-web-saas-14"
        template_root.mkdir(parents=True, exist_ok=True)
        for version in (1, 2):
            shutil.copy2(
                PLUGIN_ROOT / "templates" / "enterprise-web-saas-14" / f"v{version}.json",
                template_root / f"v{version}.json",
            )

        vendor_source = (
            PLUGIN_ROOT
            / "skills"
            / "orchestrate-workforce-skills"
            / "references"
            / "vendor"
            / "vercel-find-skills"
        )
        vendor_target = (
            orchestrator / "references" / "vendor" / "vercel-find-skills"
        )
        vendor_target.mkdir(parents=True, exist_ok=True)
        for name in ("find-skills.txt", "LICENSE.txt", "provenance.json"):
            shutil.copy2(vendor_source / name, vendor_target / name)

        for relative in publish_plugin.V030_CORE_RUNTIME_PATHS:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(PLUGIN_ROOT / relative, path)

        graphify = self.source / "resources" / "graphify"
        graphify.mkdir(parents=True, exist_ok=True)
        for name in ("LICENSE", "LICENSE-MIT", "NOTICE"):
            shutil.copy2(PLUGIN_ROOT / "resources" / "graphify" / name, graphify / name)
        shutil.copy2(
            PLUGIN_ROOT / "resources" / "graphify" / "graphify-lock.json",
            graphify / "graphify-lock.json",
        )
        (graphify / "requirements.in").write_text("graphifyy==0.9.35\n", encoding="utf-8")
        (graphify / "provenance.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "package": "graphifyy",
                    "version": "0.9.35",
                    "repository": "https://github.com/Graphify-Labs/graphify",
                    "tag": "v0.9.35",
                    "commit": "9f25a3aaa1050913c2d8a1b9f0b0f0ed18296abd",
                    "commit_signature": "UNSIGNED",
                    "wheel": {
                        "filename": "graphifyy-0.9.35-py3-none-any.whl",
                        "source": "https://pypi.org/project/graphifyy/0.9.35/",
                        "sha256": "97f5aa68a2779fe0bf14ce0419c3bfa42afeca2f4dc0c3db93b922c191f6967f",
                    },
                    "skill": {
                        "source": "graphifyy-0.9.35/graphify/skills/codex/SKILL.md",
                        "sha256": "973adef5ea6b52ba5b2fa05947a1c06abbc96c2b75dada3b14917c864dbee4d9"
                    },
                    "license": {
                        "expression": "Apache-2.0",
                        "files": {
                            name: {"sha256": _sha256(graphify / name)}
                            for name in ("LICENSE", "LICENSE-MIT", "NOTICE")
                        },
                    },
                    "reviewed_scope": "local code AST only; no remote backend, document/media extraction, install hook, MCP, watch, global graph, URL, or database access",
                    "runtime_bundle_included": False,
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

        self.refresh_v030_release_integrity()

    def make_v050_source(self) -> None:
        shutil.rmtree(self.source)
        shutil.copytree(
            PLUGIN_ROOT,
            self.source,
            ignore=shutil.ignore_patterns(
                ".git",
                ".agent-workforce",
                "__pycache__",
                ".pytest_cache",
                ".coverage",
            ),
        )
        integrity_paths = (
            publish_plugin.V040_INTEGRITY_PATHS
            | publish_plugin._skill_integrity_paths(
                self.source,
                expected_inventory=publish_plugin.V040_INTEGRITY_PATHS,
            )
        )
        (self.source / ".codex-plugin" / "release-integrity.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "plugin_version": "0.5.16",
                    "files": {
                        relative: _sha256(self.source / relative)
                        for relative in sorted(integrity_paths)
                    },
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def refresh_v030_release_integrity(self) -> None:
        integrity_paths = (
            publish_plugin.V030_INTEGRITY_PATHS
            | publish_plugin._skill_integrity_paths(self.source)
        )
        (self.source / ".codex-plugin" / "release-integrity.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "plugin_version": "0.3.0",
                    "files": {
                        relative: _sha256(self.source / relative)
                        for relative in sorted(integrity_paths)
                    },
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )

    def write_portable_manifest(self) -> None:
        manifest = self.source / "PORTABLE-MANIFEST.sha256"
        lines = [
            f"{_sha256(path)}  agent-workforce/{path.relative_to(self.source).as_posix()}\n"
            for path in publish_plugin._iter_files(self.source, source_filter=True)
            if path != manifest
        ]
        manifest.write_text("".join(lines), encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_publisher_entry(
        self,
        *,
        module: bool = False,
        environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        user_profile = self.root / "profile"
        target = user_profile / "plugins" / "agent-workforce"
        command = [sys.executable]
        if module:
            command.extend(["-m", "scripts.publish_plugin"])
        else:
            command.append(str(self.source / "scripts" / "publish_plugin.py"))
        command.extend(
            [
                "--source",
                str(self.source),
                "--target",
                str(target),
            ]
        )
        child_environment = os.environ.copy()
        child_environment["USERPROFILE"] = str(user_profile)
        if environment:
            child_environment.update(environment)
        return subprocess.run(
            command,
            cwd=self.source,
            env=child_environment,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_direct_entry_does_not_execute_adjacent_json_before_validation(self):
        self.make_v030_source()
        marker = self.root / "adjacent-json-marker.txt"
        (self.source / "scripts" / "json.py").write_text(
            f"open({str(marker)!r}, 'w').write('executed')\n"
            "raise RuntimeError('adjacent json shadow executed')\n",
            encoding="utf-8",
        )

        completed = self.run_publisher_entry()

        self.assertEqual(completed.returncode, 2, completed.stderr)
        self.assertFalse(marker.exists(), completed.stdout + completed.stderr)
        response = json.loads(completed.stdout)
        self.assertEqual(response["error"]["code"], "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(response["error"]["details"]["path"], "scripts/json.py")

    def test_module_entry_ignores_root_json_package_and_pythonpath(self):
        cases = ("project-root", "pythonpath")
        for case in cases:
            with self.subTest(case=case):
                self.make_v030_source()
                marker = self.root / f"module-{case}-marker.txt"
                if case == "project-root":
                    package = self.source / "json"
                    expected_returncode = 2
                else:
                    package = self.root / "shadow-pythonpath" / "json"
                    expected_returncode = 0
                package.mkdir(parents=True, exist_ok=True)
                (package / "__init__.py").write_text(
                    f"open({str(marker)!r}, 'w').write('executed')\n"
                    "raise RuntimeError('json package shadow executed')\n",
                    encoding="utf-8",
                )
                environment = (
                    {"PYTHONPATH": str(package.parent)}
                    if case == "pythonpath"
                    else None
                )

                completed = self.run_publisher_entry(
                    module=True,
                    environment=environment,
                )

                self.assertEqual(
                    completed.returncode,
                    expected_returncode,
                    completed.stdout + completed.stderr,
                )
                self.assertFalse(marker.exists(), completed.stdout + completed.stderr)
                if case == "project-root":
                    response = json.loads(completed.stdout)
                    self.assertEqual(
                        response["error"]["details"]["path"],
                        "json",
                    )
                shutil.rmtree(package)

    def test_direct_entry_ignores_timestamp_valid_adjacent_json_bytecode(self):
        self.make_v030_source()
        marker = self.root / "adjacent-json-pyc-marker.txt"
        shadow = self.source / "scripts" / "json.py"
        malicious = (
            f"open({str(marker)!r}, 'w').write('executed from pyc')\n"
        ).encode("utf-8")
        shadow.write_bytes(malicious)
        original = shadow.stat()
        py_compile.compile(
            str(shadow),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        shadow.write_bytes(b"#" * (len(malicious) - 1) + b"\n")
        os.utime(
            shadow,
            ns=(original.st_atime_ns, original.st_mtime_ns),
        )

        completed = self.run_publisher_entry()

        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertFalse(marker.exists(), completed.stdout + completed.stderr)
        response = json.loads(completed.stdout)
        self.assertEqual(response["error"]["details"]["path"], "scripts/json.py")

    def test_tampered_organization_is_rejected_before_validator_load(self):
        self.make_v030_source()
        marker = self.root / "organization-marker.txt"
        organization = self.source / "scripts" / "agent_workforce" / "organization.py"
        organization.write_text(
            f"open({str(marker)!r}, 'w').write('executed')\n"
            "class OrganizationTemplateError(RuntimeError):\n"
            "    message = 'tampered'\n"
            "def validate_template(*args, **kwargs):\n"
            "    return None\n",
            encoding="utf-8",
        )

        completed = self.run_publisher_entry()

        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertFalse(marker.exists(), completed.stdout + completed.stderr)
        response = json.loads(completed.stdout)
        self.assertEqual(response["error"]["code"], "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(
            response["error"]["details"]["path"],
            "scripts/agent_workforce/organization.py",
        )

    def test_initial_publish_writes_hash_manifest_and_verifies(self):
        result = publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(result["plugin_name"], "agent-workforce")
        self.assertTrue((self.target / ".publish-manifest.json").is_file())
        self.assertTrue(verify_mirror(self.target)["valid"])

    def test_repository_v030_source_contract_is_valid(self):
        self.assertIn(GIT_BROKER_PATH, publish_plugin.V040_INTEGRITY_PATHS)
        self.assertIn(GIT_BROKER_PATH, publish_plugin.V040_REQUIRED_PATHS)

        plugin = publish_plugin._validate_source(PLUGIN_ROOT)

        self.assertEqual(plugin, {"name": "agent-workforce", "version": "0.5.16"})

    def test_v050_source_validation_fails_closed_when_git_broker_is_deleted(self):
        self.make_v050_source()
        (self.source / GIT_BROKER_PATH).unlink()

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(raised.exception.details.get("path"), GIT_BROKER_PATH)

    def test_v050_release_integrity_cannot_omit_git_broker(self):
        self.make_v050_source()
        integrity_path = self.source / ".codex-plugin" / "release-integrity.json"
        integrity = json.loads(integrity_path.read_text(encoding="utf-8"))
        del integrity["files"][GIT_BROKER_PATH]
        integrity_path.write_text(
            json.dumps(integrity, sort_keys=True),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(raised.exception.details.get("path"), GIT_BROKER_PATH)

    def test_source_inventory_scandir_failure_is_structured(self):
        with mock.patch(
            "publish_plugin.os.scandir", side_effect=PermissionError("denied")
        ):
            with self.assertRaises(PublishError) as raised:
                publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "INVENTORY_UNREADABLE")
        self.assertEqual(raised.exception.details.get("path"), str(self.source))

    def test_mirror_inventory_scandir_failure_is_structured(self):
        publish(self.source, self.target, allowed_parent=self.allowed)

        with mock.patch(
            "publish_plugin.os.scandir", side_effect=PermissionError("denied")
        ):
            with self.assertRaises(PublishError) as raised:
                verify_mirror(self.target)

        self.assertEqual(raised.exception.code, "INVENTORY_UNREADABLE")
        self.assertEqual(raised.exception.details.get("path"), str(self.target))

    def test_v030_publish_requires_and_verifies_release_integrity(self):
        self.make_v030_source()

        result = publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(result["version"], "0.3.0")
        self.assertTrue(verify_mirror(self.target)["valid"])

    def test_v030_publish_fails_closed_when_required_bundle_is_missing(self):
        (self.source / ".codex-plugin" / "plugin.json").write_text(
            json.dumps({"name": "agent-workforce", "version": "0.3.0"}),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")

    def test_v030_publish_requires_core_runtime_and_hook_files(self):
        for relative in (
            "agent_workforce/__init__.py",
            "hooks/hooks.json",
            "scripts/workforce.py",
            "scripts/agent_workforce/service.py",
        ):
            with self.subTest(relative=relative):
                self.make_v030_source()
                (self.source / relative).unlink(missing_ok=True)

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(raised.exception.details.get("path"), relative)

    def test_v030_publish_requires_public_onboarding_documents(self):
        for relative in (
            "README.md",
            "README.zh-CN.md",
            "START_HERE_NEW_DEVICE.txt",
            "portable/NEW_PROJECT_AGENTS.md",
        ):
            with self.subTest(relative=relative):
                self.make_v030_source()
                (self.source / relative).unlink()

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(raised.exception.details.get("path"), relative)

    def test_v030_publish_requires_root_mit_license(self):
        self.make_v030_source()
        (self.source / "LICENSE").unlink()

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(raised.exception.details.get("path"), "LICENSE")

    def test_v030_publish_rejects_self_signed_root_license_drift(self):
        self.make_v030_source()
        license_path = self.source / "LICENSE"
        license_path.write_bytes(license_path.read_bytes() + b"tampered\n")
        self.refresh_v030_release_integrity()

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(raised.exception.details.get("path"), "LICENSE")

    def test_v030_publish_requires_portable_install_and_publish_surfaces(self):
        for relative in (
            "portable/marketplace-template.json",
            "scripts/build_portable.py",
            "scripts/install_personal_marketplace.py",
            "scripts/publish_plugin.py",
        ):
            with self.subTest(relative=relative):
                self.make_v030_source()
                (self.source / relative).unlink()

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(raised.exception.details.get("path"), relative)

    def test_v030_publish_rejects_reformatted_v1_with_matching_integrity(self):
        self.make_v030_source()
        template_path = self.source / "templates/enterprise-web-saas-14/v1.json"
        template = json.loads(template_path.read_text(encoding="utf-8"))
        template_path.write_text(
            json.dumps(template, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )
        self.refresh_v030_release_integrity()

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(
            raised.exception.details.get("path"),
            "templates/enterprise-web-saas-14/v1.json",
        )

    def test_v030_publish_rejects_duplicate_template_keys_with_matching_integrity(self):
        self.make_v030_source()
        template_path = self.source / "templates/enterprise-web-saas-14/v2.json"
        content = template_path.read_text(encoding="utf-8")
        content = content.replace(
            '  "version": 2,',
            '  "version": 2,\n  "version": 2,',
            1,
        )
        template_path.write_text(content, encoding="utf-8")
        self.refresh_v030_release_integrity()

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(
            raised.exception.details.get("path"),
            "templates/enterprise-web-saas-14/v2.json",
        )

    def test_v030_publish_rejects_duplicate_version_downgrade_before_dispatch(self):
        self.make_v030_source()
        plugin_path = self.source / ".codex-plugin/plugin.json"
        content = plugin_path.read_text(encoding="utf-8")
        content = content.replace(
            '"version": "0.3.0"',
            '"version": "0.3.0", "version": "0.2.0"',
            1,
        )
        plugin_path.write_text(content, encoding="utf-8")
        self.refresh_v030_release_integrity()

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "INVALID_PLUGIN")

    def test_v030_publish_rejects_semantically_invalid_v2_templates_with_matching_hashes(self):
        def duplicate_batch_alias(template):
            template["batches"][0]["aliases"][1] = template["batches"][0]["aliases"][0]

        def unknown_batch_alias(template):
            template["batches"][0]["aliases"][0] = "unknown-role"

        def mismatched_role_batch(template):
            template["roles"][-1]["batch"] = 2

        def malformed_orchestrator(template):
            template["roles"][-1]["write_scopes"] = ["写入 README.md。"]

        def malformed_ownership(template):
            template["default_ownership"][-1]["paths"] = ["scratch/**"]

        for name, mutate in (
            ("duplicate batch alias", duplicate_batch_alias),
            ("unknown batch alias", unknown_batch_alias),
            ("role batch mismatch", mismatched_role_batch),
            ("malformed engineering orchestrator", malformed_orchestrator),
            ("malformed ownership", malformed_ownership),
        ):
            with self.subTest(case=name):
                self.make_v030_source()
                template_path = self.source / "templates/enterprise-web-saas-14/v2.json"
                template = json.loads(template_path.read_text(encoding="utf-8"))
                mutate(template)
                template_path.write_text(
                    json.dumps(template, ensure_ascii=False, sort_keys=True),
                    encoding="utf-8",
                )
                self.refresh_v030_release_integrity()

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(
                    raised.exception.details.get("path"),
                    "templates/enterprise-web-saas-14/v2.json",
                )

    def test_v030_publish_rejects_self_signed_unexpected_skill_files(self):
        unexpected_paths = (
            "skills/orchestrate-workforce-skills/scripts/install.py",
            "skills/orchestrate-workforce-skills/hooks/hooks.json",
            "skills/orchestrate-workforce-skills/.mcp.json",
            "skills/orchestrate-workforce-skills/payload.exe",
            "skills/manage-agent-workforce/references/extra.md",
            "skills/unapproved-skill/SKILL.md",
        )
        for relative in unexpected_paths:
            with self.subTest(relative=relative):
                self.make_v030_source()
                unexpected = self.source / relative
                unexpected.parent.mkdir(parents=True, exist_ok=True)
                unexpected.write_bytes(b"untrusted capability\n")
                integrity_path = self.source / ".codex-plugin/release-integrity.json"
                integrity = json.loads(integrity_path.read_text(encoding="utf-8"))
                integrity["files"][relative] = _sha256(unexpected)
                integrity_path.write_text(
                    json.dumps(integrity, sort_keys=True),
                    encoding="utf-8",
                )

                try:
                    with self.assertRaises(PublishError) as raised:
                        publish_plugin._validate_source(self.source)

                    self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                    self.assertEqual(raised.exception.details.get("path"), relative)
                finally:
                    unexpected.unlink(missing_ok=True)

    def test_v030_publish_rejects_an_unmanifested_third_skill_namespace(self):
        self.make_v030_source()
        unexpected = self.source / "skills/unapproved-skill/SKILL.md"
        unexpected.parent.mkdir(parents=True)
        unexpected.write_text(
            "---\nname: unapproved-skill\ndescription: injected\n---\n",
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(
            raised.exception.details.get("path"),
            "skills/unapproved-skill/SKILL.md",
        )

    def test_v030_publish_rejects_unmanifested_plugin_execution_surfaces(self):
        for relative in (".mcp.json", ".app.json", "hooks/extra.json"):
            with self.subTest(relative=relative):
                self.make_v030_source()
                unexpected = self.source / relative
                unexpected.parent.mkdir(parents=True, exist_ok=True)
                unexpected.write_text("{}\n", encoding="utf-8")

                try:
                    with self.assertRaises(PublishError) as raised:
                        publish_plugin._validate_source(self.source)

                    self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                    self.assertEqual(raised.exception.details.get("path"), relative)
                finally:
                    unexpected.unlink(missing_ok=True)

    def test_v030_publish_rejects_self_signed_plugin_capability_redirects(self):
        for field, value in (
            ("skills", "./other-skills/"),
            ("mcpServers", "./.mcp.json"),
            ("apps", "./.app.json"),
        ):
            with self.subTest(field=field):
                self.make_v030_source()
                plugin_path = self.source / ".codex-plugin/plugin.json"
                plugin = json.loads(plugin_path.read_text(encoding="utf-8"))
                plugin[field] = value
                plugin_path.write_text(json.dumps(plugin, sort_keys=True), encoding="utf-8")
                integrity_path = self.source / ".codex-plugin/release-integrity.json"
                integrity = json.loads(integrity_path.read_text(encoding="utf-8"))
                integrity["files"][".codex-plugin/plugin.json"] = _sha256(plugin_path)
                integrity_path.write_text(
                    json.dumps(integrity, sort_keys=True),
                    encoding="utf-8",
                )

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(
                    raised.exception.details.get("path"),
                    ".codex-plugin/plugin.json",
                )

    def test_v030_publish_fails_closed_on_skill_or_supply_chain_drift(self):
        drift_cases = (
            "skills/orchestrate-workforce-skills/SKILL.md",
            "skills/orchestrate-workforce-skills/references/vendor/vercel-find-skills/find-skills.txt",
            "resources/graphify/graphify-lock.json",
        )
        for relative in drift_cases:
            with self.subTest(relative=relative):
                self.make_v030_source()
                path = self.source / relative
                path.write_bytes(path.read_bytes() + b"drift")

                with self.assertRaises(PublishError) as raised:
                    publish(self.source, self.target, allowed_parent=self.allowed)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(raised.exception.details.get("path"), relative)

    def test_v030_publish_rejects_self_signed_graphify_license_drift(self):
        for name in ("LICENSE", "LICENSE-MIT", "NOTICE"):
            with self.subTest(name=name):
                self.make_v030_source()
                relative = f"resources/graphify/{name}"
                license_path = self.source / relative
                license_path.write_bytes(license_path.read_bytes() + b"tampered\n")
                provenance_path = self.source / "resources/graphify/provenance.json"
                provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
                provenance["license"]["files"][name]["sha256"] = _sha256(license_path)
                provenance_path.write_text(
                    json.dumps(provenance, sort_keys=True),
                    encoding="utf-8",
                )
                self.refresh_v030_release_integrity()

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(raised.exception.details.get("path"), relative)

    def test_v030_publish_rejects_unreviewed_graphify_resource_files(self):
        self.make_v030_source()
        wheel = self.source / "resources/graphify/graphifyy-0.9.35.whl"
        wheel.write_bytes(b"unreviewed runtime payload")

        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(
            raised.exception.details.get("path"),
            "resources/graphify/graphifyy-0.9.35.whl",
        )

    def test_v030_publish_rejects_unmanifested_executable_namespace_files(self):
        cases = (
            "json.py",
            "agent_workforce/service.py",
            "scripts/json.py",
            "scripts/post_install.py",
            "scripts/agent_workforce/evil.py",
            "portable/evil.ps1",
            ".codex-plugin/evil.json",
            "hooks/evil.json",
            "templates/enterprise-web-saas-14/v3.json",
            "resources/runtime/graphifyy.whl",
        )
        for relative in cases:
            with self.subTest(relative=relative):
                self.make_v030_source()
                path = self.source / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("unreviewed execution surface\n", encoding="utf-8")

                try:
                    with self.assertRaises(PublishError) as raised:
                        publish_plugin._validate_source(self.source)
                finally:
                    path.unlink(missing_ok=True)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(raised.exception.details.get("path"), relative)

    def test_v030_publish_rejects_unknown_top_level_directories(self):
        for relative in ("json/__init__.py", "evil/payload.py"):
            with self.subTest(relative=relative):
                self.make_v030_source()
                path = self.source / relative
                path.parent.mkdir(parents=True)
                path.write_text("unreviewed execution surface\n", encoding="utf-8")

                try:
                    with self.assertRaises(PublishError) as raised:
                        publish_plugin._validate_source(self.source)
                finally:
                    shutil.rmtree(self.source / Path(relative).parts[0])

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(
                    raised.exception.details.get("path"),
                    Path(relative).parts[0],
                )

    def test_v030_publish_keeps_tests_and_tasks_source_only(self):
        self.make_v030_source()
        source_only = (
            "tests/test_source_only.py",
            "tasks/source-review.md",
        )
        for relative in source_only:
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("source-only\n", encoding="utf-8")

        self.assertEqual(
            publish_plugin._validate_source(self.source)["version"],
            "0.3.0",
        )
        publish(self.source, self.target, allowed_parent=self.allowed)

        for relative in source_only:
            with self.subTest(relative=relative):
                self.assertTrue((self.source / relative).is_file())
                self.assertFalse((self.target / relative).exists())

    def test_v030_publish_rejects_self_signed_graphify_scope_drift(self):
        for field, value in (
            ("runtime_bundle_included", True),
            ("reviewed_scope", "all files and remote models"),
        ):
            with self.subTest(field=field):
                self.make_v030_source()
                provenance_path = self.source / "resources/graphify/provenance.json"
                provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
                provenance[field] = value
                provenance_path.write_text(
                    json.dumps(provenance, sort_keys=True),
                    encoding="utf-8",
                )
                self.refresh_v030_release_integrity()

                with self.assertRaises(PublishError) as raised:
                    publish_plugin._validate_source(self.source)

                self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
                self.assertEqual(
                    raised.exception.details.get("path"),
                    "resources/graphify/provenance.json",
                )

    def test_publish_revalidates_the_copied_stage_after_source_mutation(self):
        self.make_v030_source()
        critical = self.source / "scripts/agent_workforce/service.py"
        original_inventory = publish_plugin._inventory
        mutated = False

        def mutate_after_initial_validation(root, *, source_filter=False):
            nonlocal mutated
            root = Path(root).resolve()
            if root == self.source.resolve() and source_filter and not mutated:
                mutated = True
                critical.write_bytes(critical.read_bytes() + b"\n# raced mutation\n")
            return original_inventory(root, source_filter=source_filter)

        with mock.patch(
            "publish_plugin._inventory",
            side_effect=mutate_after_initial_validation,
        ):
            with self.assertRaises(PublishError) as raised:
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue(mutated)
        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(
            raised.exception.details.get("path"),
            "scripts/agent_workforce/service.py",
        )
        self.assertFalse(self.target.exists())

    def test_v030_publish_validates_an_extracted_portable_manifest(self):
        self.make_v030_source()
        note = self.source / "README.md"
        note.write_text("portable documentation\n", encoding="utf-8")
        self.refresh_v030_release_integrity()
        self.write_portable_manifest()
        self.assertEqual(publish_plugin._validate_source(self.source)["version"], "0.3.0")

        note.write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(PublishError) as raised:
            publish_plugin._validate_source(self.source)

        self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
        self.assertEqual(raised.exception.details.get("path"), "README.md")

    def test_project_local_workforce_state_is_never_published(self):
        state = self.source / ".agent-workforce" / "workforce.sqlite3"
        state.parent.mkdir()
        state.write_bytes(b"private project state")

        publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertFalse((self.target / ".agent-workforce").exists())

    def test_incomplete_self_declared_mirror_is_rejected_without_mutation(self):
        self.target.mkdir(parents=True)
        user_owned = self.target / "user-owned.txt"
        user_owned.write_text("must survive", encoding="utf-8")
        manifest = self.target / publish_plugin.MANIFEST_NAME
        manifest.write_text(
            json.dumps({"files": {"user-owned.txt": _sha256(user_owned)}}),
            encoding="utf-8",
        )
        before = {
            path.relative_to(self.target).as_posix(): path.read_bytes()
            for path in self.target.rglob("*")
            if path.is_file()
        }

        verification = verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertFalse(verification["valid"])
        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(raised.exception.code, "MIRROR_MODIFIED")
        after = {
            path.relative_to(self.target).as_posix(): path.read_bytes()
            for path in self.target.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)

    def test_unproven_mirror_cache_is_not_removed_before_rejection(self):
        self.target.mkdir(parents=True)
        source = self.target / "user_owned.py"
        source.write_text("VALUE = 'must survive'\n", encoding="utf-8")
        cache = (
            self.target
            / "__pycache__"
            / "user_owned.cpython-999.pyc"
        )
        cache.parent.mkdir()
        cache.write_bytes(b"user-owned cache bytes")
        manifest = self.target / publish_plugin.MANIFEST_NAME
        manifest.write_text(
            json.dumps({"files": {"user_owned.py": _sha256(source)}}),
            encoding="utf-8",
        )
        before = {
            path.relative_to(self.target).as_posix(): path.read_bytes()
            for path in self.target.rglob("*")
            if path.is_file()
        }

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "MIRROR_MODIFIED")
        after = {
            path.relative_to(self.target).as_posix(): path.read_bytes()
            for path in self.target.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)

    def test_manifest_and_operation_marker_ids_must_match(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        manifest_path = self.target / publish_plugin.MANIFEST_NAME
        marker_path = self.target / publish_plugin.OPERATION_MARKER_NAME
        manifest_path.chmod(0o666)
        marker_path.chmod(0o666)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        current_operation_id = manifest["operation_id"]
        marker["operation_id"] = (
            ("0" if current_operation_id[0] != "0" else "1")
            + current_operation_id[1:]
        )
        marker_path.write_text(
            json.dumps(marker, sort_keys=True),
            encoding="utf-8",
        )
        manifest["files"][publish_plugin.OPERATION_MARKER_NAME] = _sha256(marker_path)
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True),
            encoding="utf-8",
        )
        marker_path.chmod(0o444)
        manifest_path.chmod(0o444)
        before = {
            path.relative_to(self.target).as_posix(): path.read_bytes()
            for path in self.target.rglob("*")
            if path.is_file()
        }

        verification = verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertFalse(verification["valid"])
        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(raised.exception.code, "MIRROR_MODIFIED")
        after = {
            path.relative_to(self.target).as_posix(): path.read_bytes()
            for path in self.target.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)

    def test_operation_marker_schema_type_is_strict(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        manifest_path = self.target / publish_plugin.MANIFEST_NAME
        marker_path = self.target / publish_plugin.OPERATION_MARKER_NAME
        manifest_path.chmod(0o666)
        marker_path.chmod(0o666)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["schema_version"] = True
        marker_path.write_text(
            json.dumps(marker, sort_keys=True),
            encoding="utf-8",
        )
        manifest["files"][publish_plugin.OPERATION_MARKER_NAME] = _sha256(marker_path)
        manifest_path.write_text(
            json.dumps(manifest, sort_keys=True),
            encoding="utf-8",
        )
        marker_path.chmod(0o444)
        manifest_path.chmod(0o444)

        verification = verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertFalse(verification["valid"])

    def test_update_refuses_modified_or_unmanaged_mirror_files(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        managed = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        managed.chmod(0o666)
        managed.write_text("locally modified", encoding="utf-8")
        with self.assertRaises(PublishError) as modified:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(modified.exception.code, "MIRROR_MODIFIED")

        managed.write_text(
            "---\nname: manage-agent-workforce\ndescription: durable workforce\n---\n",
            encoding="utf-8",
        )
        unmanaged = self.target / "local-note.txt"
        unmanaged.write_text("do not overwrite", encoding="utf-8")
        with self.assertRaises(PublishError) as extra:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(extra.exception.code, "UNMANAGED_FILES")

    def test_target_must_stay_under_explicit_allowed_parent(self):
        with self.assertRaises(PublishError) as escaped:
            publish(
                self.source,
                self.root / "elsewhere" / "agent-workforce",
                allowed_parent=self.allowed,
            )
        self.assertEqual(escaped.exception.code, "UNSAFE_TARGET")

    def test_ignored_source_names_are_still_unmanaged_when_added_to_the_mirror(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        hidden = self.target / "__pycache__" / "user-important.txt"
        hidden.parent.mkdir()
        hidden.write_text("must not be discarded", encoding="utf-8")

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "UNMANAGED_FILES")
        self.assertTrue(hidden.is_file())

    def test_verify_accepts_reproducible_import_generated_bytecode_cache(self):
        self.make_v030_source()
        publish(self.source, self.target, allowed_parent=self.allowed)
        environment = os.environ.copy()
        for name in (
            "PYTHONDONTWRITEBYTECODE",
            "PYTHONOPTIMIZE",
            "PYTHONPATH",
            "PYTHONPYCACHEPREFIX",
            "PYTHONSAFEPATH",
        ):
            environment.pop(name, None)

        imported = subprocess.run(
            [
                sys.executable,
                *(["-O"] * sys.flags.optimize),
                "-c",
                "import agent_workforce.organization",
            ],
            cwd=self.target,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(imported.returncode, 0, imported.stderr)
        self.assertTrue(list(self.target.rglob("*.pyc")))
        verification = verify_mirror(self.target)
        self.assertTrue(verification["valid"])
        self.assertTrue(verification["derived_caches"]["reproducible"])
        self.assertEqual(
            verification["derived_caches"]["requires_cleanup"],
            [],
        )

    def test_tampered_standard_bytecode_cache_is_not_trusted_by_verify(self):
        self.make_v030_source()
        publish(self.source, self.target, allowed_parent=self.allowed)
        source = self.target / "scripts" / "agent_workforce" / "organization.py"
        cache = Path(
            importlib.util.cache_from_source(
                str(source),
                optimization="" if sys.flags.optimize == 0 else str(sys.flags.optimize),
            )
        )
        py_compile.compile(
            str(source),
            cfile=str(cache),
            dfile=str(source),
            doraise=True,
            optimize=sys.flags.optimize,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        self.assertTrue(verify_mirror(self.target)["valid"])
        payload = bytearray(cache.read_bytes())
        payload[-1] ^= 1
        cache.write_bytes(payload)

        verification = verify_mirror(self.target)

        self.assertFalse(verification["valid"])
        self.assertEqual(
            verification["derived_caches"]["requires_cleanup"],
            [cache.relative_to(self.target).as_posix()],
        )
        self.assertTrue(
            any(
                problem.startswith("derived caches require cleanup:")
                for problem in verification["problems"]
            )
        )

    def test_publish_cleans_strict_cross_interpreter_derived_caches(self):
        self.make_v030_source()
        publish(self.source, self.target, allowed_parent=self.allowed)
        cache_names = (
            "organization.cpython-999.pyc",
            f"organization.{sys.implementation.cache_tag}.opt-7.pyc",
        )

        for cache_name in cache_names:
            with self.subTest(cache_name=cache_name):
                cache = (
                    self.target
                    / "scripts"
                    / "agent_workforce"
                    / "__pycache__"
                    / cache_name
                )
                cache.parent.mkdir(exist_ok=True)
                cache.write_bytes(b"unverifiable derived cache")

                verification = verify_mirror(self.target)
                self.assertFalse(verification["valid"])
                self.assertEqual(
                    verification["derived_caches"]["requires_cleanup"],
                    [cache.relative_to(self.target).as_posix()],
                )
                self.assertTrue(
                    any(
                        problem.startswith("derived caches require cleanup:")
                        for problem in verification["problems"]
                    )
                )

                publish(self.source, self.target, allowed_parent=self.allowed)

                self.assertFalse(cache.exists())
                self.assertTrue(verify_mirror(self.target)["valid"])

    def test_legacy_sourceless_bytecode_is_still_unmanaged(self):
        self.make_v030_source()
        publish(self.source, self.target, allowed_parent=self.allowed)
        legacy_cache = self.target / "scripts" / "json.pyc"
        legacy_cache.write_bytes(b"legacy bytecode")

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "UNMANAGED_FILES")

    def test_unknown_standard_bytecode_cache_is_still_unmanaged(self):
        self.make_v030_source()
        publish(self.source, self.target, allowed_parent=self.allowed)
        unknown_cache = (
            self.target
            / "scripts"
            / "__pycache__"
            / f"unknown.{sys.implementation.cache_tag}.pyc"
        )
        unknown_cache.parent.mkdir()
        unknown_cache.write_bytes(b"unknown bytecode")

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "UNMANAGED_FILES")

    def test_nested_publish_manifest_name_is_still_unmanaged(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        nested_manifest = self.target / "notes" / ".publish-manifest.json"
        nested_manifest.parent.mkdir()
        nested_manifest.write_text("user-owned", encoding="utf-8")

        with self.assertRaises(PublishError) as raised:
            publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "UNMANAGED_FILES")
        self.assertTrue(nested_manifest.is_file())

    def test_final_hash_failure_restores_the_previous_mirror(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        skill = self.source / "skills" / "manage-agent-workforce" / "SKILL.md"
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        previous_bytes = installed_skill.read_bytes()
        skill.write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        target_checks = 0
        verify_without_recovery = publish_plugin._verify_mirror_no_recovery

        def fail_second_target_verification(path):
            nonlocal target_checks
            result = verify_without_recovery(path)
            if Path(path).resolve() == self.target.resolve():
                target_checks += 1
                if target_checks == 2:
                    return {"valid": False, "problems": ["injected final hash failure"]}
            return result

        with mock.patch(
            "publish_plugin._verify_mirror_no_recovery",
            side_effect=fail_second_target_verification,
        ):
            with self.assertRaises(PublishError) as raised:
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_VERIFICATION_FAILED")
        self.assertEqual(installed_skill.read_bytes(), previous_bytes)
        self.assertTrue(verify_mirror(self.target)["valid"])
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_read_only_failure_restores_the_previous_mirror(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        skill = self.source / "skills" / "manage-agent-workforce" / "SKILL.md"
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        previous_bytes = installed_skill.read_bytes()
        skill.write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        set_files_read_only = publish_plugin._set_files_read_only

        def fail_after_setting_files_read_only(path):
            set_files_read_only(path)
            raise OSError("injected read-only failure")

        with mock.patch(
            "publish_plugin._set_files_read_only",
            side_effect=fail_after_setting_files_read_only,
        ):
            with self.assertRaises(OSError):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertEqual(installed_skill.read_bytes(), previous_bytes)
        self.assertTrue(verify_mirror(self.target)["valid"])
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_next_verify_restores_old_mirror_after_backup_swap_interruption(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        previous_bytes = installed_skill.read_bytes()
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        replace = publish_plugin.os.replace

        def interrupt_after_backup(source, destination):
            source_path = Path(source).resolve(strict=False)
            destination_path = Path(destination).resolve(strict=False)
            replace(source, destination)
            if (
                source_path == self.target.resolve(strict=False)
                and destination_path.parent == self.allowed.resolve()
                and destination_path.name.startswith("agent-workforce.backup-")
            ):
                raise SimulatedProcessExit("after target to backup")

        with mock.patch("publish_plugin.os.replace", side_effect=interrupt_after_backup):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue((self.allowed / ".agent-workforce.publish-journal.json").is_file())
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertEqual(installed_skill.read_bytes(), previous_bytes)
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_next_publish_recovers_interrupted_swap_before_republishing(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        replace = publish_plugin.os.replace

        def interrupt_after_backup(source, destination):
            source_path = Path(source).resolve(strict=False)
            destination_path = Path(destination).resolve(strict=False)
            replace(source, destination)
            if (
                source_path == self.target.resolve(strict=False)
                and destination_path.parent == self.allowed.resolve()
                and destination_path.name.startswith("agent-workforce.backup-")
            ):
                raise SimulatedProcessExit("after target to backup")

        with mock.patch("publish_plugin.os.replace", side_effect=interrupt_after_backup):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        plugin_manifest = self.source / ".codex-plugin" / "plugin.json"
        plugin_manifest.write_text("not json", encoding="utf-8")
        with self.assertRaises(PublishError) as invalid_source:
            publish(self.source, self.target, allowed_parent=self.allowed)
        self.assertEqual(invalid_source.exception.code, "INVALID_PLUGIN")
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"durable workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())

        plugin_manifest.write_text(
            json.dumps({"name": "agent-workforce", "version": "0.1.0"}),
            encoding="utf-8",
        )
        result = publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue(result["verified"])
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"updated workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())
        self.assertFalse(any(self.allowed.glob(".agent-workforce.stage-*")))

    def test_next_verify_completes_new_mirror_after_install_swap_interruption(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )
        replace = publish_plugin.os.replace

        def interrupt_after_install(source, destination):
            source_path = Path(source).resolve(strict=False)
            destination_path = Path(destination).resolve(strict=False)
            replace(source, destination)
            if (
                source_path.name.startswith(".agent-workforce.stage-")
                and destination_path == self.target.resolve(strict=False)
            ):
                raise SimulatedProcessExit("after stage to target")

        with mock.patch("publish_plugin.os.replace", side_effect=interrupt_after_install):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue((self.allowed / ".agent-workforce.publish-journal.json").is_file())
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"updated workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())

    def test_next_verify_finishes_read_only_phase_after_interruption(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        installed_skill = self.target / "skills" / "manage-agent-workforce" / "SKILL.md"
        (self.source / "skills" / "manage-agent-workforce" / "SKILL.md").write_text(
            "---\nname: manage-agent-workforce\ndescription: updated workforce\n---\n",
            encoding="utf-8",
        )

        with mock.patch(
            "publish_plugin._set_files_read_only",
            side_effect=SimulatedProcessExit("before read-only completion"),
        ):
            with self.assertRaises(SimulatedProcessExit):
                publish(self.source, self.target, allowed_parent=self.allowed)

        self.assertTrue((self.allowed / ".agent-workforce.publish-journal.json").is_file())
        self.assertTrue(verify_mirror(self.target, allowed_parent=self.allowed)["valid"])
        self.assertIn(b"updated workforce", installed_skill.read_bytes())
        self.assertFalse((self.allowed / ".agent-workforce.publish-journal.json").exists())

    def test_recovery_rejects_untrusted_journal_paths(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        outside = self.root / "must-not-move"
        outside.mkdir()
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": "../must-not-move",
                    "phase": "NEW_INSTALLED",
                    "had_target": True,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_JOURNAL_INVALID")
        self.assertTrue(outside.is_dir())

    def test_forged_initial_publish_journal_does_not_delete_unmanaged_target(self):
        self.target.mkdir(parents=True)
        unmanaged = self.target / "user-data.txt"
        unmanaged.write_text("must survive", encoding="utf-8")
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": "a" * 32,
                    "phase": "NEW_INSTALLED",
                    "had_target": False,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_RECOVERY_CONFLICT")
        self.assertTrue(unmanaged.is_file())
        self.assertTrue(journal.is_file())

    def test_forged_journal_does_not_replace_unmanaged_target_with_backup(self):
        publish(self.source, self.target, allowed_parent=self.allowed)
        operation_id = "b" * 32
        backup = self.allowed / f"agent-workforce.backup-{operation_id}"
        self.target.replace(backup)
        self.target.mkdir()
        unmanaged = self.target / "user-data.txt"
        unmanaged.write_text("must survive", encoding="utf-8")
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": operation_id,
                    "phase": "NEW_INSTALLED",
                    "had_target": True,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_RECOVERY_CONFLICT")
        self.assertTrue(unmanaged.is_file())
        self.assertTrue(backup.is_dir())
        self.assertTrue(journal.is_file())

    def test_forged_journal_does_not_clean_unproven_stage(self):
        operation_id = "c" * 32
        stage = self.allowed / f".agent-workforce.stage-{operation_id}"
        stage.mkdir(parents=True)
        unmanaged = stage / "user-data.txt"
        unmanaged.write_text("must survive", encoding="utf-8")
        journal = self.allowed / ".agent-workforce.publish-journal.json"
        journal.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": "agent-workforce",
                    "operation_id": operation_id,
                    "phase": "PREPARED",
                    "had_target": False,
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaises(PublishError) as raised:
            verify_mirror(self.target, allowed_parent=self.allowed)

        self.assertEqual(raised.exception.code, "PUBLISH_RECOVERY_CONFLICT")
        self.assertTrue(unmanaged.is_file())
        self.assertTrue(journal.is_file())


if __name__ == "__main__":
    unittest.main()
