"""Exercise the desktop's reviewed contract against an immutable UA image.

Only synthetic credentials and disposable Docker volumes are used. One-shot
helpers are offline; the running service uses a temporary Docker bridge and
host loopback publications, just as desktop does. No host credentials, Docker
socket, or user data enter the image.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import time
import uuid
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler

SUPPORTED_CONTRACT = 3
MARKER = "desktop-contract-workspace-marker"
BROKER_HEALTH_PATH = "/health"


class ContractError(Exception):
    """The published image could not satisfy the reviewed desktop contract."""


def load_contract(path: Path) -> dict:
    contract = json.loads(path.read_text(encoding="utf-8"))
    if type(contract.get("host_contract_version")) is not int:
        raise ValueError("runtime-lock.json needs a whole-number host_contract_version")
    return contract


LAYOUT_PROBE = r'''
import importlib.util, json, sys
from pathlib import Path
if (
    importlib.util.find_spec('ua_kernel') is not None
    and importlib.util.find_spec('ua_kernel.instance_layout') is not None
):
    from ua_kernel.instance_layout import InstanceLayout
else:
    from runtime_settings.instance_layout import InstanceLayout
lock = json.loads(sys.argv[1])
layout = InstanceLayout.at(lock['data_mount'])
assert str(layout.instance_config_path) == lock['instance_config'], 'Instance config path changed'
assert str(layout.openai_codex_auth_path) == lock['codex_auth_store'], 'Sign-in store path changed'
assert str(layout.team_shared_dir) == lock['workspace_mount'], 'Shared workspace path changed'
layout.ensure_directories()
marker = layout.team_shared_dir / sys.argv[2]
marker.write_text('workspace preserved\n')
assert not layout.instance_config_path.exists(), 'Fresh data already configured'
'''

STORE_PROBE = r'''
import hashlib, json, stat, sys
from pathlib import Path
lock = json.loads(sys.argv[1])
path = Path(lock['codex_auth_store'])
assert stat.S_IMODE(path.stat().st_mode) == 0o600, 'Sign-in store is not private'
assert not Path(lock['instance_config']).exists(), 'Import requires onboarding'
print(hashlib.sha256(path.read_bytes()).hexdigest())
'''

PROVIDER_PROBE = r'''
import json, os, sys
from unittest.mock import patch
from assistant_gateway.onboarding_web import provider_test
lock = json.loads(sys.argv[1])
os.environ['OPENAI_CODEX_AUTH_STORE_PATH'] = lock['codex_auth_store']
calls = []
def transport(url, headers, payload, *, provider_label):
    assert headers['Authorization'].startswith('Bearer synthetic.')
    assert provider_label == 'Codex'
    calls.append(url)
    return {'output': []}
with patch.object(provider_test, 'post_responses_stream', transport):
    result = provider_test.test_provider_connection(
        provider='openai-codex', endpoint='https://chatgpt.com/backend-api/codex',
        token='', model='test-model', instance_root=lock['data_mount'])
assert result.ok, result.message
assert len(calls) == 1, 'Provider did not resolve the imported sign-in'
'''

CONFIGURE_PROBE = r'''
import importlib.util, json, sys
from pathlib import Path
if importlib.util.find_spec('runtime_wiring') is not None:
    from runtime_wiring import wire_cli_ports
    wire_cli_ports()
from assistant_gateway.onboarding_engine import (
    OnboardingTemplate, normalize_onboarding_answers, write_onboarded_instance)
lock = json.loads(sys.argv[1])
template = OnboardingTemplate(team_id='desktop-smoke')
answers = normalize_onboarding_answers({
    'instance_root': lock['data_mount'], 'assistant_name': 'Nova',
    'model_provider': 'openai-codex', 'model_id': 'gpt-5.1-codex',
    'storage_backend': 'sqlite', 'refresh_external_skills_on_start': False,
    'skills_repositories': [],
}, template)
result = write_onboarded_instance(answers=answers, template=template)
assert str(result.config.config_path) == lock['instance_config']
assert Path(lock['instance_config']).is_file()
'''

PRESERVATION_PROBE = r'''
import hashlib, json, sys
from pathlib import Path
lock = json.loads(sys.argv[1])
assert (Path(lock['workspace_mount']) / sys.argv[2]).read_text() == 'workspace preserved\n'
assert Path(lock['instance_config']).is_file(), 'Restart lost the instance config'
assert hashlib.sha256(Path(lock['codex_auth_store']).read_bytes()).hexdigest() == sys.argv[3], 'Restart changed imported credentials'
assert not Path(lock['codex_auth_mount']).exists(), 'Runtime can read the source credential file'
'''


class ImageProbe:
    def __init__(self, contract: dict, image: str):
        self.contract = contract
        self.image = image
        self.identity = "ua-contract-" + uuid.uuid4().hex
        self.volumes: list[str] = []
        self.containers: list[str] = []
        self.network: str | None = None

    def docker(self, *args: str, timeout: int = 60, checked: bool = True,
               input: str | None = None):
        try:
            result = subprocess.run(["rtk", "proxy", "docker", *args],
                                    capture_output=True, text=True, timeout=timeout, check=False,
                                    input=input)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise ContractError(f"Docker {args[0]} could not finish: {error}") from error
        if checked and result.returncode:
            raise ContractError(f"Docker {args[0]} failed: {result.stderr[-2000:]}")
        return result

    def volume(self, suffix: str) -> str:
        name = f"{self.identity}-{suffix}"
        self.docker("volume", "create", *self.labels(), name)
        self.volumes.append(name)
        return name

    def labels(self) -> list[str]:
        labels = ["--label", f"ua.contract-check={self.identity}"]
        if os.environ.get("UA_CI_ID"):
            labels += ["--label", f"com.universalagents.ci.job={os.environ['UA_CI_ID']}"]
        return labels

    def mounts(self) -> list[str]:
        return ["--volume", f"{self.volumes[0]}:{self.contract['data_mount']}",
                "--volume", f"{self.volumes[1]}:{self.contract['workspace_mount']}"]

    def helper(self, command: list[str], *, extra: list[str] | None = None,
               checked: bool = True, input: str | None = None):
        name = f"{self.identity}-{uuid.uuid4().hex[:8]}"
        self.containers.append(name)
        result = self.docker(
            "run", "--rm", "--pull", "never", "--network", "none", "--name", name,
            *(["--interactive"] if input is not None else []),
            *self.labels(), *self.mounts(), "--env", "HOME=/tmp/ua-contract-home",
            "--env", f"CODEX_HOME={self.contract['codex_home']}", *(extra or []),
            "--entrypoint", command[0], self.image, *command[1:], checked=checked, timeout=120,
            input=input)
        return result

    def python(self, program: str, *args: str) -> str:
        return self.helper(["python", "-c", program, json.dumps(self.contract), *args]).stdout.strip()

    def start(self) -> str:
        name = f"{self.identity}-runtime"
        self.containers.append(name)
        environment = {
            "NETWORK_PUBLIC_ORIGIN": "http://127.0.0.1",
            "OPENAI_CODEX_AUTH_STORE_PATH": self.contract["codex_auth_store"],
            "TEAM_REFRESH_EXTERNAL_SKILLS": "false",
            "INTERNAL_WEBSITE_PUBLIC_PORT": str(self.contract["container_ports"]["web"]),
            "SECURE_TOOL_BROKER_PUBLIC_PORT": str(self.contract["container_ports"]["broker"]),
        }
        env_args = [arg for key, value in environment.items() for arg in ("--env", f"{key}={value}")]
        self.network = f"{self.identity}-network"
        # Internal networks disable published ports. Use an ordinary, owned
        # bridge to exercise desktop's real host-to-container connection.
        self.docker("network", "create", *self.labels(), self.network)
        ports = [arg for port in self.contract["container_ports"].values()
                 for arg in ("--publish", f"127.0.0.1::{port}")]
        self.docker("run", "--detach", "--pull", "never", "--network", self.network,
                    "--name", name, *self.labels(), *self.mounts(), *ports, *env_args,
                    self.image, *self.contract["command"])
        return name

    def health(self, name: str, expected: str) -> None:
        # Test exactly the direction desktop uses: host loopback through Docker's
        # published ports. Container-local probes miss loopback-only binds.
        inspection = json.loads(self.docker("inspect", "--format", "{{json .}}", name).stdout)
        if not inspection["State"]["Running"]:
            raise ContractError("Runtime exited before startup completed")
        ports = inspection["NetworkSettings"]["Ports"]
        published = {}
        for role, port in self.contract["container_ports"].items():
            bindings = ports.get(f"{port}/tcp") or []
            if len(bindings) != 1 or bindings[0]["HostIp"] != "127.0.0.1":
                raise ContractError(f"The {role} port is not published only on host loopback")
            published[role] = int(bindings[0]["HostPort"])
        base = f"http://127.0.0.1:{published['web']}"

        class NoRedirect(HTTPRedirectHandler):
            def redirect_request(self, request, fp, code, message, headers, new_url):
                return None

        opener = build_opener(ProxyHandler({}), NoRedirect())
        deadline = time.monotonic() + 180
        last = "no response"
        while time.monotonic() < deadline:
            try:
                with opener.open(base + self.contract["health_path"], timeout=3) as response:
                    health = json.load(response)
                if health.get("status") != "ok":
                    raise ValueError("Health status is not ok")
                if expected == "onboarding":
                    if health.get("service") != "onboard-web" or health.get("instance_root") != self.contract["data_mount"]:
                        raise ValueError("Fresh startup did not open onboarding at the locked data root")
                    paths = [self.contract["onboarding_ui_path"]]
                else:
                    if health.get("service") == "onboard-web":
                        raise ValueError("Configured startup still opens onboarding")
                    paths = [self.contract["web_ui_path"], self.contract["docs_path"]]
                    broker_url = f"http://127.0.0.1:{published['broker']}{BROKER_HEALTH_PATH}"
                    # A Docker proxy can accept TCP before it connects to the
                    # backend. Require a real broker response as well.
                    with opener.open(broker_url, timeout=3) as response:
                        if json.load(response).get("status") != "ok":
                            raise ValueError("Broker health status is not ok")
                for path in paths:
                    with opener.open(base + path, timeout=3) as response:
                        if response.status != 200 or "text/html" not in response.headers.get("Content-Type", ""):
                            raise ValueError(f"Locked browser route did not serve HTML: {path}")
                return
            except (OSError, ValueError) as error:
                last = str(error)
                if self.docker("inspect", "--format", "{{.State.Running}}", name).stdout.strip() != "true":
                    raise ContractError(f"Runtime exited before {expected} startup completed") from error
                time.sleep(1)
        raise ContractError(f"Locked web or broker ports did not become {expected}: {last}")

    def cleanup(self) -> None:
        errors = []
        for name in reversed(self.containers):
            result = self.docker("rm", "--force", name, checked=False)
            if result.returncode and "No such container" not in result.stderr:
                errors.append(f"container {name}: {result.stderr[-300:]}")
        for name in reversed(self.volumes):
            result = self.docker("volume", "rm", name, checked=False)
            if result.returncode:
                errors.append(f"volume {name}: {result.stderr[-300:]}")
        if self.network:
            result = self.docker("network", "rm", self.network, checked=False)
            if result.returncode and "not found" not in result.stderr:
                errors.append(f"network {self.network}: {result.stderr[-300:]}")
        if errors:
            raise ContractError("Test resource cleanup failed: " + "; ".join(errors))

    def run(self) -> None:
        if self.contract["host_contract_version"] != SUPPORTED_CONTRACT:
            raise ContractError(f"No runtime probe implements host contract {self.contract['host_contract_version']}")
        try:
            info = json.loads(self.docker("info", "--format", "{{json .}}").stdout)
            aliases = {"amd64": "amd64", "x86_64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
            platform = "linux/" + aliases.get(info.get("Architecture"), "unsupported")
            if info.get("OSType") != "linux" or platform.endswith("unsupported"):
                raise ContractError("A native Linux AMD64 or ARM64 Docker daemon is required")
            if os.environ.get("UA_COMPAT_PLATFORM", platform) != platform:
                raise ContractError("Docker daemon architecture does not match this check's platform")
            self.docker("pull", self.image, timeout=600)
            self.volume("data")
            self.volume("workspace")
            self.python(LAYOUT_PROBE, MARKER)
            self.check_import()
            runtime = self.start()
            self.health(runtime, "onboarding")
            self.docker("stop", "--time", "10", runtime)
            self.python(CONFIGURE_PROBE)
            self.docker("start", runtime)
            self.health(runtime, "ready")
            self.docker("restart", "--time", "10", runtime)
            self.health(runtime, "ready")
            self.python(PRESERVATION_PROBE, MARKER, self.store_digest)
        finally:
            self.cleanup()

    def check_import(self) -> None:
        # A remote or Colima daemon need not share the runner's home directory.
        # Seed synthetic bytes through stdin into an owned volume instead of a
        # host bind, then give only the importer a read-only view of that volume.
        source_volume = self.volume("codex-source")
        source_mount = f"{source_volume}:{self.contract['codex_home']}"
        writer = ["python", "-c",
                  "import sys; from pathlib import Path; p=Path(sys.argv[1]); "
                  "p.parent.mkdir(parents=True, exist_ok=True); "
                  "p.write_text(sys.stdin.read()); p.chmod(0o600)",
                  self.contract["codex_auth_mount"]]
        reader = ["python", "-c",
                  "import hashlib,sys; from pathlib import Path; "
                  "print(hashlib.sha256(Path(sys.argv[1]).read_bytes()).hexdigest())",
                  self.contract["codex_auth_mount"]]

        def write_source(contents: str) -> None:
            self.helper(writer, extra=["--volume", source_mount], input=contents)

        def source_digest() -> str:
            return self.helper(reader, extra=["--volume", source_mount + ":ro"]).stdout.strip()

        payload = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode()).decode().rstrip("=")
        token = f"synthetic.{payload}.signature"
        original = json.dumps({"tokens": {"access_token": token, "refresh_token": "synthetic-refresh"}})
        write_source(original)
        expected_digest = hashlib.sha256(original.encode()).hexdigest()
        if source_digest() != expected_digest:
            raise ContractError("Synthetic source credential file was not created correctly")
        command = [*self.contract["codex_import_command"],
                   self.contract["codex_home"], self.contract["codex_auth_store"]]
        mounts = ["--volume", source_mount + ":ro"]
        self.helper(command, extra=mounts)
        if source_digest() != expected_digest:
            raise ContractError("Import changed the read-only source credential file")
        self.store_digest = self.python(STORE_PROBE)
        self.python(PROVIDER_PROBE)
        for invalid in ("invalid-synthetic-auth", json.dumps({"tokens": {"access_token": token}})):
            write_source(invalid)
            result = self.helper(command, extra=mounts, checked=False)
            if result.returncode == 0:
                raise ContractError("Import accepted an invalid credential file")
            if token in result.stdout + result.stderr or invalid in result.stdout + result.stderr:
                raise ContractError("Import printed synthetic credential contents")
            if self.python(STORE_PROBE) != self.store_digest:
                raise ContractError("Failed import changed the existing sign-in store")


def verify_image(contract: dict, image: str) -> None:
    # A cancelled CI run must clean up before the job's registry login is removed.
    def interrupted(_signum, _frame):
        raise ContractError("Runtime check was interrupted")

    previous = signal.signal(signal.SIGTERM, interrupted)
    try:
        ImageProbe(contract, image).run()
    finally:
        signal.signal(signal.SIGTERM, previous)
