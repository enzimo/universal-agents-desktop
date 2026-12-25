"""Failure containment tests for the real-image contract runner."""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import subprocess
import sys
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import runtime_contract as runtime


class RuntimeContractTests(unittest.TestCase):
    def setUp(self):
        self.contract = runtime.load_contract(ROOT / "runtime-lock.json")
        self.probe = runtime.ImageProbe(self.contract, "ghcr.io/example/image@sha256:" + "a" * 64)

    def test_missing_docker_is_a_failed_check(self):
        with patch.object(runtime.subprocess, "run", side_effect=FileNotFoundError("docker")):
            with self.assertRaisesRegex(runtime.ContractError, "Docker info could not finish"):
                self.probe.run()

    def test_docker_timeout_is_a_failed_check(self):
        with patch.object(runtime.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 60)):
            with self.assertRaisesRegex(runtime.ContractError, "could not finish"):
                self.probe.run()

    def test_wrong_architecture_never_pulls_or_runs_the_image(self):
        result = subprocess.CompletedProcess([], 0, json.dumps({"OSType": "linux", "Architecture": "aarch64"}), "")
        with patch.dict(os.environ, {"UA_COMPAT_PLATFORM": "linux/amd64"}):
            with patch.object(self.probe, "docker", return_value=result) as docker:
                with self.assertRaisesRegex(runtime.ContractError, "architecture does not match"):
                    self.probe.run()
        self.assertEqual(docker.call_count, 1)

    def test_failed_probe_cleans_up_every_owned_resource(self):
        self.probe.containers = ["owned-helper", "owned-runtime"]
        self.probe.volumes = ["owned-data", "owned-workspace", "owned-codex-source"]
        self.probe.network = "owned-network"
        with patch.object(self.probe, "docker", return_value=subprocess.CompletedProcess([], 0, "", "")) as docker:
            self.probe.cleanup()
        self.assertEqual([call.args for call in docker.call_args_list], [
            ("rm", "--force", "owned-runtime"), ("rm", "--force", "owned-helper"),
            ("volume", "rm", "owned-codex-source"),
            ("volume", "rm", "owned-workspace"), ("volume", "rm", "owned-data"),
            ("network", "rm", "owned-network")])

    def test_cleanup_failure_prevents_approval(self):
        self.probe.volumes = ["owned-data", "owned-workspace"]
        with patch.object(self.probe, "docker", return_value=subprocess.CompletedProcess([], 1, "", "in use")) as docker:
            with self.assertRaisesRegex(runtime.ContractError, "Test resource cleanup failed"):
                self.probe.cleanup()
        self.assertEqual(docker.call_count, 2)

    def test_ci_ownership_label_allows_interrupted_job_cleanup(self):
        with patch.dict(os.environ, {"UA_CI_ID": "example-job"}):
            self.assertIn("com.universalagents.ci.job=example-job", self.probe.labels())

    def endpoints(self, *, onboarding=False, broker_ready=True, broker_http=True):
        contract = self.contract

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json" if self.path == contract["health_path"] else "text/html")
                self.end_headers()
                if self.path == contract["health_path"]:
                    body = {"status": "ok"}
                    if onboarding:
                        body.update(service="onboard-web", instance_root=contract["data_mount"])
                    self.wfile.write(json.dumps(body).encode())
                else:
                    self.wfile.write(b"<html>Runtime</html>")

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        if broker_ready and broker_http:
            broker = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=broker.serve_forever, daemon=True).start()
            self.addCleanup(broker.server_close)
            self.addCleanup(broker.shutdown)
            broker_port = broker.server_port
        else:
            broker = socket.socket()
            broker.bind(("127.0.0.1", 0))
            if broker_ready:
                broker.listen()
            self.addCleanup(broker.close)
            broker_port = broker.getsockname()[1]
        ports = {f"{self.contract['container_ports'][role]}/tcp": [
            {"HostIp": "127.0.0.1", "HostPort": str(port)}]
            for role, port in (("web", server.server_port), ("broker", broker_port))}
        return subprocess.CompletedProcess([], 0, json.dumps({"State": {"Running": True}, "NetworkSettings": {"Ports": ports}}), "")

    def test_checks_browser_and_broker_from_the_host(self):
        with patch.object(self.probe, "docker", return_value=self.endpoints()):
            self.probe.health("test-runtime", "ready")

    def test_checks_onboarding_from_the_host(self):
        with patch.object(self.probe, "docker", return_value=self.endpoints(onboarding=True)):
            self.probe.health("test-runtime", "onboarding")

    def test_missing_broker_listener_prevents_approval(self):
        inspection = self.endpoints(broker_ready=False)
        running = subprocess.CompletedProcess([], 0, "true\n", "")
        with patch.object(self.probe, "docker", side_effect=[inspection, running]):
            with patch.object(runtime.time, "monotonic", side_effect=[0, 0, 181]):
                with patch.object(runtime.time, "sleep"):
                    with self.assertRaisesRegex(runtime.ContractError, "broker ports did not become ready"):
                        self.probe.health("test-runtime", "ready")

    def test_exited_container_fails_without_waiting_for_health_timeout(self):
        result = subprocess.CompletedProcess([], 0, '{"State":{"Running":false}}', "")
        with patch.object(self.probe, "docker", return_value=result):
            with self.assertRaisesRegex(runtime.ContractError, "Runtime exited before"):
                self.probe.health("test-runtime", "ready")

    def test_tcp_acceptance_without_a_broker_response_prevents_approval(self):
        inspection = self.endpoints(broker_http=False)
        running = subprocess.CompletedProcess([], 0, "true\n", "")
        with patch.object(self.probe, "docker", side_effect=[inspection, running]):
            with patch.object(runtime.time, "monotonic", side_effect=[0, 0, 181]):
                with patch.object(runtime.time, "sleep"):
                    with self.assertRaisesRegex(runtime.ContractError, "broker ports did not become ready"):
                        self.probe.health("test-runtime", "ready")


