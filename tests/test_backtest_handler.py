"""Validation-level tests for mt5api.backtest.handler.

Subprocess (terminal64.exe) is monkeypatched out so the worker thread does
not actually launch MT5. We only test request validation, INI parsing,
asset resolution, credential injection, and the queued response shape.
"""
from __future__ import annotations

import io
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mt5api.backtest import handler, jobs
from mt5api.server import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    # Isolate filesystem state for every test.
    terminal_dir = tmp_path / "terminal"
    terminal_dir.mkdir()
    terminal_path = terminal_dir / "terminal64.exe"
    terminal_path.write_text("stub")
    assets_dir = tmp_path / "assets"
    (assets_dir / "experts").mkdir(parents=True)
    (assets_dir / "sets").mkdir(parents=True)
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    job_dir = log_dir / "backtest-jobs"

    monkeypatch.setattr(handler, "TERMINAL_DIR", str(terminal_dir))
    monkeypatch.setattr(handler, "TERMINAL_PATH", str(terminal_path))
    monkeypatch.setattr(handler, "ASSETS_DIR", str(assets_dir))
    monkeypatch.setattr(handler, "LOG_DIR", str(log_dir))
    monkeypatch.setattr(handler, "BACKTEST_JOB_DIR", str(job_dir))
    monkeypatch.setattr(handler, "BROKER", "testbroker")
    monkeypatch.setattr(handler, "ACCOUNT", "testacct")
    monkeypatch.setattr(jobs, "BACKTEST_JOB_DIR", str(job_dir))
    jobs.BACKTEST_JOBS.clear()

    monkeypatch.setattr(handler, "_load_account_config", lambda: {
        "login": 12345678,
        "password": "secret",
        "server": "Test-Server",
    })

    # Don't actually spawn worker threads; tests inspect queued state only.
    monkeypatch.setattr(handler.threading, "Thread", _NoopThread)

    # Disable auth so /backtest is reachable without a token.
    monkeypatch.setattr("mt5api.server.API_TOKEN", "")

    app.config["TESTING"] = True
    return app.test_client(), tmp_path


class _NoopThread:
    def __init__(self, *_, **__):
        pass

    def start(self):
        pass


_VALID_INI = (
    "[Tester]\n"
    "Expert=will be overridden\n"
    "Symbol=NZDJPY\n"
    "Period=M15\n"
    "FromDate=2020.01.01\n"
    "ToDate=2025.01.01\n"
    "Model=2\n"
)

_OPTIMIZATION_INI = _VALID_INI + "Optimization=2\n"
_MODE3_OPTIMIZATION_INI = _VALID_INI + "Optimization=3\n"


def _multipart(ini_text=_VALID_INI, expert_bytes=b"EX5BYTES", expert_filename="MyEA.ex5",
               set_bytes=None, set_filename=None, expert_name=None, set_name=None,
               include_ini=True):
    fields = {}
    if include_ini:
        fields["ini"] = (io.BytesIO(ini_text.encode("utf-8")), "tester.ini")
    if expert_bytes is not None:
        fields["expert"] = (io.BytesIO(expert_bytes), expert_filename)
    if set_bytes is not None:
        fields["set"] = (io.BytesIO(set_bytes), set_filename)
    if expert_name is not None:
        fields["expert_name"] = expert_name
    if set_name is not None:
        fields["set_name"] = set_name
    return fields


