"""Integration test: docker-compose.override.yml.example on top of a generated
docker-compose.yml, through the real `docker compose` CLI.

`make up` writes docker-compose.yml from config.yaml on every run, so users put
Tailscale, Cloudflare Tunnel, a loopback noVNC bind and log rotation settings in
docker-compose.override.yml, starting from the example. This proves the example,
with every block turned on, is a file compose accepts and that it does what the
docs say: the two sidecars are added, noVNC ends up bound to loopback only (the
`!override` tag replaces the generated port list instead of adding to it), and
the log rotator settings merge into the generated service.

Runs on the host (`make test-integration`) because it drives the real
`docker compose` CLI.
"""

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = REPO_ROOT / "scripts" / "config_helper.py"
TEMPLATE_PATH = REPO_ROOT / "docker-compose.yml.j2"
OVERRIDE_EXAMPLE = REPO_ROOT / "docker-compose.override.yml.example"
# The example's notes start with "##"; every YAML line is commented with "# ".
OVERRIDE_NOTE_PREFIX = "##"
OVERRIDE_COMMENT_PREFIX = "# "
LOOPBACK = "127.0.0.1"
NOVNC_PORT = "8006"
RETAIN_DAYS = "7"
# A generated log-rotator setting the example does not touch; it must survive the merge.
TERMINALS_DIR = "/terminals"
CONFIG = {
    "api_token": "test-token",
    "terminals": [{"broker": "acme", "account": "main", "port": 5001}],
    "ta": {"engine": "blood-wicks"},
}


def _require_compose():
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")


def _load_helper(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("config_helper_override_test", HELPER_PATH)
    helper = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(helper)
    # Never pick up a vms.yaml in the checkout; this test owns its topology.
    monkeypatch.setattr(helper, "VMS_PATH", str(tmp_path / "absent-vms.yaml"))
    return helper


def _uncomment_every_block(text):
    lines = []
    for line in text.splitlines():
        if line.startswith(OVERRIDE_NOTE_PREFIX):
            continue
        if line.startswith(OVERRIDE_COMMENT_PREFIX):
            line = line[len(OVERRIDE_COMMENT_PREFIX):]
        lines.append(line)
    return "\n".join(lines) + "\n"


def _compose_config(project_dir, *files):
    cmd = ["docker", "compose", "--project-directory", str(project_dir)]
    for path in files:
        cmd += ["-f", str(path)]
    cmd += ["config", "--format", "json"]
    env = {"PATH": os.environ["PATH"], "MT5_PROJECT_DIR": str(project_dir)}
    return subprocess.run(cmd, capture_output=True, text=True, env=env)


def test_the_uncommented_override_example_layers_onto_the_generated_file(tmp_path, monkeypatch):
    _require_compose()
    helper = _load_helper(monkeypatch, tmp_path)
    generated, _ = helper.generate_compose_text(TEMPLATE_PATH.read_text(encoding="utf-8"), CONFIG)
    base = tmp_path / "docker-compose.yml"
    base.write_text(generated, encoding="utf-8")
    override = tmp_path / "docker-compose.override.yml"
    override.write_text(
        _uncomment_every_block(OVERRIDE_EXAMPLE.read_text(encoding="utf-8")),
        encoding="utf-8",
    )

    result = _compose_config(tmp_path, base, override)

    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    assert "tailscale" in services
    assert "cloudflared" in services
    novnc = [port for port in services["mt5"]["ports"] if port["target"] == int(NOVNC_PORT)]
    assert [(port.get("host_ip"), port["published"]) for port in novnc] == [(LOOPBACK, NOVNC_PORT)]
    assert services["log-rotator"]["environment"]["RETAIN_DAYS"] == RETAIN_DAYS
    assert services["log-rotator"]["environment"]["TERMINALS_DIR"] == TERMINALS_DIR


def test_the_override_example_copied_as_is_is_accepted(tmp_path, monkeypatch):
    """`cp` without editing leaves every line commented; compose must still start."""
    _require_compose()
    helper = _load_helper(monkeypatch, tmp_path)
    generated, _ = helper.generate_compose_text(TEMPLATE_PATH.read_text(encoding="utf-8"), CONFIG)
    base = tmp_path / "docker-compose.yml"
    base.write_text(generated, encoding="utf-8")
    override = tmp_path / "docker-compose.override.yml"
    shutil.copy(OVERRIDE_EXAMPLE, override)

    result = _compose_config(tmp_path, base, override)

    assert result.returncode == 0, result.stderr
    assert "tailscale" not in json.loads(result.stdout)["services"]