SYNTHETIC_LAYOUT = """\
from pathlib import Path

class InstanceLayout:
    def __init__(self, root: Path):
        self.instance_config_path = root / "instance_config.yaml"
        self.openai_codex_auth_path = root / "auth" / "openai_codex_auth.json"
        self.team_shared_dir = root / "workspaces" / "team" / "team-shared"

    @classmethod
    def at(cls, root):
        return cls(Path(root))

    def ensure_directories(self):
        self.team_shared_dir.mkdir(parents=True, exist_ok=True)
"""

SYNTHETIC_ONBOARDING = """\
import os
from pathlib import Path
from types import SimpleNamespace

class UnwiredPortError(RuntimeError):
    pass

class OnboardingTemplate:
    def __init__(self, team_id):
        self.team_id = team_id

def normalize_onboarding_answers(answers, template):
    return dict(answers)

def write_onboarded_instance(*, answers, template):
    if {require_wiring!r} and os.environ.get("_TEST_UA_CLI_PORTS_WIRED") != "1":
        raise UnwiredPortError("custom_agents.default_tools_catalog")
    config_path = Path(answers["instance_root"]) / "instance_config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("configured: true\\n", encoding="utf-8")
    return SimpleNamespace(config=SimpleNamespace(config_path=config_path))
"""