def test_missing_ini_returns_400(client):
    c, _ = client
    resp = c.post("/backtest", data=_multipart(include_ini=False, expert_bytes=b"x"),
                  content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "ini" in resp.get_json()["error"].lower()


def test_build_set_route_returns_mt5_style_set_text(client):
    c, _ = client
    resp = c.post(
        "/backtest/build-set",
        json={
            "parameters": [
                {"name": "_Properties_", "value": "------"},
                {
                    "name": "Take_Profit",
                    "value": 92,
                    "start": 80,
                    "step": 4,
                    "stop": 92,
                    "optimize": True,
                },
            ]
        },
    )
    assert resp.status_code == 200
    assert resp.get_data(as_text=True) == (
        "_Properties_=------\n"
        "Take_Profit=92||80||4||92||Y\n"
    )


def test_build_set_route_requires_json(client):
    c, _ = client
    resp = c.post("/backtest/build-set", data="{}", content_type="text/plain")
    assert resp.status_code == 400
    assert "content-type" in resp.get_json()["error"].lower()


def test_missing_expert_returns_400(client):
    c, _ = client
    resp = c.post("/backtest", data=_multipart(expert_bytes=None),
                  content_type="multipart/form-data")
    assert resp.status_code == 400
    assert "expert" in resp.get_json()["error"].lower()


def test_path_traversal_in_expert_name_rejected(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(expert_bytes=None, expert_name="../etc/passwd.ex5"),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "filename" in resp.get_json()["error"].lower()


def test_unknown_asset_name_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(expert_bytes=None, expert_name="missing.ex5"),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "not found" in resp.get_json()["error"].lower()


def test_ini_without_tester_section_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(ini_text="[Common]\nLogin=1\n"),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "tester" in resp.get_json()["error"].lower()


def test_happy_path_inline_upload_returns_202(client):
    c, tmp = client
    resp = c.post("/backtest", data=_multipart(),
                  content_type="multipart/form-data")
    assert resp.status_code == 202, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["status"] == "queued"
    assert body["broker"] == "testbroker"
    assert body["account"] == "testacct"
    assert body["jobId"]
    assert body["statusUrl"].endswith(body["jobId"])
    assert resp.headers.get("Retry-After")

    # Stage dir + persisted files exist.
    job_id = body["jobId"]
    stage_dir = os.path.join(handler.BACKTEST_JOB_DIR, job_id)
    assert os.path.exists(os.path.join(stage_dir, "MyEA.ex5"))
    assert os.path.exists(os.path.join(stage_dir, "normalized.ini"))

    # Credentials were injected; expert was rewritten to Uploaded\<base>.
    norm = open(os.path.join(stage_dir, "normalized.ini"), encoding="utf-8").read()
    assert "Login=12345678" in norm
    assert "Server=Test-Server" in norm
    assert "Expert=Uploaded\\MyEA" in norm


def test_optimization_submission_sets_xml_report_and_payload_fields(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(ini_text=_OPTIMIZATION_INI),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    body = resp.get_json()
    assert body["optimizationType"] == 2
    assert body["optimizationResults"] is None

    job = jobs.load_job(body["jobId"])
    assert job["optimizationType"] == 2
    assert job["reportName"].endswith(".xml")


def test_top_passes_form_override_is_stored(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(ini_text=_OPTIMIZATION_INI), "topPasses": "10"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    job = jobs.load_job(resp.get_json()["jobId"])
    assert job["topPasses"] == 10


def test_invalid_top_passes_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(ini_text=_OPTIMIZATION_INI), "topPasses": "0"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "toppasses" in resp.get_json()["error"].lower()


def test_backtest_timeout_form_override_is_stored(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(), "timeout": "15m"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    job = jobs.load_job(resp.get_json()["jobId"])
    assert job["timeoutSeconds"] == 900


def test_invalid_backtest_timeout_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(), "timeout": "abc"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "invalid duration" in resp.get_json()["error"].lower()


def test_infinite_backtest_timeout_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(), "timeout": "inf"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_backtest_timeout_above_cap_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(), "timeout": "999999h"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_zero_backtest_timeout_returns_400(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(), "timeout": "0"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 400
    assert "error" in resp.get_json()


def test_backtest_timeout_within_cap_is_accepted(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data={**_multipart(), "timeout": "1h"},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    job = jobs.load_job(resp.get_json()["jobId"])
    assert job["timeoutSeconds"] == 3600


def test_host_managed_asset_resolves(client):
    c, tmp = client
    expert_path = tmp / "assets" / "experts" / "Hosted.ex5"
    expert_path.write_bytes(b"hosted-bytes")
    set_path = tmp / "assets" / "sets" / "hosted.set"
    set_path.write_bytes(b"hosted-set")

    resp = c.post(
        "/backtest",
        data=_multipart(expert_bytes=None, expert_name="Hosted.ex5", set_name="hosted.set"),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)
    job_id = resp.get_json()["jobId"]
    stage_dir = os.path.join(handler.BACKTEST_JOB_DIR, job_id)
    assert open(os.path.join(stage_dir, "Hosted.ex5"), "rb").read() == b"hosted-bytes"
    # Set file is namespaced with the jobId to avoid concurrent collisions.
    assert os.path.exists(os.path.join(stage_dir, f"{job_id}__hosted.set"))


def test_status_unknown_job_returns_404(client):
    c, _ = client
    resp = c.get("/backtest/does-not-exist")
    assert resp.status_code == 404


def test_report_and_log_404_when_not_ready(client):
    c, _ = client
    resp = c.post("/backtest", data=_multipart(), content_type="multipart/form-data")
    job_id = resp.get_json()["jobId"]
    # Worker is no-op so neither file exists.
    assert c.get(f"/backtest/{job_id}/report").status_code == 404
    assert c.get(f"/backtest/{job_id}/log").status_code == 404


def test_xml_report_is_served_with_application_xml(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(ini_text=_OPTIMIZATION_INI),
        content_type="multipart/form-data",
    )
    job = jobs.load_job(resp.get_json()["jobId"])
    os.makedirs(os.path.dirname(job["reportPath"]), exist_ok=True)
    with open(job["reportPath"], "w", encoding="utf-8") as handle:
        handle.write("<xml />")

    report_resp = c.get(f"/backtest/{job['jobId']}/report")
    assert report_resp.status_code == 200
    assert report_resp.mimetype == "application/xml"


def test_mode3_falls_back_to_symbols_xml_report(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(ini_text=_MODE3_OPTIMIZATION_INI),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)

    job_id = resp.get_json()["jobId"]
    queued_job = jobs.load_job(job_id)
    symbols_report_path = f"{os.path.splitext(queued_job['reportPath'])[0]}.symbols.xml"

    def _fake_run(*args, **kwargs):
        os.makedirs(os.path.dirname(symbols_report_path), exist_ok=True)
        with open(symbols_report_path, "w", encoding="utf-8") as handle:
            handle.write("<xml />")
        return SimpleNamespace(returncode=0)

    with patch.object(handler.subprocess, "run", side_effect=_fake_run), patch.object(
        handler.cache_parser,
        "parse_cache_details",
        return_value={
            "rows": [{"Result": 123.45}],
            "cache": {"name": "cache.opt", "rowCount": 1},
        },
    ) as parse_cache, patch.object(
        handler.optimization_parser,
        "parse_optimization_report",
        return_value=[{"Result": 999.99}],
    ) as parse_report:
        handler._execute_job(job_id)

    job = jobs.load_job(job_id)
    assert job["status"] == "completed"
    assert job["reportPath"] == symbols_report_path
    assert job["reportName"].endswith(".symbols.xml")
    assert job["optimizationResults"] == [{"Result": 123.45}]
    assert job["optimizationCache"] == {"name": "cache.opt", "rowCount": 1}
    parse_cache.assert_called_once_with(queued_job["debugIniPath"], handler.TERMINAL_DIR, 50)
    parse_report.assert_not_called()


def test_non_mode3_falls_back_to_xml_when_cache_results_empty(client):
    c, _ = client
    resp = c.post(
        "/backtest",
        data=_multipart(ini_text=_OPTIMIZATION_INI),
        content_type="multipart/form-data",
    )
    assert resp.status_code == 202, resp.get_data(as_text=True)

    job_id = resp.get_json()["jobId"]
    queued_job = jobs.load_job(job_id)

    def _fake_run(*args, **kwargs):
        os.makedirs(os.path.dirname(queued_job["reportPath"]), exist_ok=True)
        with open(queued_job["reportPath"], "w", encoding="utf-8") as handle:
            handle.write("<xml />")
        return SimpleNamespace(returncode=0)

    with patch.object(handler.subprocess, "run", side_effect=_fake_run), patch.object(
        handler.cache_parser,
        "parse_cache_details",
        return_value={"rows": [], "cache": {"name": "cache.opt", "rowCount": 0}},
    ) as parse_cache, patch.object(
        handler.optimization_parser,
        "parse_optimization_report",
        return_value=[{"Result": 321.0}],
    ) as parse_report:
        handler._execute_job(job_id)

    job = jobs.load_job(job_id)
    assert job["status"] == "completed"
    assert job["optimizationResults"] == [{"Result": 321.0}]
    assert job["optimizationCache"] == {"name": "cache.opt", "rowCount": 0}
    parse_cache.assert_called_once_with(queued_job["debugIniPath"], handler.TERMINAL_DIR, 50)
    parse_report.assert_called_once_with(queued_job["reportPath"], 50)


def test_build_ini_route_returns_text(client):
    c, _ = client
    resp = c.post(
        "/backtest/build-ini",
        json={
            "symbol": "NZDJPY",
            "timeframe": "M15",
            "expert": "EA.ex5",
            "lastYears": 5,
            "modelling": "open-prices",
            "latencyMs": 5,
        },
    )
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "[Tester]" in body
    assert "Symbol=NZDJPY" in body
    assert "ExecutionMode=5" in body


def test_build_ini_route_validation_error(client):
    c, _ = client
    resp = c.post("/backtest/build-ini", json={"symbol": "X", "timeframe": "BAD",
                                               "expert": "EA.ex5", "lastDays": 1})
    assert resp.status_code == 400
    assert "timeframe" in resp.get_json()["error"].lower()


def test_build_ini_requires_json(client):
    c, _ = client
    resp = c.post("/backtest/build-ini", data="not json", content_type="text/plain")
    assert resp.status_code == 400


# ── Tester-process matching ─────────────────────────────────────────


def test_in_terminal_dir_matches_the_resolved_path_of_a_linked_terminal_dir(monkeypatch, tmp_path):
    # In the VM, Desktop\Shared links to \\host.lan\Data and Windows reports a
    # process's exe by the resolved path, never by the link it was launched as.
    real = tmp_path / "host-data" / "terminals" / "metaquotes" / "demo" / "h"
    real.mkdir(parents=True)
    link = tmp_path / "Shared"
    link.symlink_to(tmp_path / "host-data")
    monkeypatch.setattr(handler, "TERMINAL_DIR", str(link / "terminals" / "metaquotes" / "demo" / "h"))

    assert handler._in_terminal_dir(str(real / "terminal64.exe"))
    assert handler._in_terminal_dir(str(link / "terminals" / "metaquotes" / "demo" / "h" / "terminal64.exe"))


def test_in_terminal_dir_never_matches_a_sibling_through_the_resolved_path(monkeypatch, tmp_path):
    (tmp_path / "host-data" / "terminals" / "demo" / "a").mkdir(parents=True)
    (tmp_path / "Shared").symlink_to(tmp_path / "host-data")
    monkeypatch.setattr(handler, "TERMINAL_DIR", str(tmp_path / "Shared" / "terminals" / "demo" / "a"))

    assert not handler._in_terminal_dir(str(tmp_path / "host-data" / "terminals" / "demo" / "a2" / "terminal64.exe"))
    assert not handler._in_terminal_dir("")


def test_in_terminal_dir_picks_up_a_link_that_resolves_after_the_first_lookup(monkeypatch, tmp_path):
    # The share can be unreachable when the first lookup runs, in which case
    # realpath() hands back the configured path. That miss must not be cached.
    monkeypatch.setattr(handler, "_resolved_terminal_dir_forms", {})
    terminal_dir = str(tmp_path / "Shared" / "terminals" / "demo" / "h")
    resolved_dir = str(tmp_path / "host-data" / "terminals" / "demo" / "h")
    resolved_exe = os.path.join(resolved_dir, "terminal64.exe")
    monkeypatch.setattr(handler, "TERMINAL_DIR", terminal_dir)

    monkeypatch.setattr(os.path, "realpath", lambda path: path)
    assert not handler._in_terminal_dir(resolved_exe)

    monkeypatch.setattr(os.path, "realpath", lambda path: resolved_dir)
    assert handler._in_terminal_dir(resolved_exe)


def test_in_terminal_dir_still_matches_the_configured_path_when_resolving_fails(monkeypatch, tmp_path):
    monkeypatch.setattr(handler, "_resolved_terminal_dir_forms", {})
    terminal_dir = str(tmp_path / "Shared" / "terminals" / "demo" / "h")
    monkeypatch.setattr(handler, "TERMINAL_DIR", terminal_dir)

    def _unresolvable(path):
        raise OSError("share not reachable")

    monkeypatch.setattr(os.path, "realpath", _unresolvable)

    assert handler._in_terminal_dir(os.path.join(terminal_dir, "terminal64.exe"))
    assert not handler._in_terminal_dir(str(tmp_path / "elsewhere" / "terminal64.exe"))


# ── /tail testerLog: only the job's own part of the shared tester log ──


def _tester_line(text):
    return f"KP\t0\t10:00:00.000\tTester\t{text}\r\n".encode("utf-16-le")


def _queue_with_tester_log(client):
    c, _ = client
    tester_logs = os.path.join(handler.TERMINAL_DIR, "Tester", "logs")
    os.makedirs(tester_logs)
    day_log = os.path.join(tester_logs, "20261208.log")
    with open(day_log, "wb") as handle:
        handle.write(b"\xff\xfe" + _tester_line("OtherUsersEA on GBPJPY: final balance 12345.67"))
    resp = c.post("/backtest", data=_multipart(), content_type="multipart/form-data")
    assert resp.status_code == 202, resp.get_data(as_text=True)
    return c, resp.get_json()["jobId"], day_log


def _append(path, text):
    with open(path, "ab") as handle:
        handle.write(_tester_line(text))


def _write_report(job):
    os.makedirs(os.path.dirname(job["reportPath"]), exist_ok=True)
    with open(job["reportPath"], "w", encoding="utf-8") as handle:
        handle.write("<html>ok</html>")


def test_tail_tester_log_of_a_run_holds_only_that_runs_lines(client):
    """Through the worker: the marks are taken at launch and as the job lets
    go of the terminal, and /tail answers only the lines in between."""
    c, job_id, day_log = _queue_with_tester_log(client)

    def _fake_run(*args, **kwargs):
        _append(day_log, "MyEA on EURUSD: test passed")
        _write_report(jobs.load_job(job_id))
        return SimpleNamespace(returncode=0)

    with patch.object(handler.subprocess, "run", side_effect=_fake_run):
        handler._execute_job(job_id)
    # The next job on this terminal writes to the same day log.
    _append(day_log, "NextUsersEA on XAUUSD started")

    body = c.get(f"/backtest/{job_id}/tail").get_json()

    assert body["tester_log"].splitlines() == [
        "KP\t0\t10:00:00.000\tTester\tMyEA on EURUSD: test passed",
    ]
    assert body["tester_log_file"] == "20261208.log"
    stored = jobs.load_job(job_id)
    assert stored["tester_log_start"]["file"] == "20261208.log"
    assert stored["tester_log_end"]["offset"] > stored["tester_log_start"]["offset"]
    # The marks are internal: never part of the job's public payload.
    assert "tester_log_start" not in jobs.public_payload(stored)


def test_tail_tester_log_keeps_a_self_relaunched_runs_lines(client):
    """MT5 exits fast and relaunches itself to run the test: the replacement
    terminal's lines, written after the run lock went, are this job's too."""
    c, job_id, day_log = _queue_with_tester_log(client)
    seen_during_wait = {}

    def _fake_run(*args, **kwargs):
        _append(day_log, "LiveUpdate hand-off")
        return SimpleNamespace(returncode=0)

    def _fake_relaunch(_job_id, _report_paths, _deadline):
        _append(day_log, "MyEA on EURUSD: replacement run passed")
        # While the replacement runs, /tail reads on to the log's end.
        seen_during_wait["tail"] = c.get(f"/backtest/{job_id}/tail").get_json()["tester_log"]
        _write_report(jobs.load_job(job_id))
        return True

    with patch.object(handler.subprocess, "run", side_effect=_fake_run), patch.object(
        handler, "_await_self_relaunch", side_effect=_fake_relaunch
    ):
        handler._execute_job(job_id)
    _append(day_log, "NextUsersEA on XAUUSD started")

    tester_log = c.get(f"/backtest/{job_id}/tail").get_json()["tester_log"]

    assert "replacement run passed" in seen_during_wait["tail"]
    assert [ln.split("\t")[-1] for ln in tester_log.splitlines()] == [
        "LiveUpdate hand-off", "MyEA on EURUSD: replacement run passed",
    ]
