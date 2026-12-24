"""Tests for scripts/sync_clock.py, which makes Windows sync its own clock."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "sync_clock.py"


@pytest.fixture
def sc(monkeypatch):
    spec = importlib.util.spec_from_file_location("sync_clock", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    return module


@pytest.fixture
def windows(sc, monkeypatch):
    """A scripted Windows: records commands, fails the ones listed in `failing`
    as many times as given."""
    calls, failing = [], {}

    def run(command, **kwargs):
        calls.append(command)
        key = " ".join(command[:2])
        if failing.get(key, 0) > 0:
            failing[key] -= 1
            return subprocess.CompletedProcess(command, 1, stdout=b"no time\r\ndata")
        return subprocess.CompletedProcess(command, 0, stdout=b"done")

    monkeypatch.setattr(sc.subprocess, "run", run)
    return calls, failing


def _sync(sc, tmp_path):
    start, full = tmp_path / "start.log", tmp_path / "full.log"
    assert sc.main(["sync_clock.py", str(start), str(full)]) == 0
    return start.read_text(encoding="utf-8"), full.read_text(encoding="utf-8")


def _resyncs(calls):
    return [c for c in calls if c[:2] == ["w32tm", "/resync"]]


def test_windows_gets_several_time_servers_before_it_syncs(sc, windows, tmp_path):
    calls, _ = windows
    start, _ = _sync(sc, tmp_path)
    config = next(c for c in calls if c[:2] == ["w32tm", "/config"])
    peers = next(a for a in config if a.startswith("/manualpeerlist:"))
    assert len(peers.split(":", 1)[1].split()) > 1
    assert "windows.com" not in peers
    assert "/syncfromflags:MANUAL" in config
    assert calls.index(config) < calls.index(_resyncs(calls)[0])
    assert "clock sync: ok" in start


def test_an_already_running_time_service_is_no_problem(sc, windows, tmp_path):
    _, failing = windows
    failing["net start"] = 1
    start, _ = _sync(sc, tmp_path)
    assert "clock sync: ok" in start


def test_a_network_that_comes_up_late_still_gets_a_sync(sc, windows, tmp_path):
    calls, failing = windows
    failing["w32tm /resync"] = 3
    start, _ = _sync(sc, tmp_path)
    assert len(_resyncs(calls)) == 4
    assert "WARN" not in start


def test_no_answer_logs_a_warning_and_exits_zero(sc, windows, tmp_path):
    calls, failing = windows
    failing["w32tm /resync"] = 1000
    start, full = _sync(sc, tmp_path)
    assert len(_resyncs(calls)) == sc.SYNC_ATTEMPTS
    assert "WARN: clock sync: no time server answered" in start
    assert "no time data" in start
    assert "[clock] WARN: clock sync" in full


def test_a_failed_setup_logs_a_warning_and_exits_zero(sc, windows, tmp_path):
    calls, failing = windows
    failing["w32tm /config"] = 1
    start, _ = _sync(sc, tmp_path)
    assert "WARN: clock sync: could not set the time servers" in start
    assert not _resyncs(calls)


@pytest.mark.parametrize("error", [
    FileNotFoundError("w32tm"),
    subprocess.TimeoutExpired("w32tm", 30),
])
def test_a_missing_or_hung_command_never_stops_the_boot(sc, tmp_path, monkeypatch, error):
    def run(command, **kwargs):
        raise error

    monkeypatch.setattr(sc.subprocess, "run", run)
    start, _ = _sync(sc, tmp_path)
    assert "WARN: clock sync" in start


def test_a_moved_clock_is_logged(sc, windows, tmp_path, monkeypatch):
    wall = iter([1000.0, 1061.0])
    steady = iter([50.0, 51.0])
    monkeypatch.setattr(sc.time, "time", lambda: next(wall))
    monkeypatch.setattr(sc.time, "monotonic", lambda: next(steady))
    start, _ = _sync(sc, tmp_path)
    assert "guest clock moved by +60.0s" in start


def test_quiet_syncs_but_logs_only_what_needs_attention(sc, windows, tmp_path):
    calls, failing = windows
    start = tmp_path / "start.log"
    argv = ["sync_clock.py", "--quiet", str(start), str(tmp_path / "full.log")]
    assert sc.main(argv) == 0
    assert _resyncs(calls)
    assert not start.exists()
    failing["w32tm /resync"] = 1000
    assert sc.main(argv) == 0
    assert "WARN: clock sync" in start.read_text(encoding="utf-8")


def test_the_script_exits_zero_where_there_is_no_windows(tmp_path):
    start = tmp_path / "start.log"
    done = subprocess.run([sys.executable, str(SCRIPT), str(start)], check=False,
                          env={"PATH": str(tmp_path)})
    assert done.returncode == 0
    assert "WARN: clock sync" in start.read_text(encoding="utf-8")


def test_start_bat_syncs_the_clock_on_every_boot_and_every_ten_minutes():
    text = (SCRIPT.parent / "start.bat").read_text(encoding="ascii")
    call = '"%PYDIR%\\python.exe" "%SCRIPTS%\\sync_clock.py" '
    logs = '"%START_LOG%" "%FULL_LOG%"'
    install_done = text.index('"install.bat done."')
    boot_sync = text.index(call + logs)
    terminals_parsed = text.index(":: -- Parse config.yaml terminals once")
    assert install_done < boot_sync < terminals_parsed
    assert text.index(call + "--quiet " + logs) > text.index("\n:status_loop")
    # The loop waits 60 s per pass.
    assert "set CLOCK_SYNC_EVERY=10\n" in text
    assert "syncfromflags:NO" not in text


def test_run_sh_copies_sync_clock_into_the_vm():
    run_sh = (SCRIPT.parent.parent / "run.sh").read_text(encoding="utf-8")
    assert 'scripts/sync_clock.py" "${DIR}/data/shared/scripts/sync_clock.py"' in run_sh
