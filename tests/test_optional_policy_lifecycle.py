import json
import hashlib
import os
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

from launcher.optional_policy_lifecycle import (
    LEROBOT_VERSION,
    REVIEWED_LOCK_SHA256,
    LocalEnvironmentOperations,
    OptionalPolicyEnvironmentService,
    OptionalPolicyTarget,
    WslEnvironmentOperations,
    build_native_optional_health_command,
    build_native_optional_install_command,
    build_wsl_optional_health_command,
    build_wsl_optional_install_command,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


TARGET = OptionalPolicyTarget(
    family="smolvla", lerobot_extra="smolvla",
    health_modules=(
        "transformers", "num2words", "accelerate",
        "lerobot.policies.smolvla.modeling_smolvla",
    ),
)
PI_TARGET = OptionalPolicyTarget(
    family="pi", lerobot_extra="pi", health_modules=(
        "transformers", "scipy",
        "lerobot.policies.pi0.modeling_pi0",
        "lerobot.policies.pi05.modeling_pi05",
    ),
)


class ImmediateThread:
    def __init__(self, target, args=(), kwargs=None, **_kwargs):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


class DeferredThread(ImmediateThread):
    pending = []

    def start(self):
        self.pending.append((self._target, self._args, self._kwargs))


def service(root, *, runner, thread_factory=ImmediateThread, command_builder=None, targets=(TARGET,), source_root=None):
    operations = LocalEnvironmentOperations(
        root, source_root=source_root or Path(root).parent / "source"
    )
    command_builder = command_builder or (lambda _target, staging, _environment, **_k: ["fake", staging])
    return OptionalPolicyEnvironmentService(
        targets=targets, operations=operations,
        command_builder=command_builder,
        health_command_builder=lambda target, environment: build_native_optional_health_command(target, environment),
        runner=runner, thread_factory=thread_factory,
    ), operations


class OptionalPolicyLifecycleTests(unittest.TestCase):
    def test_reviewed_lock_contains_molmoact2_peft_dependency(self):
        lock_path = PROJECT_ROOT / "install" / "requirements-wsl-lock.txt"
        lock = lock_path.read_text(
            encoding="utf-8"
        )
        self.assertIn("peft==0.19.1\n", lock)
        canonical_lock = lock_path.read_bytes().replace(b"\r\n", b"\n")
        self.assertEqual(hashlib.sha256(canonical_lock).hexdigest(), REVIEWED_LOCK_SHA256)

    def test_lerobot_version_authorities_and_generated_profile_are_consistent(self):
        expected = "0.6.1"
        runtime_lock = (PROJECT_ROOT / "install" / "requirements-wsl-lock.txt").read_text(
            encoding="utf-8"
        )
        self.assertEqual(LEROBOT_VERSION, expected)
        self.assertIn(f"lerobot=={expected}\n", runtime_lock)

        pyproject = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["tool"]["poetry"]["group"]["dev"]["dependencies"]["lerobot"], expected)
        poetry_lock = tomllib.loads((PROJECT_ROOT / "poetry.lock").read_text(encoding="utf-8"))
        lerobot_record = next(item for item in poetry_lock["package"] if item["name"] == "lerobot")
        self.assertEqual(lerobot_record["version"], expected)
        self.assertEqual(lerobot_record["files"][0]["file"], f"lerobot-{expected}-py3-none-any.whl")

        health = build_native_optional_health_command(TARGET, "/env")[-1]
        self.assertIn(f"version('lerobot') == '{expected}'", health)

        windows_setup = (PROJECT_ROOT / "install" / "setup_windows.ps1").read_text(
            encoding="utf-8"
        )
        self.assertIn("grep -Fxq 'lerobot==0.6.1'", windows_setup)
        self.assertNotIn("requirements-wsl-latest-lock.txt", windows_setup)

    def test_command_builders_are_reviewed_and_shell_quoted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            native = build_native_optional_install_command(
                TARGET, project_root=root / "project dir", staging_path=root / "stage",
                environment_path=root / "env", python_executable=root / "python",
            )
            self.assertEqual(native[:2], ["bash", "-lc"])
            self.assertIn("requirements-wsl-lock.txt", native[2])
            self.assertIn(REVIEWED_LOCK_SHA256, native[2])
            self.assertIn("sed 's/\\r$//'", native[2])
            self.assertIn("sha256sum", native[2])
            self.assertIn("lerobot[smolvla]==0.6.1", native[2])
            self.assertIn("setuptools==80.10.2", native[2])
            self.assertIn("wheel==0.47.0", native[2])
            self.assertNotIn("--upgrade pip", native[2])
            self.assertNotIn(">=", native[2])
            self.assertNotIn("<81", native[2])
            self.assertIn("importlib.import_module", native[2])
            self.assertNotIn("cmd.exe", native[2])
            wsl = build_wsl_optional_install_command(
                TARGET, distro="Ubuntu-24.04", project_root_wsl="/mnt/c/TeLe Robot",
                staging_path="/home/user/.local/share/telerobot/optional-policies/staging/smolvla-a",
                environment_path="/home/user/.local/share/telerobot/optional-policies/environments/smolvla",
                python_executable="python3",
            )
            self.assertEqual(wsl[:4], ["wsl.exe", "-d", "Ubuntu-24.04", "--"])
            self.assertIn("/mnt/c/TeLe Robot", wsl[-1])
            self.assertEqual(
                build_wsl_optional_health_command(TARGET, distro="Ubuntu-24.04", environment_path="/env" )[0:4],
                ["wsl.exe", "-d", "Ubuntu-24.04", "--"],
            )

    def test_weights_step_is_included_iff_requested(self):
        native = build_native_optional_install_command(
            TARGET, project_root=Path("/project"), staging_path=Path("/stage"),
            environment_path=Path("/env"), python_executable=Path("/python"),
            download_weights=True, pretrained_id="lerobot/smolvla_base",
        )
        self.assertIn("snapshot_download", native[2])
        self.assertIn("telerobot-weights: complete", native[2])
        # The weights id is passed via an environment variable, not interpolated.
        self.assertIn("WEIGHTS_ID=lerobot/smolvla_base", native[2])
        # No weights step when download is disabled or id is missing.
        off = build_native_optional_install_command(
            TARGET, project_root=Path("/project"), staging_path=Path("/stage"),
            environment_path=Path("/env"), python_executable=Path("/python"),
        )
        self.assertNotIn("snapshot_download", off[2])
        no_id = build_native_optional_install_command(
            TARGET, project_root=Path("/project"), staging_path=Path("/stage"),
            environment_path=Path("/env"), python_executable=Path("/python"),
            download_weights=True, pretrained_id=None,
        )
        self.assertNotIn("snapshot_download", no_id[2])

    def test_install_records_weights_status_and_isolates_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            def runner(command, _timeout, *, stdout=""):
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0, stdout=stdout)

            # Skipped when not requested.
            lifecycle, operations = service(
                directory, runner=lambda command, _timeout: runner(command, _timeout, stdout=""),
            )
            lifecycle.install("smolvla")
            self.assertEqual(operations.read_state("smolvla")["weights_status"], "skipped")

            # Complete when the marker is present.
            lifecycle, operations = service(
                directory,
                runner=lambda command, _timeout: runner(command, _timeout, stdout="...telerobot-weights: complete\n"),
            )
            lifecycle.install(
                "smolvla", download_weights=True, pretrained_id="lerobot/smolvla_base"
            )
            state = operations.read_state("smolvla")
            self.assertEqual(state["weights_status"], "complete")
            self.assertIsNone(state["weights_error"])
            # The stored weights outcome is projected through status_for too.
            self.assertEqual(lifecycle.status_for("smolvla").weights_status, "complete")

            # Failed-but-isolated: install still succeeds, weights_status=failed
            # and a best-effort error tail is recorded.
            lifecycle, operations = service(
                directory,
                runner=lambda command, _timeout: runner(
                    command, _timeout,
                    stdout="...telerobot-weights: failed\ntelerobot-weights-error: ValueError: 401\n",
                ),
            )
            result = lifecycle.install(
                "smolvla", download_weights=True, pretrained_id="lerobot/smolvla_base"
            )
            self.assertTrue(result.accepted)
            self.assertEqual(lifecycle.status_for("smolvla").status, "installed")
            state = operations.read_state("smolvla")
            self.assertEqual(state["weights_status"], "failed")
            self.assertIn("401", state["weights_error"])
            self.assertEqual(lifecycle.status_for("smolvla").weights_status, "failed")
            public = lifecycle.status_for("smolvla").as_dict()
            self.assertNotIn("environment_path", public)
            self.assertNotIn("weights_error", public)
            self.assertIn("will be fetched when training starts", public["message"])
            # The dependency install status must remain installed for the dashboard
            # "(Not installed)" suffix logic to work.
            self.assertEqual(lifecycle.resolve("smolvla")["available"], True)

    def test_install_is_transactional_and_status_uses_health(self):
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            def runner(command, _timeout):
                calls.append(command)
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)

            lifecycle, operations = service(directory, runner=runner)
            self.assertEqual(lifecycle.install("smolvla").accepted, True)
            self.assertEqual(lifecycle.status_for("smolvla").status, "installed")
            state = operations.read_state("smolvla")
            self.assertEqual(state["lerobot_version"], "0.6.1")
            self.assertEqual(state["target_lock_sha256"], REVIEWED_LOCK_SHA256)
            self.assertEqual(state["target_fingerprint"], TARGET.target_fingerprint)
            self.assertTrue(any(command[0] == "fake" for command in calls))

            broken, _ = service(directory, runner=lambda command, _timeout: subprocess.CompletedProcess(command, 1))
            self.assertEqual(broken.status_for("smolvla").status, "broken")

    def test_failed_install_preserves_previous_environment_and_cleans_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            def success(command, _timeout):
                if command[0] == "fake": Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=success)
            lifecycle.install("smolvla")
            old_state = dict(operations.read_state("smolvla"))
            old_environment = Path(operations.environment_path("smolvla"))
            stale = Path(directory) / "staging" / "smolvla-stale"
            stale.mkdir(parents=True)
            lifecycle._runner = lambda command, _timeout: subprocess.CompletedProcess(command, 1)
            result = lifecycle.install("smolvla")
            self.assertTrue(result.accepted)
            status = lifecycle.status_for("smolvla", refresh=False)
            self.assertEqual(status.status, "installed")
            self.assertIn("previous operation failed", status.message)
            self.assertTrue(old_environment.is_dir())
            self.assertEqual(dict(operations.read_state("smolvla")), old_state)
            self.assertFalse(stale.exists())
            self.assertEqual(list((Path(directory) / "staging").iterdir()), [])

    def test_failed_install_then_clean_success_clears_previous_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            should_fail = [False]
            def runner(command, _timeout):
                if should_fail[0]:
                    return subprocess.CompletedProcess(command, 1)
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=runner)
            lifecycle.install("smolvla")
            should_fail[0] = True
            lifecycle.install("smolvla")
            self.assertIn("previous operation failed", lifecycle.status_for("smolvla").message)
            should_fail[0] = False
            lifecycle.install("smolvla")
            status = lifecycle.status_for("smolvla")
            self.assertEqual(status.message, "Installed")
            resolved = lifecycle.resolve("smolvla")
            self.assertTrue(resolved["available"])
            self.assertEqual(resolved["message"], "Installed")
            self.assertTrue(Path(operations.environment_path("smolvla")).is_dir())

    def test_state_publish_failure_rolls_back_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            def success(command, _timeout):
                if command[0] == "fake": Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=success)
            lifecycle.install("smolvla")
            old_state = dict(operations.read_state("smolvla"))
            old_environment = Path(operations.environment_path("smolvla"))
            original_write = operations.write_state
            operations.write_state = lambda *_args: (_ for _ in ()).throw(RuntimeError("state write failed"))
            lifecycle._runner = success
            lifecycle.install("smolvla")
            self.assertEqual(lifecycle.status_for("smolvla", refresh=False).status, "installed")
            self.assertTrue(old_environment.is_dir())
            self.assertEqual(dict(operations.read_state("smolvla")), old_state)
            operations.write_state = original_write

    def test_first_install_state_failure_removes_published_orphan(self):
        with tempfile.TemporaryDirectory() as directory:
            def success(command, _timeout):
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=success)
            operations.write_state = lambda *_args: (_ for _ in ()).throw(RuntimeError("state write failed"))
            lifecycle.install("smolvla")
            self.assertFalse(Path(operations.environment_path("smolvla")).exists())
            self.assertIsNone(operations.read_state("smolvla"))

    def test_commit_cleanup_failure_keeps_environment_and_state_matched(self):
        with tempfile.TemporaryDirectory() as directory:
            def success(command, _timeout):
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=success)
            operations.commit_publish = lambda _token: (_ for _ in ()).throw(RuntimeError("backup cleanup failed"))
            lifecycle.install("smolvla")
            state = operations.read_state("smolvla")
            self.assertEqual(lifecycle.status_for("smolvla").status, "installed")
            self.assertTrue(Path(operations.environment_path("smolvla")).is_dir())
            self.assertEqual(state["target_fingerprint"], TARGET.target_fingerprint)

    def test_concurrent_operation_is_rejected_and_uninstall_is_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            DeferredThread.pending = []
            lifecycle, operations = service(
                directory,
                runner=lambda command, _timeout: subprocess.CompletedProcess(command, 0),
                thread_factory=DeferredThread,
            )
            self.assertTrue(lifecycle.install("smolvla").accepted)
            self.assertEqual(lifecycle.install("smolvla").reason_code, "optional_environment_operation_active")
            # Complete the deferred worker with a staging directory so the install can publish.
            target, args, kwargs = DeferredThread.pending.pop(0)
            lifecycle._runner = lambda command, timeout: (Path(command[1]).mkdir(parents=True), subprocess.CompletedProcess(command, 0))[1]
            target(*args, **kwargs)
            self.assertEqual(lifecycle.uninstall("smolvla").accepted, True)
            self.assertFalse(Path(operations.environment_path("smolvla")).exists())
            self.assertIsNone(operations.read_state("smolvla"))

    def test_path_escape_and_symlink_removal_are_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            operations = LocalEnvironmentOperations(Path(directory) / "optional", source_root=Path(directory) / "source")
            operations.ensure_layout()
            with self.assertRaises(ValueError):
                operations.validate_environment_path(operations.root)
            with self.assertRaises(ValueError):
                operations.validate_environment_path(str(Path(operations.root) / "environments" / ".." / ".." / "home"))
            outside = Path(directory) / "outside"
            outside.mkdir()
            link = Path(operations.root) / "environments" / "smolvla"
            try:
                os.symlink(outside, link, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlink creation is unavailable")
            with self.assertRaises(ValueError):
                operations.remove_environment(str(link))

    def test_state_only_false_positive_and_other_family_preservation(self):
        with tempfile.TemporaryDirectory() as directory:
            lifecycle, operations = service(
                directory,
                runner=lambda command, _timeout: subprocess.CompletedProcess(command, 0),
            )
            operations.ensure_layout()
            operations.write_state("smolvla", {
                "schema_version": 1, "family": "smolvla",
                "environment_path": operations.environment_path("smolvla"),
                # A pre-migration state must not be treated as the current environment.
                "environment_identity": "smolvla:old", "lerobot_version": "0.6.0",
                "status": "complete",
            })
            self.assertEqual(lifecycle.status_for("smolvla").status, "broken")

    def test_changed_reviewed_install_contract_marks_old_state_broken(self):
        with tempfile.TemporaryDirectory() as directory:
            def success(command, _timeout):
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=success)
            lifecycle.install("smolvla")
            changed = OptionalPolicyTarget(
                family="smolvla", lerobot_extra="smolvla",
                health_modules=("transformers", "num2words", "accelerate", "different.contract"),
            )
            changed_lifecycle, _ = service(
                directory, runner=success, targets=(changed,),
            )
            self.assertEqual(changed_lifecycle.status_for("smolvla").status, "broken")

    def test_uninstall_preserves_another_dependency_family(self):
        with tempfile.TemporaryDirectory() as directory:
            def runner(command, _timeout):
                if command[0] == "fake": Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)
            lifecycle, operations = service(directory, runner=runner, targets=(TARGET, PI_TARGET))
            lifecycle.install("smolvla")
            lifecycle.install("pi")
            other = Path(operations.environment_path("pi"))
            self.assertTrue(lifecycle.uninstall("smolvla").accepted)
            self.assertTrue(other.is_dir())
            self.assertIsNotNone(operations.read_state("pi"))

    def test_successful_uninstall_clears_previous_failure_status(self):
        with tempfile.TemporaryDirectory() as directory:
            should_fail = [False]

            def runner(command, _timeout):
                if should_fail[0]:
                    return subprocess.CompletedProcess(command, 1)
                if command[0] == "fake":
                    Path(command[1]).mkdir(parents=True)
                return subprocess.CompletedProcess(command, 0)

            lifecycle, _operations = service(directory, runner=runner)
            lifecycle.install("smolvla")
            should_fail[0] = True
            lifecycle.install("smolvla")
            self.assertIn("previous operation failed", lifecycle.status_for("smolvla").message)
            self.assertTrue(lifecycle.uninstall("smolvla").accepted)
            self.assertEqual(lifecycle.status_for("smolvla", refresh=False).status, "available")

    def test_native_runtime_layout_allows_owned_descendant_and_scopes_uninstall(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            runtime = source / ".runtime" / "linux"
            optional_root = runtime / "optional-policies"
            source.mkdir(parents=True)
            (source / "source-sentinel.txt").write_text("keep", encoding="utf-8")
            (runtime / "training-output").mkdir(parents=True)
            (runtime / "training-output" / "checkpoint.bin").write_text("keep", encoding="utf-8")
            lifecycle, operations = service(optional_root, source_root=source, runner=lambda command, _timeout: (
                Path(command[1]).mkdir(parents=True), subprocess.CompletedProcess(command, 0)
            )[1] if command[0] == "fake" else subprocess.CompletedProcess(command, 0))
            lifecycle.install("smolvla")
            operations.ensure_layout()
            sibling = Path(operations.root) / "environments" / "pi"
            sibling.mkdir(parents=True)
            (sibling / "marker").write_text("keep", encoding="utf-8")
            self.assertTrue(lifecycle.uninstall("smolvla").accepted)
            self.assertTrue((source / "source-sentinel.txt").exists())
            self.assertTrue((runtime / "training-output" / "checkpoint.bin").exists())
            self.assertTrue(sibling.is_dir())

    def test_wsl_layout_checks_all_owned_directories_before_state_operations(self):
        calls = []
        def runner(command, _timeout):
            calls.append(command)
            if command[-3:] == ["cat", "--", "/home/user/.local/share/telerobot/optional-policies/state/smolvla.json"]:
                return subprocess.CompletedProcess(command, 0, stdout="{}")
            return subprocess.CompletedProcess(command, 0)
        operations = WslEnvironmentOperations(
            "/home/user/.local/share/telerobot/optional-policies", "Ubuntu-24.04", runner,
        )
        operations.ensure_layout()
        operations.read_state("smolvla")
        operations.delete_state("smolvla")
        scripts = [call[-1] for call in calls if call[-3:-1] == ["bash", "-lc"]]
        self.assertTrue(scripts)
        for name in ("optional-policies", "environments", "state", "staging"):
            self.assertIn("test ! -L", scripts[0] if name == "optional-policies" else "\n".join(scripts))
        self.assertIn("realpath -m", "\n".join(scripts))

    def test_wsl_linked_layout_refuses_state_read_and_delete(self):
        def refusing_runner(command, _timeout):
            if command[-1].find("test ! -L") >= 0:
                return subprocess.CompletedProcess(command, 1)
            return subprocess.CompletedProcess(command, 0)
        operations = WslEnvironmentOperations(
            "/home/user/.local/share/telerobot/optional-policies", "Ubuntu-24.04", refusing_runner,
        )
        self.assertIsNone(operations.read_state("smolvla"))
        with self.assertRaises(RuntimeError):
            operations.delete_state("smolvla")

    def test_nonrefresh_snapshot_does_not_probe_slow_wsl_runner(self):
        calls = []

        def unavailable_runner(command, timeout):
            calls.append((command, timeout))
            raise subprocess.TimeoutExpired(command, timeout)

        operations = WslEnvironmentOperations(
            "/home/user/.local/share/telerobot/optional-policies",
            "Ubuntu-24.04",
            unavailable_runner,
        )
        lifecycle = OptionalPolicyEnvironmentService(
            targets=(TARGET,),
            operations=operations,
            command_builder=lambda *_args, **_kwargs: [],
            health_command_builder=lambda *_args: [],
            runner=unavailable_runner,
        )

        self.assertEqual(lifecycle.snapshot_cached(), {})
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
