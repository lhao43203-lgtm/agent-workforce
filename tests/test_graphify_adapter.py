from __future__ import annotations

import json
import io
import hashlib
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_workforce.graphify_adapter import (
    PINNED_GRAPHIFY_SKILL_SHA256,
    PINNED_GRAPHIFY_VERSION,
    GraphifyAdapter,
    _run_bounded_text,
    inspect_graphify_runtime,
)
from agent_workforce.graphify_worker import (
    MAX_GRAPH_BYTES,
    MAX_MANIFEST_BYTES,
    WorkerError,
    _build_code_map,
    _code_source_revision,
    _graphify_environment,
    _load_graph,
    _read_ignore_lines,
    _validate_graph,
    _validate_manifest,
    main as graphify_worker_main,
)
from agent_workforce.service import Workforce


@contextmanager
def _file_link_or_reparse_marker(link: Path, target: Path):
    """Use a real link where permitted, otherwise emulate the reparse predicate."""
    try:
        link.symlink_to(target)
    except OSError:
        link.write_bytes(target.read_bytes())
        original = Path.is_symlink

        def marked(candidate: Path) -> bool:
            return candidate == link or original(candidate)

        with patch.object(Path, "is_symlink", marked):
            yield
    else:
        yield


def _write_ready_map(project: Path) -> dict[str, Path]:
    source = project / "src" / "sample.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    if not source.exists():
        source.write_text("value = 1\n", encoding="utf-8")
    output = project / "graphify-out"
    output.mkdir(exist_ok=True)
    graph = {
        "directed": True,
        "nodes": [{"id": "sample", "source_file": "src/sample.py"}],
        "links": [],
    }
    manifest = {
        "src/sample.py": {
            "ast_hash": "a" * 32,
            "semantic_hash": "b" * 32,
            "mtime": 1.0,
        }
    }
    graph_bytes = json.dumps(
        graph, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8") + b"\n"
    manifest_bytes = json.dumps(
        manifest, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8") + b"\n"
    state = {
        "schema_version": 1,
        "state": "READY",
        "graphify_version": PINNED_GRAPHIFY_VERSION,
        "graph_sha256": hashlib.sha256(graph_bytes).hexdigest(),
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "generated_at": "2026-08-08T00:00:00Z",
        "scan_root": ".",
        "source_revision": _code_source_revision(project, project),
        "directed": True,
        "privacy_mode": "LOCAL_CODE_AST_ONLY",
    }
    paths = {
        "graph": output / "graph.json",
        "manifest": output / "manifest.json",
        "state": output / "map-state.json",
    }
    for path in paths.values():
        if path.exists() or path.is_symlink():
            path.unlink()
    paths["graph"].write_bytes(graph_bytes)
    paths["manifest"].write_bytes(manifest_bytes)
    paths["state"].write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return paths


class GraphifyRuntimeInspectorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.python = self.root / ("python.exe" if os.name == "nt" else "python")
        self.python.touch()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_default_subprocess_runner_bounds_stdout_before_loading_it_in_memory(self):
        with patch(
            "agent_workforce.graphify_adapter.tempfile.TemporaryFile",
            side_effect=AssertionError("bounded output must not use a temporary file"),
        ):
            completed = _run_bounded_text(
                subprocess.run,
                [sys.executable, "-c", "print('x' * 4096)"],
                max_output_bytes=64,
                timeout=10,
                check=False,
            )

        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(len(completed.stdout.encode("utf-8")), 65)

    def test_default_subprocess_runner_terminates_continuous_stdout_at_limit(self):
        started = time.monotonic()

        completed = _run_bounded_text(
            subprocess.run,
            [
                sys.executable,
                "-c",
                (
                    "import sys,time\n"
                    "while True:\n"
                    " sys.stdout.write('x' * 4096)\n"
                    " sys.stdout.flush()\n"
                    " time.sleep(0.01)\n"
                ),
            ],
            max_output_bytes=4096,
            timeout=2,
            check=False,
        )

        self.assertLess(time.monotonic() - started, 1.5)
        self.assertNotEqual(completed.returncode, 0)
        self.assertEqual(len(completed.stdout.encode("utf-8")), 4097)

    def test_custom_runner_seam_rejects_oversized_text(self):
        def runner(command, **_kwargs):
            return subprocess.CompletedProcess(
                command,
                0,
                stdout="x" * 65,
                stderr="",
            )

        with self.assertRaises(subprocess.SubprocessError):
            _run_bounded_text(
                runner,
                ["test-only-runner"],
                max_output_bytes=64,
                timeout=10,
                check=False,
            )

    def test_runtime_probe_terminates_an_oversized_real_subprocess(self):
        oversized_probe = (
            "import sys,time\n"
            "sys.stdout.write('x' * 8192)\n"
            "sys.stdout.flush()\n"
            "time.sleep(3)\n"
        )
        started = time.monotonic()

        with patch(
            "agent_workforce.graphify_adapter._RUNTIME_PROBE",
            oversized_probe,
        ), patch("agent_workforce.graphify_adapter._MAX_OUTPUT_BYTES", 4096):
            result = inspect_graphify_runtime(
                environ={},
                candidates=[Path(sys.executable)],
                runner=subprocess.run,
                dependency_lock=self.lock(),
                dependency_lock_trusted=True,
            )

        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(result["state"], "MISSING")

    def _runner(self, payload: dict[str, object]):
        def run(command, **_kwargs):
            self.assertEqual(Path(command[0]), self.python)
            self.assertIn("-I", command)
            self.assertIn("-S", command)
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(payload),
                stderr="",
            )

        return run

    @staticmethod
    def lock(dependencies=None):
        locked_dependencies = []
        for dependency in dependencies or []:
            locked_dependencies.append(
                {
                    "record_sha256": "b" * 64,
                    "payload_manifest_sha256": "c" * 64,
                    **dependency,
                }
            )
        return {
            "schema_version": 1,
            "target": {"os": "windows", "arch": "x86_64", "python": "3.12"},
            "root": {
                "name": "graphifyy",
                "version": PINNED_GRAPHIFY_VERSION,
                "record_sha256": "b" * 64,
                "payload_manifest_sha256": "c" * 64,
            },
            "dependencies": locked_dependencies,
        }

    @staticmethod
    def probe(
        version=PINNED_GRAPHIFY_VERSION,
        *,
        verified=True,
        distributions=None,
        target=None,
    ):
        installed = {
            "graphifyy": {
                "version": version,
                "record_verified": verified,
                "record_sha256": "b" * 64,
                "payload_manifest_sha256": "c" * 64,
            }
        }
        installed.update(
            {
                name: {
                    "record_sha256": "b" * 64,
                    "payload_manifest_sha256": "c" * 64,
                    **evidence,
                }
                for name, evidence in (distributions or {}).items()
            }
        )
        return {
            "version": version,
            "record_verified": verified,
            "distributions": installed,
            "duplicate_distributions": [],
            "unowned_executable_files": {},
            "target": target
            or {"os": "windows", "arch": "x86_64", "python": "3.12"},
        }

    def test_disabled_short_circuits_without_probing(self):
        called = False

        def runner(*_args, **_kwargs):
            nonlocal called
            called = True
            raise AssertionError("disabled capability must not execute a runtime")

        result = inspect_graphify_runtime(
            environ={"AGENT_WORKFORCE_GRAPHIFY_DISABLED": "1"},
            candidates=[self.python],
            runner=runner,
        )

        self.assertEqual(result["state"], "DISABLED")
        self.assertFalse(called)

    def test_missing_mismatch_unverified_and_ready_are_distinct(self):
        missing = inspect_graphify_runtime(
            environ={},
            candidates=[self.root / "missing-python"],
            runner=self._runner({}),
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )
        mismatch = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(self.probe("0.9.34")),
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )
        unverified = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(self.probe(verified=False)),
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )
        ready = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(self.probe()),
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )

        self.assertEqual(missing["state"], "MISSING")
        self.assertEqual(mismatch["state"], "VERSION_MISMATCH")
        self.assertEqual(unverified["state"], "INTEGRITY_UNVERIFIED")
        self.assertEqual(ready["state"], "READY")
        self.assertTrue(ready["dependency_lock_verified"])
        self.assertNotIn("python_path", ready)

    def test_dependency_version_or_payload_drift_is_integrity_unverified(self):
        lock = self.lock(
            [{"name": "networkx", "version": "3.6.1", "sha256": ["a" * 64]}]
        )
        wrong_version = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(
                self.probe(
                    distributions={
                        "networkx": {"version": "3.6.0", "record_verified": True}
                    }
                )
            ),
            dependency_lock=lock,
            dependency_lock_trusted=True,
        )
        modified_files = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(
                self.probe(
                    distributions={
                        "networkx": {"version": "3.6.1", "record_verified": False}
                    }
                )
            ),
            dependency_lock=lock,
            dependency_lock_trusted=True,
        )
        recomputed_record = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(
                self.probe(
                    distributions={
                        "networkx": {
                            "version": "3.6.1",
                            "record_verified": True,
                            "record_sha256": "d" * 64,
                            "payload_manifest_sha256": "d" * 64,
                        }
                    }
                )
            ),
            dependency_lock=lock,
            dependency_lock_trusted=True,
        )
        record_only_drift = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(
                self.probe(
                    distributions={
                        "networkx": {
                            "version": "3.6.1",
                            "record_verified": True,
                            "record_sha256": "d" * 64,
                            "payload_manifest_sha256": "c" * 64,
                        }
                    }
                )
            ),
            dependency_lock=lock,
            dependency_lock_trusted=True,
        )

        self.assertEqual(wrong_version["state"], "INTEGRITY_UNVERIFIED")
        self.assertEqual(modified_files["state"], "INTEGRITY_UNVERIFIED")
        self.assertEqual(recomputed_record["state"], "INTEGRITY_UNVERIFIED")
        self.assertEqual(record_only_drift["state"], "INTEGRITY_UNVERIFIED")
        self.assertFalse(wrong_version["dependency_lock_verified"])

    def test_unexpected_distribution_or_executable_file_is_unverified(self):
        extra_distribution = self.probe(
            distributions={
                "unexpected-evil": {
                    "version": "1.0",
                    "record_verified": True,
                }
            }
        )
        extra_file = self.probe()
        extra_file["unowned_executable_files"] = {"sitecustomize.py": "d" * 64}

        for probe in (extra_distribution, extra_file):
            with self.subTest(probe=probe):
                result = inspect_graphify_runtime(
                    environ={},
                    candidates=[self.python],
                    runner=self._runner(probe),
                    dependency_lock=self.lock(),
                    dependency_lock_trusted=True,
                )
                self.assertEqual(result["state"], "INTEGRITY_UNVERIFIED")
                self.assertFalse(result["dependency_lock_verified"])

    def test_duplicate_distribution_is_unverified(self):
        probe = self.probe()
        probe["duplicate_distributions"] = ["graphifyy"]

        result = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(probe),
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )

        self.assertEqual(result["state"], "INTEGRITY_UNVERIFIED")

    def test_runtime_target_must_match_the_available_lock(self):
        result = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(
                self.probe(target={"os": "linux", "arch": "x86_64", "python": "3.12"})
            ),
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )

        self.assertEqual(result["state"], "INTEGRITY_UNVERIFIED")
        self.assertFalse(result["dependency_lock_verified"])

    def test_injected_lock_hash_syntax_is_not_trusted_supply_chain_evidence(self):
        fake_lock = self.lock(
            [{"name": "networkx", "version": "3.6.1", "sha256": ["0" * 64]}]
        )
        result = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(
                self.probe(
                    distributions={
                        "networkx": {"version": "3.6.1", "record_verified": True}
                    }
                )
            ),
            dependency_lock=fake_lock,
        )

        self.assertEqual(result["state"], "INTEGRITY_UNVERIFIED")
        self.assertFalse(result["dependency_lock_verified"])

    def test_installed_skill_hash_is_evidence_not_catalog_availability(self):
        skill = self.root / "SKILL.md"
        skill.write_text("local skill snapshot", encoding="utf-8")
        result = inspect_graphify_runtime(
            environ={},
            candidates=[self.python],
            runner=self._runner(self.probe()),
            skill_paths=[skill],
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )

        self.assertEqual(result["state"], "READY")
        self.assertFalse(result["installed_skill_snapshot_match"])
        self.assertEqual(result["expected_skill_sha256"], PINNED_GRAPHIFY_SKILL_SHA256)
        self.assertNotIn("available_now", result)

    def test_runtime_probe_receives_only_a_sanitized_environment(self):
        observed_environment = None

        def runner(command, **kwargs):
            nonlocal observed_environment
            observed_environment = kwargs.get("env")
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(self.probe()),
                stderr="",
            )

        result = inspect_graphify_runtime(
            environ={
                "SYSTEMROOT": r"C:\\Windows",
                "PATH": r"C:\\Windows\\System32",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "must-not-leak",
                "CODEX_THREAD_ID": "must-not-leak",
                "INTERNAL_PASSWORD": "must-not-leak",
                "SSH_AUTH_SOCK": "must-not-leak",
                "HTTPS_PROXY": "https://secret@example.invalid",
            },
            candidates=[self.python],
            runner=runner,
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )

        self.assertEqual(result["state"], "READY")
        self.assertEqual(observed_environment["SYSTEMROOT"], r"C:\\Windows")
        self.assertEqual(observed_environment["PATH"], r"C:\\Windows\\System32")
        for key in (
            "AGENT_WORKFORCE_SESSION_CAPABILITY",
            "CODEX_THREAD_ID",
            "INTERNAL_PASSWORD",
            "SSH_AUTH_SOCK",
            "HTTPS_PROXY",
        ):
            self.assertNotIn(key, observed_environment)

    def test_runtime_probe_uses_an_ephemeral_profile_and_temp(self):
        observed_environment = None
        host_home = self.root / "host-home"
        host_temp = self.root / "host-temp"

        def runner(command, **kwargs):
            nonlocal observed_environment
            observed_environment = kwargs["env"]
            for key in (
                "HOME",
                "USERPROFILE",
                "APPDATA",
                "LOCALAPPDATA",
                "TEMP",
                "TMP",
            ):
                self.assertTrue(Path(observed_environment[key]).is_dir())
            return subprocess.CompletedProcess(
                command,
                0,
                stdout=json.dumps(self.probe()),
                stderr="",
            )

        result = inspect_graphify_runtime(
            environ={
                "SYSTEMROOT": r"C:\\Windows",
                "PATH": r"C:\\Windows\\System32",
                "HOME": str(host_home),
                "USERPROFILE": str(host_home),
                "APPDATA": str(host_home / "AppData" / "Roaming"),
                "LOCALAPPDATA": str(host_home / "AppData" / "Local"),
                "TEMP": str(host_temp),
                "TMP": str(host_temp),
            },
            candidates=[self.python],
            runner=runner,
            dependency_lock=self.lock(),
            dependency_lock_trusted=True,
        )

        self.assertEqual(result["state"], "READY")
        self.assertEqual(observed_environment["SYSTEMROOT"], r"C:\\Windows")
        self.assertEqual(observed_environment["PATH"], r"C:\\Windows\\System32")
        for key in (
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "TEMP",
            "TMP",
        ):
            self.assertNotIn(str(host_home), observed_environment[key])
            self.assertNotIn(str(host_temp), observed_environment[key])


class GraphifyAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name).resolve()
        self.python = self.project / ("python.exe" if os.name == "nt" else "python")
        self.python.touch()
        self.calls: list[dict[str, object]] = []

    def tearDown(self):
        self.temp_dir.cleanup()

    def runtime(self, state: str = "READY") -> dict[str, object]:
        return {
            "state": state,
            "version": PINNED_GRAPHIFY_VERSION,
            "_python": str(self.python),
            "record_verified": state == "READY",
        }

    def runner(self, command, **kwargs):
        self.calls.append({"command": command, **kwargs})
        payload = {
            "ok": True,
            "code": "GRAPHIFY_QUERY_COMPLETED",
            "data": {"nodes": []},
            "nextActions": [],
        }
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(payload), stderr=""
        )

    @staticmethod
    def identity(alias: str = "engineering-orchestrator", ownership: str = "FINAL"):
        def resolve(_write: bool):
            return {
                "alias": alias,
                "employee_id": "emp_" + "a" * 32,
                "role_id": "role_" + "b" * 32,
                "ownership_status": ownership,
            }

        return resolve

    def adapter(self, **overrides) -> GraphifyAdapter:
        options = {
            "project_root": self.project,
            "environ": {
                "OPENAI_API_KEY": "must-not-leak",
                "GEMINI_API_KEY": "must-not-leak",
                "MOONSHOT_API_KEY": "must-not-leak",
                "AWS_SECRET_ACCESS_KEY": "must-not-leak",
                "GRAPHIFY_ALLOW_LOCAL_PROVIDERS": "1",
                "GRAPHIFY_OUT": "outside-project",
                "GRAPHIFY_QUERY_LOG_ENABLE": "1",
                "GRAPHIFY_QUERY_LOG": "outside.log",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "must-not-leak",
                "CODEX_THREAD_ID": "must-not-leak",
                "INTERNAL_PASSWORD": "must-not-leak",
                "SSH_AUTH_SOCK": "must-not-leak",
                "HTTPS_PROXY": "https://secret@example.invalid",
            },
            "runtime_probe": lambda: self.runtime(),
            "identity_resolver": self.identity(),
            "runner": self.runner,
        }
        options.update(overrides)
        return GraphifyAdapter(**options)

    def test_build_requires_orchestrator_and_final_ownership(self):
        wrong_role = self.adapter(identity_resolver=self.identity("frontend-engineer"))
        draft = self.adapter(identity_resolver=self.identity(ownership="DRAFT"))

        denied_role = wrong_role.execute("build-code", {})
        denied_draft = draft.execute("build-code", {})

        self.assertFalse(denied_role["ok"])
        self.assertEqual(denied_role["error"]["code"], "GRAPHIFY_WRITE_FORBIDDEN")
        self.assertFalse(denied_draft["ok"])
        self.assertEqual(
            denied_draft["error"]["code"], "ORGANIZATION_OWNERSHIP_NOT_FINAL"
        )
        self.assertEqual(self.calls, [])

    def test_read_query_is_available_to_an_active_non_owner(self):
        adapter = self.adapter(identity_resolver=self.identity("backend-engineer"))

        result = adapter.execute("query", {"text": "order creation path"})

        self.assertTrue(result["ok"])
        self.assertEqual(len(self.calls), 1)

    def test_worker_environment_removes_remote_backends_and_query_logging(self):
        result = self.adapter().execute("query", {"text": "safe local query"})

        self.assertTrue(result["ok"])
        call = self.calls[0]
        child_environment = call["env"]
        self.assertEqual(child_environment["GRAPHIFY_QUERY_LOG_DISABLE"], "1")
        self.assertNotIn("GRAPHIFY_QUERY_LOG_ENABLE", child_environment)
        self.assertNotIn("GRAPHIFY_QUERY_LOG", child_environment)
        self.assertNotIn("OPENAI_API_KEY", child_environment)
        self.assertNotIn("GEMINI_API_KEY", child_environment)
        self.assertNotIn("MOONSHOT_API_KEY", child_environment)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", child_environment)
        self.assertNotIn("GRAPHIFY_ALLOW_LOCAL_PROVIDERS", child_environment)
        self.assertNotIn("GRAPHIFY_OUT", child_environment)
        self.assertNotIn("AGENT_WORKFORCE_SESSION_CAPABILITY", child_environment)
        self.assertNotIn("CODEX_THREAD_ID", child_environment)
        self.assertNotIn("INTERNAL_PASSWORD", child_environment)
        self.assertNotIn("SSH_AUTH_SOCK", child_environment)
        self.assertNotIn("HTTPS_PROXY", child_environment)
        command = call["command"]
        self.assertEqual(Path(command[0]), Path(sys.executable))
        self.assertIn("-I", command)
        self.assertIn("-S", command)
        self.assertTrue(any(str(item).startswith("pycache_prefix=") for item in command))
        self.assertNotIn("-m graphify", " ".join(command).casefold())
        self.assertNotIn("must-not-leak", " ".join(str(item) for item in command))

    def test_missing_runtime_degrades_without_invoking_worker(self):
        adapter = self.adapter(runtime_probe=lambda: self.runtime("MISSING"))

        result = adapter.execute("query", {"text": "anything"})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "GRAPHIFY_UNAVAILABLE")
        self.assertTrue(result["error"]["retryable"])
        self.assertEqual(self.calls, [])

    def test_status_rejects_oversized_graph_before_reading_it(self):
        output = self.project / "graphify-out"
        output.mkdir()
        graph = output / "graph.json"
        with graph.open("wb") as handle:
            handle.truncate(128 * 1024 * 1024 + 1)
        (output / "map-state.json").write_text("{}", encoding="utf-8")

        with patch.object(
            Path,
            "read_bytes",
            side_effect=AssertionError("oversized graph must not be loaded"),
        ):
            result = self.adapter().execute("status")

        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["state"], "STALE")

    def test_status_rejects_oversized_map_state_before_parsing_it(self):
        output = self.project / "graphify-out"
        output.mkdir()
        (output / "graph.json").write_text(
            '{"directed":true,"nodes":[],"links":[]}\n', encoding="utf-8"
        )
        with (output / "map-state.json").open("wb") as handle:
            handle.truncate(64 * 1024 + 1)

        with patch.object(
            Path,
            "read_text",
            side_effect=AssertionError("oversized state must not be parsed"),
        ):
            result = self.adapter().execute("status")

        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["state"], "STALE")

    def test_status_requires_present_hash_bound_and_strict_manifest(self):
        def missing(paths):
            paths["manifest"].unlink()

        def hash_mismatch(paths):
            paths["manifest"].write_text(
                json.dumps(
                    {
                        "src/other.py": {
                            "ast_hash": "c" * 32,
                            "semantic_hash": "d" * 32,
                            "mtime": 2.0,
                        }
                    }
                ),
                encoding="utf-8",
            )

        def invalid_schema_with_matching_hash(paths):
            invalid = b"{}\n"
            paths["manifest"].write_bytes(invalid)
            state = json.loads(paths["state"].read_text(encoding="utf-8"))
            state["manifest_sha256"] = hashlib.sha256(invalid).hexdigest()
            paths["state"].write_text(json.dumps(state), encoding="utf-8")

        for name, mutate in (
            ("missing", missing),
            ("hash-mismatch", hash_mismatch),
            ("invalid-schema", invalid_schema_with_matching_hash),
        ):
            with self.subTest(name=name):
                paths = _write_ready_map(self.project)
                mutate(paths)

                result = self.adapter().execute("status")

                self.assertTrue(result["ok"])
                self.assertEqual(result["data"]["state"], "STALE")

    def test_status_rejects_oversized_manifest_before_parsing_it(self):
        paths = _write_ready_map(self.project)
        with paths["manifest"].open("wb") as handle:
            handle.truncate(MAX_MANIFEST_BYTES + 1)

        with patch.object(
            Path,
            "read_bytes",
            side_effect=AssertionError("oversized manifest must not be loaded"),
        ):
            result = self.adapter().execute("status")

        self.assertTrue(result["ok"])
        self.assertEqual(result["data"]["state"], "STALE")

    def test_status_rejects_linked_graph_and_state_artifacts(self):
        output = self.project / "graphify-out"
        output.mkdir()
        for linked_name in ("graph", "manifest", "state"):
            with self.subTest(linked_name=linked_name):
                paths = _write_ready_map(self.project)
                artifact = paths[linked_name]
                target = self.project / f"{artifact.name}.target.bin"
                target.write_bytes(artifact.read_bytes())
                artifact.unlink()
                with _file_link_or_reparse_marker(artifact, target):
                    result = self.adapter().execute("status")

                self.assertTrue(result["ok"])
                self.assertEqual(result["data"]["state"], "STALE")

    def test_second_hop_environment_uses_an_isolated_home(self):
        sandbox = self.project / "worker-environment"
        with patch.dict(
            os.environ,
            {
                "SYSTEMROOT": r"C:\\Windows",
                "PATH": r"C:\\Windows\\System32",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "must-not-leak",
                "GITHUB_TOKEN": "must-not-leak",
                "OPENAI_API_KEY": "must-not-leak",
            },
            clear=True,
        ):
            child = _graphify_environment(sandbox)

        self.assertEqual(Path(child["HOME"]), sandbox / "home")
        self.assertEqual(Path(child["USERPROFILE"]), sandbox / "home")
        self.assertTrue(Path(child["APPDATA"]).is_dir())
        self.assertTrue(Path(child["TEMP"]).is_dir())
        self.assertNotIn("AGENT_WORKFORCE_SESSION_CAPABILITY", child)
        self.assertNotIn("GITHUB_TOKEN", child)
        self.assertNotIn("OPENAI_API_KEY", child)

    def test_scan_root_cannot_escape_project(self):
        result = self.adapter().execute("build-code", {"scan_root": "../outside"})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "GRAPHIFY_PATH_ESCAPE")
        self.assertEqual(self.calls, [])


class GraphifyWorkerIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name).resolve()
        source = self.project / "src"
        source.mkdir()
        (source / "sample.py").write_text(
            "def greet(name: str) -> str:\n"
            "    return format_name(name)\n\n"
            "def format_name(name: str) -> str:\n"
            "    return name.strip().title()\n",
            encoding="utf-8",
        )
        (self.project / "README.md").write_text(
            "CUSTOMER-DOCUMENT-MUST-NOT-BE-INDEXED", encoding="utf-8"
        )
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=2,
            command_id="graphify-integration-bootstrap",
            session_id="thread-controller",
        )
        slot = next(
            item
            for item in self.workforce.organization_status()["slots"]
            if item["alias"] == "engineering-orchestrator"
        )
        self.session_id = "thread-engineering-orchestrator"
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=slot["slot_id"],
            command_id="graphify-integration-ticket",
            issuer_session_id="thread-controller",
            issuer_session_capability=bootstrap["session_capability"],
            target_session_id=self.session_id,
        )
        self.workforce.claim_template_role(
            slot_id=slot["slot_id"],
            session_id=self.session_id,
            claim_token=ticket["claim_token"],
            session_capability=ticket["session_capability"],
            acceptance=ticket["acceptance"],
            command_id="graphify-integration-claim",
        )
        self.session_capability = ticket["session_capability"]
        with self.workforce.database.immediate() as connection:
            organization = connection.execute(
                "SELECT organization_id, ownership_revision FROM organizations"
            ).fetchone()
            connection.execute(
                """
                UPDATE organization_ownership_policies
                SET status = 'FINAL', finalized_at = created_at
                WHERE organization_id = ? AND revision = ?
                """,
                (organization["organization_id"], organization["ownership_revision"]),
            )
            connection.execute(
                "UPDATE organizations SET ownership_status = 'FINAL' WHERE organization_id = ?",
                (organization["organization_id"],),
            )
        self.runtime = inspect_graphify_runtime()

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    @staticmethod
    def identity(_write: bool) -> dict[str, object]:
        return {
            "alias": "engineering-orchestrator",
            "employee_id": "emp_" + "a" * 32,
            "role_id": "role_" + "b" * 32,
            "ownership_status": "FINAL",
        }

    def adapter(self) -> GraphifyAdapter:
        return GraphifyAdapter(
            project_root=self.project,
            environ={
                **os.environ,
                "OPENAI_API_KEY": "must-not-leak",
                "CODEX_THREAD_ID": self.session_id,
                "AGENT_WORKFORCE_SESSION_CAPABILITY": self.session_capability,
            },
            runtime_probe=lambda: self.runtime,
        )

    def test_standalone_worker_rejects_missing_workforce_authorization(self):
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO("{}")), redirect_stdout(output):
            exit_code = graphify_worker_main(
                [
                    "--project-root",
                    str(self.project),
                    "--action",
                    "build-code",
                ]
            )

        response = json.loads(output.getvalue())
        self.assertEqual(exit_code, 0)
        self.assertFalse(response["ok"])
        self.assertEqual(
            response["error"]["code"], "GRAPHIFY_AUTHORIZATION_REQUIRED"
        )

    def test_source_revision_tracks_pinned_graphify_code_extensions(self):
        component = self.project / "src" / "App.vue"
        component.write_text("<template><main /></template>\n", encoding="utf-8")
        before = _code_source_revision(self.project, self.project)

        component.write_text("<template><section /></template>\n", encoding="utf-8")
        after = _code_source_revision(self.project, self.project)

        self.assertNotEqual(before, after)

    def test_source_revision_tracks_ignore_rules_but_skips_generated_targets(self):
        ignore_file = self.project / ".gitignore"
        ignore_file.write_text("ignored.py\n", encoding="utf-8")
        ignored = self.project / "ignored.py"
        ignored.write_text("old = True\n", encoding="utf-8")
        package_lock = self.project / "package-lock.json"
        package_lock.write_text('{"lockfileVersion": 1}\n', encoding="utf-8")
        generated = self.project / "target" / "generated.rs"
        generated.parent.mkdir()
        generated.write_text("fn generated() {}\n", encoding="utf-8")
        before = _code_source_revision(self.project, self.project)

        ignored.write_text("old = False\n", encoding="utf-8")
        after_ignored_change = _code_source_revision(self.project, self.project)
        self.assertEqual(before, after_ignored_change)

        package_lock.write_text('{"lockfileVersion": 3}\n', encoding="utf-8")
        after_lock_change = _code_source_revision(self.project, self.project)
        self.assertEqual(before, after_lock_change)

        generated.write_text("fn changed_generated() {}\n", encoding="utf-8")
        after_generated_change = _code_source_revision(self.project, self.project)
        self.assertEqual(before, after_generated_change)

        ignore_file.write_text("different.py\n", encoding="utf-8")
        after_ignore_change = _code_source_revision(self.project, self.project)
        self.assertNotEqual(before, after_ignore_change)

    def test_source_revision_tracks_ancestor_ignore_rules_for_nested_scan_root(self):
        (self.project / ".git").mkdir()
        ignore_file = self.project / ".graphifyignore"
        ignore_file.write_text("legacy.py\n", encoding="utf-8")
        before = _code_source_revision(self.project, self.project / "src")

        ignore_file.write_text("generated.py\n", encoding="utf-8")
        after = _code_source_revision(self.project, self.project / "src")

        self.assertNotEqual(before, after)

    def test_source_revision_stops_outer_ignores_at_nested_vcs_scan_root(self):
        for marker in (".git", ".hg"):
            with self.subTest(marker=marker):
                nested = self.project / f"nested-{marker[1:]}"
                nested.mkdir()
                (nested / marker).mkdir()
                ignored = nested / "ignored.py"
                ignored.write_text("value = 1\n", encoding="utf-8")
                (self.project / ".gitignore").write_text(
                    f"{nested.name}/ignored.py\n",
                    encoding="utf-8",
                )
                before = _code_source_revision(self.project, nested)

                ignored.write_text("value = 2\n", encoding="utf-8")
                after = _code_source_revision(self.project, nested)

                self.assertNotEqual(before, after)

    def test_nested_git_controls_use_project_relative_portable_paths(self):
        revisions = []
        for nested_name in ("one", "two"):
            project = self.project / f"project-{nested_name}"
            nested = project / nested_name
            git_directory = project / "git-control"
            exclude = git_directory / "info" / "exclude"
            nested.mkdir(parents=True)
            exclude.parent.mkdir(parents=True)
            exclude.write_text("ignored.py\n", encoding="utf-8")
            (nested / ".git").write_text(
                f"gitdir: ../{git_directory.name}\n",
                encoding="utf-8",
            )
            revisions.append(_code_source_revision(project, nested))

        self.assertNotEqual(revisions[0], revisions[1])

    def test_source_revision_applies_parent_repo_ignores_and_subproject_unignore(self):
        repository = self.project / "repository"
        subproject = repository / "apps" / "portal"
        git_directory = repository / ".git"
        git_exclude = git_directory / "info" / "exclude"
        git_exclude.parent.mkdir(parents=True)
        git_exclude.write_text("excluded-by-info.py\n", encoding="utf-8")
        subproject.mkdir(parents=True)
        parent_ignore = repository / ".gitignore"
        child_ignore = subproject / ".gitignore"
        parent_ignore.write_text("ignored.py\nkeep.py\n", encoding="utf-8")
        child_ignore.write_text("!keep.py\n", encoding="utf-8")
        ignored = subproject / "ignored.py"
        excluded_by_info = subproject / "excluded-by-info.py"
        kept = subproject / "keep.py"
        ignored.write_text("value = 1\n", encoding="utf-8")
        excluded_by_info.write_text("value = 1\n", encoding="utf-8")
        kept.write_text("value = 1\n", encoding="utf-8")
        before = _code_source_revision(subproject, subproject)

        ignored.write_text("value = 2\n", encoding="utf-8")
        excluded_by_info.write_text("value = 2\n", encoding="utf-8")
        after_ignored_sources = _code_source_revision(subproject, subproject)
        self.assertEqual(before, after_ignored_sources)

        kept.write_text("value = 2\n", encoding="utf-8")
        after_unignored_source = _code_source_revision(subproject, subproject)
        self.assertNotEqual(before, after_unignored_source)

        git_exclude.write_text("different.py\n", encoding="utf-8")
        after_parent_control_change = _code_source_revision(subproject, subproject)
        self.assertNotEqual(after_unignored_source, after_parent_control_change)

    def test_source_revision_uses_parent_ignore_rules_for_non_git_vcs_roots(self):
        repository = self.project / "mercurial-repository"
        subproject = repository / "apps" / "portal"
        (repository / ".hg").mkdir(parents=True)
        subproject.mkdir(parents=True)
        parent_ignore = repository / ".graphifyignore"
        hidden = subproject / "hidden.py"
        parent_ignore.write_text("hidden.py\n", encoding="utf-8")
        hidden.write_text("value = 1\n", encoding="utf-8")
        before = _code_source_revision(subproject, subproject)

        hidden.write_text("value = 2\n", encoding="utf-8")
        after_ignored_change = _code_source_revision(subproject, subproject)
        self.assertEqual(before, after_ignored_change)

        parent_ignore.write_text("different.py\n", encoding="utf-8")
        after_parent_rule_change = _code_source_revision(subproject, subproject)
        self.assertNotEqual(before, after_parent_rule_change)

    def test_source_revision_fails_closed_at_the_git_ancestor_limit(self):
        deep_project = self.project
        for index in range(18):
            deep_project /= f"level-{index}"
        deep_project.mkdir(parents=True)
        (deep_project / "sample.py").write_text("value = 1\n", encoding="utf-8")

        with self.assertRaises(WorkerError) as raised:
            _code_source_revision(deep_project, deep_project)

        self.assertEqual(raised.exception.code, "GRAPHIFY_VCS_DISCOVERY_LIMIT")

    def test_source_revision_tracks_linked_worktree_git_info_exclude(self):
        git_directory = self.project / ".git-data"
        exclude = git_directory / "info" / "exclude"
        exclude.parent.mkdir(parents=True)
        exclude.write_text("legacy.py\n", encoding="utf-8")
        (self.project / ".git").write_text(
            "gitdir: .git-data\n", encoding="utf-8"
        )
        before = _code_source_revision(self.project, self.project)

        exclude.write_text("generated.py\n", encoding="utf-8")
        after = _code_source_revision(self.project, self.project)

        self.assertNotEqual(before, after)

    def test_source_revision_skips_pinned_dynamic_noise_directories(self):
        noisy_sources = (
            self.project / "demo_venv" / "generated.py",
            self.project / "env" / "generated.py",
            self.project / "coverage" / "generated.py",
            self.project / "__tests__" / "snapshots" / "generated.py",
            self.project / ".claude" / "worktrees" / "generated.py",
        )
        for source in noisy_sources:
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text("old = True\n", encoding="utf-8")
        (self.project / "env" / "pyvenv.cfg").write_text("home=x\n", encoding="utf-8")
        (self.project / "coverage" / "coverage.xml").write_text(
            "<coverage />\n", encoding="utf-8"
        )
        before = _code_source_revision(self.project, self.project)

        for source in noisy_sources:
            source.write_text("old = False\n", encoding="utf-8")
        after = _code_source_revision(self.project, self.project)

        self.assertEqual(before, after)

    def test_source_revision_fails_closed_when_walk_cannot_read_a_subtree(self):
        def failing_walk(_root, **kwargs):
            kwargs["onerror"](PermissionError("denied"))
            return iter(())

        with patch("agent_workforce.graphify_worker.os.walk", failing_walk):
            with self.assertRaises(WorkerError) as raised:
                _code_source_revision(self.project, self.project)

        self.assertEqual(raised.exception.code, "GRAPHIFY_SOURCE_UNREADABLE")

    def test_source_revision_rejects_source_identity_swap_before_open(self):
        source = self.project / "src" / "sample.py"
        replacement = self.project / "replacement.bin"
        replacement.write_text("value = 2\n", encoding="utf-8")
        original_open = Path.open
        swapped = False

        def racing_open(path, *args, **kwargs):
            nonlocal swapped
            if path == source and not swapped:
                swapped = True
                os.replace(replacement, source)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", racing_open):
            with self.assertRaises(WorkerError) as raised:
                _code_source_revision(self.project, self.project)

        self.assertTrue(swapped)
        self.assertEqual(raised.exception.code, "GRAPHIFY_SOURCE_UNSAFE")

    def test_source_revision_enforces_the_streamed_byte_limit(self):
        project = self.project / "bounded-source"
        project.mkdir()
        source = project / "sample.py"
        source.write_bytes(b"x")
        original_open = Path.open

        class GrowingReader:
            def __init__(self, handle):
                self.handle = handle
                self.grown = False

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                self.handle.close()

            def fileno(self):
                return self.handle.fileno()

            def read(self, size=-1):
                if not self.grown:
                    self.grown = True
                    with original_open(source, "ab") as writer:
                        writer.write(b"12345")
                return self.handle.read(size)

        def growing_open(path, *args, **kwargs):
            handle = original_open(path, *args, **kwargs)
            if path == source and args[:1] == ("rb",):
                return GrowingReader(handle)
            return handle

        with (
            patch.object(Path, "open", growing_open),
            patch("agent_workforce.graphify_worker.MAX_SOURCE_BYTES", 4),
        ):
            with self.assertRaises(WorkerError) as raised:
                _code_source_revision(project, project)

        self.assertEqual(raised.exception.code, "GRAPHIFY_SOURCE_TOO_LARGE")

    def test_ignore_reader_rejects_reparse_and_non_regular_controls(self):
        target = self.project / "ignore-target"
        target.write_text("ignored.py\n", encoding="utf-8")
        linked = self.project / "linked-ignore"
        with _file_link_or_reparse_marker(linked, target):
            with self.assertRaises(WorkerError) as linked_error:
                _read_ignore_lines(linked)
        self.assertEqual(linked_error.exception.code, "GRAPHIFY_SOURCE_UNSAFE")

        directory = self.project / "ignore-directory"
        directory.mkdir()
        with self.assertRaises(WorkerError) as directory_error:
            _read_ignore_lines(directory)
        self.assertEqual(directory_error.exception.code, "GRAPHIFY_SOURCE_UNSAFE")

    def test_ignore_reader_rejects_identity_and_size_changes(self):
        identity_control = self.project / "identity.ignore"
        identity_control.write_text("old.py\n", encoding="utf-8")
        replacement = self.project / "replacement.ignore"
        replacement.write_text("new.py\n", encoding="utf-8")
        original_open = Path.open
        swapped = False

        def racing_open(path, *args, **kwargs):
            nonlocal swapped
            if path == identity_control and not swapped:
                swapped = True
                os.replace(replacement, identity_control)
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", racing_open):
            with self.assertRaises(WorkerError) as identity_error:
                _read_ignore_lines(identity_control)
        self.assertTrue(swapped)
        self.assertEqual(identity_error.exception.code, "GRAPHIFY_SOURCE_UNSAFE")

        growing_control = self.project / "growing.ignore"
        growing_control.write_bytes(b"x")

        class GrowingReader:
            def __init__(self, handle):
                self.handle = handle
                self.grown = False

            def __enter__(self):
                return self

            def __exit__(self, *exc_info):
                self.handle.close()

            def fileno(self):
                return self.handle.fileno()

            def read(self, size=-1):
                if not self.grown:
                    self.grown = True
                    with original_open(growing_control, "ab") as writer:
                        writer.write(b"y")
                return self.handle.read(size)

        def growing_open(path, *args, **kwargs):
            handle = original_open(path, *args, **kwargs)
            if path == growing_control and args[:1] == ("rb",):
                return GrowingReader(handle)
            return handle

        with patch.object(Path, "open", growing_open):
            with self.assertRaises(WorkerError) as size_error:
                _read_ignore_lines(growing_control)
        self.assertEqual(size_error.exception.code, "GRAPHIFY_SOURCE_UNSAFE")

    def test_source_revision_rejects_oversized_nested_ignore_before_reading_it(self):
        nested = self.project / "src" / "nested"
        nested.mkdir()
        ignore = nested / ".gitignore"
        with ignore.open("wb") as handle:
            handle.truncate(4 * 1024 * 1024 + 1)

        with self.assertRaises(WorkerError) as raised:
            _code_source_revision(self.project, self.project)

        self.assertEqual(raised.exception.code, "GRAPHIFY_SOURCE_TOO_LARGE")

    def test_source_revision_tracks_all_pinned_extensionless_shebangs(self):
        expected_interpreters = (
            "dash",
            "julia",
            "ksh",
            "lua",
            "nodejs",
            "python2",
            "rscript",
            "tcsh",
            "zsh",
        )
        for interpreter in expected_interpreters:
            with self.subTest(interpreter=interpreter):
                script = self.project / "src" / f"tool-{interpreter}"
                script.write_text(
                    f"#!/usr/bin/env {interpreter}\nold\n", encoding="utf-8"
                )
                before = _code_source_revision(self.project, self.project)
                script.write_text(
                    f"#!/usr/bin/env {interpreter}\nnew\n", encoding="utf-8"
                )
                after = _code_source_revision(self.project, self.project)
                self.assertNotEqual(before, after)

        env_forms = (
            "#!/usr/bin/env -Spython3 -u",
            "#!/usr/bin/env --split-string=python3 -u",
            "#!/usr/bin/env -vSpython3 -u",
            "#!/usr/bin/env FOO-BAR=1 python3",
            "#!/usr/bin/env -a custom python3",
            "#!/usr/bin/env --argv0 custom python3",
        )
        for index, shebang in enumerate(env_forms):
            with self.subTest(shebang=shebang):
                script = self.project / "src" / f"env-tool-{index}"
                script.write_text(f"{shebang}\nold\n", encoding="utf-8")
                before = _code_source_revision(self.project, self.project)
                script.write_text(f"{shebang}\nnew\n", encoding="utf-8")
                after = _code_source_revision(self.project, self.project)
                self.assertNotEqual(before, after)

        unsupported = self.project / "src" / "not-code"
        unsupported.write_text("#!/usr/bin/env\nold\n", encoding="utf-8")
        before = _code_source_revision(self.project, self.project)
        unsupported.write_text("#!/usr/bin/env\nnew\n", encoding="utf-8")
        after = _code_source_revision(self.project, self.project)
        self.assertEqual(before, after)

        unsupported.write_text(
            "#!/usr/bin/env --unknown python3\nold\n", encoding="utf-8"
        )
        before = _code_source_revision(self.project, self.project)
        unsupported.write_text(
            "#!/usr/bin/env --unknown python3\nnew\n", encoding="utf-8"
        )
        after = _code_source_revision(self.project, self.project)
        self.assertEqual(before, after)

    def test_graph_schema_rejects_missing_or_dangling_endpoints_and_absolute_metadata(self):
        invalid_graphs = (
            {"nodes": [{"source_file": "src/a.py"}], "edges": []},
            {
                "nodes": [
                    {"id": "dup", "source_file": "src/a.py"},
                    {"id": "dup", "source_file": "src/b.py"},
                ],
                "edges": [],
            },
            {
                "nodes": [{"id": "a", "source_file": "src/a.py"}],
                "edges": [{"source": "a", "target": "missing", "source_file": "src/a.py"}],
            },
            {
                "nodes": [
                    {
                        "id": "a",
                        "source_file": "src/a.py",
                        "debug_path": r"C:\\Users\\alice\\venv\\python.exe",
                    }
                ],
                "edges": [],
            },
        )

        for graph in invalid_graphs:
            with self.subTest(graph=graph), self.assertRaises(WorkerError):
                _validate_graph(graph, self.project)

    def test_graph_schema_rejects_noncanonical_source_files(self):
        invalid_paths = (
            "C:secret.py",
            "a:b",
            ".",
            "./src/a.py",
            "src//a.py",
            r"src\a.py",
            "src/line\nbreak.py",
        )

        for source_file in invalid_paths:
            node_graph = {
                "nodes": [{"id": "a", "source_file": source_file}],
                "edges": [],
            }
            edge_graph = {
                "nodes": [
                    {"id": "a", "source_file": "src/a.py"},
                    {"id": "b", "source_file": "src/b.py"},
                ],
                "edges": [
                    {
                        "source": "a",
                        "target": "b",
                        "source_file": source_file,
                    }
                ],
            }
            for graph in (node_graph, edge_graph):
                with self.subTest(source_file=source_file, graph=graph):
                    with self.assertRaises(WorkerError):
                        _validate_graph(graph, self.project)

    def test_graph_schema_rejects_links_and_edges_shadowing_each_other(self):
        graph = {
            "nodes": [{"id": "a", "source_file": "src/a.py"}],
            "links": [],
            "edges": [],
        }

        with self.assertRaises(WorkerError) as raised:
            _validate_graph(graph, self.project)

        self.assertEqual(raised.exception.code, "GRAPHIFY_INVALID_GRAPH")

    def test_graph_sources_must_be_in_manifest_and_selected_scan_root(self):
        manifest = {
            "src/sample.py": {
                "ast_hash": "a" * 32,
                "semantic_hash": "b" * 32,
                "mtime": 1.0,
            }
        }
        invalid_contracts = (
            (
                {
                    "nodes": [{"id": "a", "source_file": "src/missing.py"}],
                    "edges": [],
                },
                ".",
            ),
            (
                {
                    "nodes": [
                        {"id": "a", "source_file": "src/sample.py"},
                        {"id": "b", "source_file": "src/sample.py"},
                    ],
                    "edges": [
                        {
                            "source": "a",
                            "target": "b",
                            "source_file": "src/missing.py",
                        }
                    ],
                },
                ".",
            ),
            (
                {
                    "nodes": [{"id": "a", "source_file": "outside.py"}],
                    "edges": [],
                },
                "src",
            ),
        )

        for graph, scan_root in invalid_contracts:
            with self.subTest(graph=graph, scan_root=scan_root):
                with self.assertRaises(WorkerError):
                    _validate_graph(
                        graph,
                        self.project,
                        manifest=manifest,
                        scan_root=scan_root,
                    )

    def test_manifest_schema_is_strict_and_portable(self):
        valid = {
            "src/sample.py": {
                "ast_hash": "a" * 32,
                "semantic_hash": "b" * 32,
                "mtime": 1.0,
            }
        }
        self.assertEqual(_validate_manifest(valid), valid)

        for manifest in (
            {},
            {"src/sample.py": "not-an-entry"},
            {"src/sample.py": {"ast_hash": "not-a-hash", "mtime": 1.0}},
            {r"C:\\repo\\sample.py": valid["src/sample.py"]},
            {"C:secret.py": valid["src/sample.py"]},
            {"a:b": valid["src/sample.py"]},
            {".": valid["src/sample.py"]},
            {"./src/sample.py": valid["src/sample.py"]},
            {"src//sample.py": valid["src/sample.py"]},
            {r"src\sample.py": valid["src/sample.py"]},
            {"src/line\nbreak.py": valid["src/sample.py"]},
            {
                "src/sample.py": {
                    **valid["src/sample.py"],
                    "debug_path": r"C:\\Users\\alice\\secret",
                }
            },
        ):
            with self.subTest(manifest=manifest), self.assertRaises(WorkerError):
                _validate_manifest(manifest)

    def _run_fake_build(
        self,
        graph: dict[str, object],
        manifest: dict[str, object],
        *,
        scan_root: str = ".",
    ):
        graph_text = json.dumps(graph, ensure_ascii=False, separators=(",", ":"))
        manifest_text = json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":")
        )

        def fake_extract(command, **_kwargs):
            stage_root = Path(command[command.index("--out") + 1])
            stage_output = stage_root / "graphify-out"
            stage_output.mkdir(parents=True, exist_ok=True)
            (stage_output / "graph.json").write_text(graph_text, encoding="utf-8")
            (stage_output / "manifest.json").write_text(
                manifest_text, encoding="utf-8"
            )
            return subprocess.CompletedProcess(command, 0)

        with patch(
            "agent_workforce.graphify_worker.subprocess.run",
            side_effect=fake_extract,
        ):
            return _build_code_map(
                self.project,
                {"scan_root": scan_root},
                refresh=False,
                runtime_python=Path(sys.executable),
            )

    def test_build_rejects_graph_source_missing_from_manifest(self):
        graph = {
            "nodes": [{"id": "a", "source_file": "src/missing.py"}],
            "edges": [],
        }
        manifest = {
            "src/sample.py": {
                "ast_hash": "a" * 32,
                "semantic_hash": "b" * 32,
                "mtime": 1.0,
            }
        }

        with self.assertRaises(WorkerError) as raised:
            self._run_fake_build(graph, manifest)

        self.assertEqual(raised.exception.code, "GRAPHIFY_INVALID_GRAPH")

    def test_build_rejects_manifest_that_exceeds_limit_after_normalization(self):
        graph = {
            "nodes": [{"id": "a", "source_file": "sample.py"}],
            "edges": [],
        }
        manifest = {
            "sample.py": {
                "ast_hash": "a" * 32,
                "semantic_hash": "b" * 32,
                "mtime": 1.0,
            }
        }
        raw_size = len(
            json.dumps(
                manifest, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )

        with patch(
            "agent_workforce.graphify_worker.MAX_MANIFEST_BYTES", raw_size
        ):
            with self.assertRaises(WorkerError) as raised:
                self._run_fake_build(graph, manifest, scan_root="src")

        self.assertEqual(raised.exception.code, "GRAPHIFY_MANIFEST_TOO_LARGE")

    def test_query_and_refresh_reject_missing_or_tampered_manifest(self):
        def missing(paths):
            paths["manifest"].unlink()

        def tampered(paths):
            paths["manifest"].write_text(
                json.dumps(
                    {
                        "src/other.py": {
                            "ast_hash": "c" * 32,
                            "semantic_hash": "d" * 32,
                            "mtime": 2.0,
                        }
                    }
                ),
                encoding="utf-8",
            )

        for name, mutate in (("missing", missing), ("tampered", tampered)):
            with self.subTest(name=name):
                paths = _write_ready_map(self.project)
                mutate(paths)

                with self.assertRaises(WorkerError):
                    _load_graph(self.project)
                with patch(
                    "agent_workforce.graphify_worker.subprocess.run",
                    side_effect=AssertionError("untrusted refresh base must not run"),
                ):
                    with self.assertRaises(WorkerError):
                        _build_code_map(
                            self.project,
                            {"scan_root": "."},
                            refresh=True,
                            runtime_python=Path(sys.executable),
                        )

    def test_refresh_does_not_seed_extractor_with_old_manifest_cache(self):
        _write_ready_map(self.project)

        def fake_extract(command, **_kwargs):
            stage_root = Path(command[command.index("--out") + 1])
            stage_output = stage_root / "graphify-out"
            seeded_with_manifest = (stage_output / "manifest.json").exists()
            graph = {
                "nodes": [
                    {
                        "id": "stale" if seeded_with_manifest else "fresh",
                        "source_file": "src/sample.py",
                    }
                ],
                "edges": [],
            }
            manifest = {
                "src/sample.py": {
                    "ast_hash": "a" * 32,
                    "semantic_hash": "b" * 32,
                    "mtime": 1.0,
                }
            }
            (stage_output / "graph.json").write_text(
                json.dumps(graph), encoding="utf-8"
            )
            (stage_output / "manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            return subprocess.CompletedProcess(command, 0)

        with patch(
            "agent_workforce.graphify_worker.subprocess.run",
            side_effect=fake_extract,
        ):
            _build_code_map(
                self.project,
                {"scan_root": "."},
                refresh=True,
                runtime_python=Path(sys.executable),
            )

        graph = json.loads(
            (self.project / "graphify-out" / "graph.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual([node["id"] for node in graph["nodes"]], ["fresh"])

    def test_refresh_timeout_marks_existing_map_stale(self):
        output = self.project / "graphify-out"
        _write_ready_map(self.project)

        with patch(
            "agent_workforce.graphify_worker.subprocess.run",
            side_effect=subprocess.TimeoutExpired(["graphify"], 840),
        ):
            with self.assertRaises(WorkerError) as raised:
                _build_code_map(
                    self.project,
                    {"scan_root": "."},
                    refresh=True,
                    runtime_python=Path(sys.executable),
                )

        self.assertEqual(raised.exception.code, "GRAPHIFY_BUILD_TIMEOUT")
        state = json.loads((output / "map-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "STALE")

    def _refresh_artifacts(self) -> Path:
        paths = _write_ready_map(self.project)
        return paths["graph"].parent

    def test_refresh_rejects_oversized_existing_artifacts_before_extraction(self):
        limits = {
            "graph.json": MAX_GRAPH_BYTES,
            "manifest.json": MAX_MANIFEST_BYTES,
        }

        for artifact_name, limit in limits.items():
            with self.subTest(artifact_name=artifact_name):
                output = self._refresh_artifacts()
                with (output / artifact_name).open("wb") as handle:
                    handle.truncate(limit + 1)

                with patch(
                    "agent_workforce.graphify_worker.subprocess.run",
                    side_effect=AssertionError("extractor must not run"),
                ):
                    with self.assertRaises(WorkerError) as raised:
                        _build_code_map(
                            self.project,
                            {"scan_root": "."},
                            refresh=True,
                            runtime_python=Path(sys.executable),
                        )

                self.assertEqual(raised.exception.code, "GRAPHIFY_ARTIFACT_TOO_LARGE")
                state = json.loads(
                    (output / "map-state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(state["state"], "STALE")

    def test_refresh_and_query_reject_linked_artifacts_without_following_them(self):
        for artifact_name in (
            "graph.json",
            "map-state.json",
            "manifest.json",
        ):
            with self.subTest(artifact_name=artifact_name):
                output = self._refresh_artifacts()
                artifact = output / artifact_name
                target = self.project / f"{artifact_name}.target.bin"
                target.write_bytes(artifact.read_bytes())
                artifact.unlink()
                with _file_link_or_reparse_marker(artifact, target):
                    if artifact_name in {"graph.json", "map-state.json", "manifest.json"}:
                        with self.assertRaises(WorkerError) as query_error:
                            _load_graph(self.project)
                        self.assertEqual(
                            query_error.exception.code, "GRAPHIFY_ARTIFACT_UNSAFE"
                        )

                    with patch(
                        "agent_workforce.graphify_worker.subprocess.run",
                        side_effect=AssertionError("extractor must not run"),
                    ):
                        with self.assertRaises(WorkerError) as refresh_error:
                            _build_code_map(
                                self.project,
                                {"scan_root": "."},
                                refresh=True,
                                runtime_python=Path(sys.executable),
                            )

                    self.assertEqual(
                        refresh_error.exception.code, "GRAPHIFY_ARTIFACT_UNSAFE"
                    )
                state = json.loads(
                    (output / "map-state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(state["state"], "STALE")

    def test_code_only_build_query_and_incremental_refresh(self):
        if self.runtime["state"] != "READY":
            self.skipTest("pinned Graphify runtime is not available on this test host")
        adapter = self.adapter()

        built = adapter.execute("build-code", {"scan_root": "."})

        self.assertTrue(built["ok"], built)
        self.assertEqual(built["code"], "GRAPHIFY_MAP_BUILT")
        graph_path = self.project / "graphify-out" / "graph.json"
        state_path = self.project / "graphify-out" / "map-state.json"
        report_path = self.project / "graphify-out" / "GRAPH_REPORT.md"
        self.assertTrue(graph_path.is_file())
        self.assertTrue(state_path.is_file())
        self.assertTrue(report_path.is_file())
        graph_text = graph_path.read_text(encoding="utf-8")
        self.assertNotIn("README.md", graph_text)
        self.assertNotIn("CUSTOMER-DOCUMENT", graph_text)
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "READY")
        manifest_path = self.project / "graphify-out" / "manifest.json"
        self.assertEqual(
            state["manifest_sha256"],
            hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        )
        self.assertEqual(state["scan_root"], ".")
        self.assertNotIn(str(self.project), json.dumps(state))
        first_hash = state["graph_sha256"]

        queried = adapter.execute("query", {"text": "greet"})
        explained = adapter.execute("explain", {"node": "greet"})

        self.assertTrue(queried["ok"], queried)
        self.assertTrue(explained["ok"], explained)
        self.assertGreaterEqual(len(queried["data"]["nodes"]), 1)

        source_path = self.project / "src" / "sample.py"
        original_stat = source_path.stat()
        source_path.write_text(
            source_path.read_text(encoding="utf-8")
            + "\ndef goodbye(name: str) -> str:\n    return name\n",
            encoding="utf-8",
        )
        os.utime(
            source_path,
            ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
        )
        stale_status = adapter.execute("status", {})
        stale_query = adapter.execute("query", {"text": "greet"})

        self.assertEqual(stale_status["data"]["state"], "STALE")
        self.assertFalse(stale_query["ok"])
        self.assertEqual(stale_query["error"]["code"], "GRAPHIFY_MAP_STALE")

        refreshed = adapter.execute("refresh-code", {"scan_root": "."})
        refreshed_state = json.loads(state_path.read_text(encoding="utf-8"))

        self.assertTrue(refreshed["ok"], refreshed)
        self.assertEqual(refreshed["code"], "GRAPHIFY_MAP_REFRESHED")
        self.assertNotEqual(refreshed_state["graph_sha256"], first_hash)
        self.assertEqual(refreshed_state["state"], "READY")
        refreshed_query = adapter.execute("query", {"text": "goodbye"})
        self.assertTrue(refreshed_query["ok"], refreshed_query)
        self.assertTrue(
            any(
                "goodbye" in str(node.get("label", node.get("id", ""))).casefold()
                for node in refreshed_query["data"]["nodes"]
            ),
            refreshed_query,
        )

    def test_non_default_scan_root_publishes_project_relative_paths(self):
        if self.runtime["state"] != "READY":
            self.skipTest("pinned Graphify runtime is not available on this test host")
        built = self.adapter().execute("build-code", {"scan_root": "src"})

        self.assertTrue(built["ok"], built)
        graph = json.loads(
            (self.project / "graphify-out" / "graph.json").read_text(encoding="utf-8")
        )
        manifest = json.loads(
            (self.project / "graphify-out" / "manifest.json").read_text(
                encoding="utf-8"
            )
        )
        sources = [
            item["source_file"]
            for item in [*graph["nodes"], *graph.get("links", graph.get("edges", []))]
        ]
        self.assertTrue(sources)
        self.assertTrue(all(path.startswith("src/") for path in sources))
        self.assertTrue(all(path.startswith("src/") for path in manifest))

    def test_wrong_map_contract_version_is_stale_for_status_and_query(self):
        if self.runtime["state"] != "READY":
            self.skipTest("pinned Graphify runtime is not available on this test host")
        adapter = self.adapter()
        built = adapter.execute("build-code", {"scan_root": "."})
        self.assertTrue(built["ok"], built)
        state_path = self.project / "graphify-out" / "map-state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["graphify_version"] = "0.0.1"
        state_path.write_text(json.dumps(state), encoding="utf-8")

        status = adapter.execute("status", {})
        query = adapter.execute("query", {"text": "greet"})

        self.assertEqual(status["data"]["state"], "STALE")
        self.assertFalse(query["ok"])
        self.assertEqual(query["error"]["code"], "GRAPHIFY_MAP_STALE")


class GraphifyAdapterCliTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name).resolve()
        self.script = Path(__file__).resolve().parents[1] / "scripts" / "graphify_adapter.py"

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_cli(self, *arguments: str):
        return subprocess.run(
            [sys.executable, str(self.script), *arguments],
            input="",
            capture_output=True,
            text=True,
            check=False,
        )

    def test_status_uses_the_standard_json_envelope(self):
        completed = self.run_cli(
            "--project-root", str(self.project), "status"
        )

        payload = json.loads(completed.stdout)
        self.assertEqual(completed.returncode, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["code"], "GRAPHIFY_STATUS")
        self.assertIn(payload["data"]["state"], {"NOT_READY", "UNAVAILABLE", "DISABLED"})

    def test_cli_has_no_sender_or_capability_spoofing_parameter(self):
        completed = self.run_cli(
            "--project-root",
            str(self.project),
            "status",
            "--session-capability",
            "must-not-echo",
        )

        payload = json.loads(completed.stdout)
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "GRAPHIFY_CLI_USAGE")
        self.assertNotIn("must-not-echo", completed.stdout + completed.stderr)


if __name__ == "__main__":
    unittest.main()