class ProbeScriptTests(unittest.TestCase):
    def make_env(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        pkg, run_dir, data = root / "pkgs", root / "run", root / "data"
        pkg.mkdir()
        run_dir.mkdir()
        lock = {
            "data_mount": str(data),
            "instance_config": str(data / "instance_config.yaml"),
            "codex_auth_store": str(data / "auth" / "openai_codex_auth.json"),
            "workspace_mount": str(data / "workspaces" / "team" / "team-shared"),
        }
        return pkg, run_dir, lock

    def write_module(self, pkg: Path, rel_path: str, source: str) -> None:
        path = pkg / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")

    def write_package(self, pkg: Path, package: str, submodules: dict[str, str], init: str = "") -> None:
        self.write_module(pkg, f"{package}/__init__.py", init)
        for name, source in submodules.items():
            self.write_module(pkg, f"{package}/{name}.py", source)

    def run_probe(self, probe: str, pkg: Path, run_dir: Path, lock: dict, *extra_args: str):
        env = os.environ.copy()
        env["PYTHONPATH"] = str(pkg)
        env["PYTHONNOUSERSITE"] = "1"
        env.pop("_TEST_UA_CLI_PORTS_WIRED", None)
        return subprocess.run(
            [sys.executable, "-S", "-c", probe, json.dumps(lock), *extra_args],
            cwd=run_dir, env=env, capture_output=True, text=True, timeout=30, check=False,
        )

    def assert_fails_with(self, result: subprocess.CompletedProcess, *fragments: str) -> None:
        self.assertNotEqual(result.returncode, 0, f"expected failure, got stdout={result.stdout!r}")
        for fragment in fragments:
            self.assertIn(fragment, result.stderr)

    def test_layout_probe_uses_ua_kernel_on_0_11(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {"instance_layout": SYNTHETIC_LAYOUT})
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assertEqual(result.returncode, 0, result.stderr)
        marker = Path(lock["workspace_mount"]) / runtime.MARKER
        self.assertEqual(marker.read_text(encoding="utf-8"), "workspace preserved\n")

    def test_layout_probe_prefers_ua_kernel_over_legacy_module(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {"instance_layout": SYNTHETIC_LAYOUT})
        self.write_package(pkg, "runtime_settings", {
            "instance_layout": "raise AssertionError('legacy fallback should not be imported')\n",
        })
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_layout_probe_falls_back_to_runtime_settings_when_ua_kernel_absent(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "runtime_settings", {"instance_layout": SYNTHETIC_LAYOUT})
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assertEqual(result.returncode, 0, result.stderr)
        marker = Path(lock["workspace_mount"]) / runtime.MARKER
        self.assertEqual(marker.read_text(encoding="utf-8"), "workspace preserved\n")

    def test_layout_probe_falls_back_when_ua_kernel_lacks_instance_layout(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {})
        self.write_package(pkg, "runtime_settings", {"instance_layout": SYNTHETIC_LAYOUT})
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_layout_probe_fails_loudly_on_broken_transitive_import_in_ua_kernel_layout(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {"instance_layout": "import missing_layout_dep\n"})
        self.write_package(pkg, "runtime_settings", {"instance_layout": SYNTHETIC_LAYOUT})
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assert_fails_with(result, "ModuleNotFoundError", "missing_layout_dep")

    def test_layout_probe_fails_loudly_on_broken_transitive_import_in_ua_kernel_init(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {}, init="import missing_kernel_dep\n")
        self.write_package(pkg, "runtime_settings", {"instance_layout": SYNTHETIC_LAYOUT})
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assert_fails_with(result, "ModuleNotFoundError", "missing_kernel_dep")

    def test_layout_probe_fails_loudly_when_ua_kernel_layout_lacks_symbol(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {"instance_layout": "# missing InstanceLayout\n"})
        self.write_package(pkg, "runtime_settings", {"instance_layout": SYNTHETIC_LAYOUT})
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assert_fails_with(result, "ImportError", "InstanceLayout")

    def test_layout_probe_fails_loudly_when_both_layout_modules_are_missing(self):
        pkg, run_dir, lock = self.make_env()
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assert_fails_with(result, "ModuleNotFoundError", "runtime_settings")

    def test_layout_probe_still_enforces_locked_paths(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "ua_kernel", {"instance_layout": SYNTHETIC_LAYOUT})
        lock["workspace_mount"] = str(Path(lock["data_mount"]) / "workspaces" / "wrong")
        result = self.run_probe(runtime.LAYOUT_PROBE, pkg, run_dir, lock, runtime.MARKER)
        self.assert_fails_with(result, "AssertionError", "Shared workspace path changed")

    def test_configure_probe_wires_cli_ports_on_0_11(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "runtime_wiring", {}, init=(
            "import os\ndef wire_cli_ports():\n    os.environ['_TEST_UA_CLI_PORTS_WIRED'] = '1'\n"
        ))
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=True),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(Path(lock["instance_config"]).is_file())

    def test_configure_probe_skips_wiring_when_runtime_wiring_absent(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=False),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(Path(lock["instance_config"]).is_file())

    def test_configure_probe_fails_loudly_on_broken_transitive_import_in_runtime_wiring(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "runtime_wiring", {}, init="import missing_wiring_dep\n")
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=False),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assert_fails_with(result, "ModuleNotFoundError", "missing_wiring_dep")

    def test_configure_probe_fails_loudly_when_wire_cli_ports_is_missing(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "runtime_wiring", {}, init="# missing wire_cli_ports\n")
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=False),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assert_fails_with(result, "ImportError", "wire_cli_ports")

    def test_configure_probe_fails_loudly_when_wire_cli_ports_raises(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "runtime_wiring", {}, init=(
            "def wire_cli_ports():\n    import missing_lazy_wiring_dep\n"
        ))
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=True),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assert_fails_with(result, "ModuleNotFoundError", "missing_lazy_wiring_dep")

    def test_configure_probe_fails_loudly_on_unwired_port_error(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "runtime_wiring", {}, init="def wire_cli_ports():\n    pass\n")
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=True),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assert_fails_with(result, "UnwiredPortError", "custom_agents.default_tools_catalog")

    def test_configure_probe_fails_loudly_on_unwired_port_when_runtime_wiring_absent(self):
        pkg, run_dir, lock = self.make_env()
        self.write_package(pkg, "assistant_gateway", {
            "onboarding_engine": SYNTHETIC_ONBOARDING.format(require_wiring=True),
        })
        result = self.run_probe(runtime.CONFIGURE_PROBE, pkg, run_dir, lock)
        self.assert_fails_with(result, "UnwiredPortError", "custom_agents.default_tools_catalog")


if __name__ == "__main__":
    unittest.main()
