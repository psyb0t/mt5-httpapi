"""Integration test: the blood-wicks sidecar's orphan detection under the real
Compose lifecycle.

blood-wicks is the TA sidecar engine that replaces the deprecated wickworks
(`ta.engine: blood-wicks` in config.yaml). Its image holds only the `wicks`
binary, so it cannot run scripts/wickworks-healthcheck.py. It detects the
orphaned network namespace itself: with HEALTHCHECK_REQUIRE_TCP set,
`wicks healthcheck` fails unless one of the listed addresses accepts a TCP
connection. The vm-watchdog depends on that: it recreates a VM together with
its sidecars only when the sidecar reports unhealthy.

This suite runs the pinned blood-wicks image as a `network_mode:
service:owner` sidecar on a disposable compose project, with the owner holding
the "gateway" ports the way the mt5 container holds the dockurr gateway
services, and proves:

1. baseline `up -d`          -> healthcheck exits 0
2. recreate owner ALONE      -> healthcheck exits 1 (stranded in the old netns)
3. recreate owner + sidecar  -> healthcheck exits 0 again

test_wickworks_lifecycle.py covers the Docker behaviour itself (the immutable
NetworkMode binding, restart also stranding the sidecar); this file only
proves the blood-wicks healthcheck sees it.

Runs on the host (`make test-integration`) because it drives the real
`docker compose` CLI through the host docker socket.
"""

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from .host_shared_fixture import create_host_shared_fixture_dir

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_IMAGE = "python:3.12-alpine"
# Must equal the image docker-compose.yml.j2 renders for `ta.engine: blood-wicks`
# (tests/test_config_generation.py pins that side).
BLOOD_WICKS_IMAGE = (
    "psyb0t/blood-wicks:v0.2.0@sha256:"
    "37dd4b992007d52ada97567d9ccc401438038d9d484fea7a7fd854a2ff122c28"
)
WICKS_BINARY = "/usr/local/bin/wicks"

GATEWAY_PORTS = (8021, 8022, 8023, 8024)
GATEWAY_HOST = "127.0.0.1"
PROJECT = "blood-wicks-lifecycle-test"
SIDECAR_CONTAINER = f"{PROJECT}-sidecar-1"
OWNER_SCRIPT_PATH = "/owner.py"
STARTUP_TIMEOUT_SECONDS = 60
HEALTHY = 0
UNHEALTHY = 1


def _require_compose():
    if shutil.which("docker") is None:
        pytest.skip("docker not available")
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("docker compose not available")


def _compose(project_dir, *args, check=True):
    cmd = [
        "docker",
        "compose",
        "-p",
        PROJECT,
        "-f",
        str(project_dir / "docker-compose.yml"),
        *args,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if check and result.returncode != 0:
        raise AssertionError(
            f"{' '.join(cmd)} failed (rc={result.returncode})\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )
    return result


def _owner_server():
    """Holds the gateway ports open, as the mt5 container's dockurr services do.
    They move to the new netns when the owner is recreated."""
    ports = ",".join(str(port) for port in GATEWAY_PORTS)
    return f"""import socket, threading, time

def listen(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port))
    s.listen(16)
    while True:
        c, _ = s.accept()
        c.close()

for p in [int(x) for x in "{ports}".split(",")]:
    threading.Thread(target=listen, args=(p,), daemon=True).start()

while True:
    time.sleep(1)
"""


def _write_project(project_dir):
    required = ",".join(f"{GATEWAY_HOST}:{port}" for port in GATEWAY_PORTS)
    (project_dir / "owner.py").write_text(_owner_server(), encoding="utf-8")
    (project_dir / "docker-compose.yml").write_text(
        f"""services:
  owner:
    image: {PYTHON_IMAGE}
    command: ["python3", "-u", "{OWNER_SCRIPT_PATH}"]
    volumes:
      - ./owner.py:{OWNER_SCRIPT_PATH}:ro
  sidecar:
    image: {BLOOD_WICKS_IMAGE}
    network_mode: "service:owner"
    depends_on:
      - owner
    environment:
      HEALTHCHECK_REQUIRE_TCP: "{required}"
""",
        encoding="utf-8",
    )


def _healthcheck_exit():
    result = subprocess.run(
        ["docker", "exec", SIDECAR_CONTAINER, WICKS_BINARY, "healthcheck"],
        capture_output=True,
        text=True,
    )
    return result.returncode


def _wait_healthy():
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if _healthcheck_exit() == HEALTHY:
            return
        time.sleep(1)
    raise TimeoutError(f"sidecar never became healthy within {STARTUP_TIMEOUT_SECONDS}s")


@pytest.fixture(scope="module")
def lifecycle():
    _require_compose()
    project_dir = create_host_shared_fixture_dir(REPO_ROOT, "blood-wicks-lifecycle")
    try:
        _write_project(project_dir)
        _compose(project_dir, "up", "-d")
        _wait_healthy()
        yield project_dir
    finally:
        _compose(project_dir, "down", "-v", "--remove-orphans", check=False)
        shutil.rmtree(project_dir)


def test_blood_wicks_sidecar_starts_healthy(lifecycle):
    """Sharing the live owner netns, the gateway ports answer."""
    assert _healthcheck_exit() == HEALTHY


def test_recreating_owner_alone_makes_blood_wicks_unhealthy(lifecycle):
    """The owner's gateway ports move to its new netns; the stranded sidecar's
    own server still answers /health, so only HEALTHCHECK_REQUIRE_TCP can tell."""
    _compose(lifecycle, "up", "-d", "--force-recreate", "--no-deps", "owner")

    assert _healthcheck_exit() == UNHEALTHY


def test_recreating_owner_with_blood_wicks_makes_it_healthy_again(lifecycle):
    """The vm-watchdog's repair: recreate the owner together with its sidecar."""
    _compose(lifecycle, "up", "-d", "--force-recreate", "--no-deps", "owner", "sidecar")

    _wait_healthy()
    assert _healthcheck_exit() == HEALTHY
