"""_tail_terminal_log picks the log that actually describes the run.

The terminal's logs/ directory holds `<date>.log` files plus a `metaeditor.log`
that is written once at install and never again. `metaeditor.log` sorts after
every dated log ("m" > "2"), so selecting by name attached a stale compile tail
to every backtest failure message — which is what hid an agent bind error
behind three-month-old MetaEditor output.
"""
from __future__ import annotations

import os
import time

import pytest

from mt5api.backtest import handler


def _write_utf16(path, text):
    with open(path, "w", encoding="utf-16-le") as handle:
        handle.write(text)


@pytest.fixture
def terminal_logs(monkeypatch, tmp_path):
    terminal_dir = tmp_path / "terminal"
    log_dir = terminal_dir / "logs"
    log_dir.mkdir(parents=True)
    monkeypatch.setattr(handler, "TERMINAL_DIR", str(terminal_dir))
    return log_dir


def _age(path, seconds_ago):
    when = time.time() - seconds_ago
    os.utime(path, (when, when))


def test_prefers_the_run_log_over_metaeditor_log(terminal_logs):
    _write_utf16(terminal_logs / "20260808.log", "Tester\tautomatic testing started\n")
    _write_utf16(terminal_logs / "metaeditor.log", "compiling ancient stuff\n")
    # metaeditor.log is both alphabetically last AND, here, newer on disk —
    # it must still never be chosen.
    _age(terminal_logs / "20260808.log", 3600)
    _age(terminal_logs / "metaeditor.log", 1)

    tail = handler._tail_terminal_log()
    assert "automatic testing started" in tail
    assert "ancient" not in tail


def test_picks_the_newest_dated_log(terminal_logs):
    _write_utf16(terminal_logs / "20260501.log", "old run\n")
    _write_utf16(terminal_logs / "20260808.log", "current run\n")
    _age(terminal_logs / "20260501.log", 90 * 86400)
    _age(terminal_logs / "20260808.log", 5)

    assert "current run" in handler._tail_terminal_log()


def test_newest_wins_even_when_it_sorts_first_by_name(terminal_logs):
    # A log rotated across a year boundary sorts before last year's file.
    _write_utf16(terminal_logs / "20261231.log", "last year\n")
    _write_utf16(terminal_logs / "20270101.log", "this year\n")
    _age(terminal_logs / "20261231.log", 86400)
    _age(terminal_logs / "20270101.log", 5)

    assert "this year" in handler._tail_terminal_log()


def test_returns_empty_when_only_metaeditor_log_exists(terminal_logs):
    _write_utf16(terminal_logs / "metaeditor.log", "compiling\n")
    assert handler._tail_terminal_log() == ""


def test_returns_empty_when_there_is_no_log_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(handler, "TERMINAL_DIR", str(tmp_path / "nothing-here"))
    assert handler._tail_terminal_log() == ""


def test_tail_is_limited_to_the_requested_line_count(terminal_logs):
    _write_utf16(terminal_logs / "20260808.log", "".join(f"line {i}\n" for i in range(50)))
    tail = handler._tail_terminal_log(lines=5)
    assert tail.splitlines() == [f"line {i}" for i in range(45, 50)]


# ── Bounded reads (_read_tail_text) ─────────────────────────────────────
#
# Tailing must stay O(tail), never O(file): the live /tail endpoint is polled
# once a minute per running job against a Tester log that reaches gigabytes
# mid-run. A whole-file read of one of those took 45-65 s per call — decode
# and splitlines hold the GIL, so every thread in the process stalled,
# /ping and the container healthcheck included, and a healthy terminal
# looked wedged from the outside.


def test_read_tail_text_reads_only_the_final_window(tmp_path):
    path = tmp_path / "big.log"
    body = "".join(f"line {i:07d}\n" for i in range(200_000))  # ~2.6 MB utf-8
    path.write_text(body, encoding="utf-8")

    text = handler._read_tail_text(str(path), max_bytes=64 * 1024)

    lines = text.splitlines()
    assert lines[-1] == "line 0199999"
    assert len(text.encode("utf-8")) <= 64 * 1024
    # The window starts mid-file: the truncated first line must be dropped,
    # so every surviving line is complete.
    assert all(ln.startswith("line ") and len(ln) == 12 for ln in lines)


def test_read_tail_text_keeps_utf16_code_units_aligned(tmp_path):
    path = tmp_path / "terminal.log"
    body = "".join(f"запись {i:06d}\n" for i in range(50_000))  # force odd offsets
    with open(path, "w", encoding="utf-16-le") as fh:
        fh.write("﻿")
        fh.write(body)

    text = handler._read_tail_text(str(path), max_bytes=32 * 1024 + 1)

    lines = text.splitlines()
    assert lines[-1] == "запись 049999"
    # A misaligned seek shifts every code unit by one byte and turns the
    # whole tail to mojibake — one intact line proves alignment held.
    assert all(ln.startswith("запись ") for ln in lines)


def test_read_tail_text_small_file_is_returned_whole(tmp_path):
    path = tmp_path / "run.log"
    path.write_text("first\nsecond\n", encoding="utf-8")
    assert handler._read_tail_text(str(path)) == "first\nsecond\n"


def test_read_tail_text_missing_file_is_empty(tmp_path):
    assert handler._read_tail_text(str(tmp_path / "absent.log")) == ""


def test_tail_terminal_log_is_bounded(terminal_logs):
    huge = "".join(f"entry {i:08d}\n" for i in range(300_000))  # ~9.7 MB utf-16
    _write_utf16(terminal_logs / "20260829.log", huge)

    tail = handler._tail_terminal_log(lines=5)

    assert tail.splitlines() == [f"entry {i:08d}" for i in range(299_995, 300_000)]


# ── _tail_dir_log (the live /tail endpoint's picker) ────────────────────
#
# Same two rules as _tail_terminal_log — newest by mtime, never
# metaeditor.log — which this helper predated and never received.


def test_tail_dir_log_never_picks_metaeditor_log(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _write_utf16(log_dir / "20260808.log", "Tester\tautomatic testing started\n")
    _write_utf16(log_dir / "metaeditor.log", "compiling ancient stuff\n")
    _age(log_dir / "20260808.log", 3600)
    _age(log_dir / "metaeditor.log", 1)

    path, tail = handler._tail_dir_log(str(log_dir), 20)

    assert path.endswith("20260808.log")
    assert "ancient" not in tail


def test_tail_dir_log_picks_newest_by_mtime_not_name(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    _write_utf16(log_dir / "20261231.log", "last year\n")
    _write_utf16(log_dir / "20270101.log", "this year\n")
    _age(log_dir / "20261231.log", 5)       # older name, newer mtime
    _age(log_dir / "20270101.log", 86400)

    path, tail = handler._tail_dir_log(str(log_dir), 20)

    assert path.endswith("20261231.log")
    assert tail == "last year"


def test_tail_dir_log_is_bounded_on_a_large_log(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    huge = "".join(f"tick {i:08d}\n" for i in range(300_000))
    _write_utf16(log_dir / "20260829.log", huge)

    _, tail = handler._tail_dir_log(str(log_dir), 3)

    assert tail.splitlines() == [f"tick {i:08d}" for i in range(299_997, 300_000)]


def test_tail_dir_log_empty_dir(tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    assert handler._tail_dir_log(str(log_dir), 20) == (None, "")


# ── testerLog on /tail: only this job's part of the shared tester log ───
#
# <TERMINAL_DIR>/Tester/logs/<YYYYMMDD>.log is the terminal's day log, shared
# by every job the terminal runs that day. Its plain tail opened a run with the
# previous job's lines (another user's expert, symbol and results), so /tail
# reads from where the log stood at this job's launch, and, once the job is
# over, up to where it stood when the job let go of the terminal.

import flask  # noqa: E402

from mt5api.backtest import jobs  # noqa: E402

PREVIOUS_JOB = (
    "KP\t0\t10:00:00.000\tTester\tExperts\\Uploaded\\OtherUsersEA.ex5 on GBPJPY,H1\n"
    "KP\t0\t10:05:00.000\tTester\tfinal balance 12345.67 USD\n"
)
THIS_JOB = (
    "KP\t0\t10:06:00.000\tTester\tExperts\\Uploaded\\MyEA.ex5 on EURUSD,M15\n"
    "KP\t0\t10:07:00.000\tTester\tfinal balance 10500.00 USD\n"
)
NEXT_JOB = "KP\t0\t10:08:00.000\tTester\tExperts\\Uploaded\\NextUsersEA.ex5 on XAUUSD,H4\n"


def _append_utf16(path, text):
    # MT5 writes its logs as UTF-16-LE with a BOM; appends carry no BOM.
    exists = os.path.exists(path)
    with open(path, "ab") as handle:
        if not exists:
            handle.write(b"\xff\xfe")
        handle.write(text.encode("utf-16-le"))


@pytest.fixture
def tester_job(monkeypatch, tmp_path):
    """A terminal with a Tester/logs dir and one job whose state lives in a
    dict (load_job/update_job patched), as the real job file would hold it."""
    terminal_dir = tmp_path / "terminal"
    tester_logs = terminal_dir / "Tester" / "logs"
    tester_logs.mkdir(parents=True)
    (terminal_dir / "logs").mkdir()
    monkeypatch.setattr(handler, "TERMINAL_DIR", str(terminal_dir))
    state = {"jobId": "job1", "status": "running", "logPath": None}
    monkeypatch.setattr(jobs, "load_job", lambda job_id: dict(state) if job_id == "job1" else None)

    def update_job(job_id, **changes):
        state.update(changes)
        return dict(state)

    monkeypatch.setattr(jobs, "update_job", update_job)
    return tester_logs, state


def _tester_tail(lines=200):
    app = flask.Flask(__name__)
    with app.test_request_context(f"/backtest/job1/tail?lines={lines}"):
        response = handler.get_tail("job1")
        return response.get_json()


def test_tail_tester_log_holds_only_this_jobs_lines(tester_job):
    tester_logs, _ = tester_job
    day_log = tester_logs / "20261208.log"
    _append_utf16(day_log, PREVIOUS_JOB)

    handler._record_tester_log_start("job1")
    _append_utf16(day_log, THIS_JOB)

    body = _tester_tail()

    assert body["testerLog"].splitlines() == [ln.strip() for ln in THIS_JOB.splitlines()]
    assert "OtherUsersEA" not in body["testerLog"]
    assert "12345.67" not in body["testerLog"]
    assert body["testerLogFile"] == "20261208.log"


def test_tail_tester_log_of_a_finished_job_leaves_out_the_next_job(tester_job):
    tester_logs, state = tester_job
    day_log = tester_logs / "20261208.log"
    _append_utf16(day_log, PREVIOUS_JOB)
    handler._record_tester_log_start("job1")
    _append_utf16(day_log, THIS_JOB)
    # The job lets go of the terminal, its final state is written, and the
    # next job on the terminal starts writing to the same day log.
    handler._note_tester_log_end("job1")
    state.update(status="completed")
    _append_utf16(day_log, NEXT_JOB)

    tester_log = _tester_tail()["testerLog"]

    assert "MyEA" in tester_log
    assert "NextUsersEA" not in tester_log
    assert "OtherUsersEA" not in tester_log


def test_tail_tester_log_across_midnight_reads_both_days(tester_job):
    tester_logs, _ = tester_job
    _append_utf16(tester_logs / "20261208.log", PREVIOUS_JOB)
    handler._record_tester_log_start("job1")
    _append_utf16(tester_logs / "20261208.log", "KP\t0\t23:59:00.000\tTester\tbefore midnight\n")
    _append_utf16(tester_logs / "20261209.log", "KP\t0\t00:01:00.000\tTester\tafter midnight\n")

    body = _tester_tail()

    assert [ln.split("\t")[-1] for ln in body["testerLog"].splitlines()] == [
        "before midnight", "after midnight",
    ]
    assert body["testerLogFile"] == "20261209.log"


def test_tail_tester_log_with_no_log_at_launch_reads_the_new_log(tester_job):
    tester_logs, _ = tester_job
    handler._record_tester_log_start("job1")
    _append_utf16(tester_logs / "20261208.log", THIS_JOB)

    assert "MyEA" in _tester_tail()["testerLog"]


def test_tail_tester_log_is_empty_for_a_job_that_never_launched(tester_job):
    tester_logs, _ = tester_job
    _append_utf16(tester_logs / "20261208.log", PREVIOUS_JOB)

    body = _tester_tail()

    assert body["testerLog"] == ""
    assert body["testerLogFile"] is None


def test_tail_tester_log_after_rotation_emptied_the_log_mid_run(tester_job):
    tester_logs, _ = tester_job
    day_log = tester_logs / "20261208.log"
    _append_utf16(day_log, PREVIOUS_JOB * 20)
    handler._record_tester_log_start("job1")
    # The rotation truncates an oversize log in place; the run keeps writing.
    with open(day_log, "r+b") as handle:
        handle.truncate(0)
    _append_utf16(day_log, THIS_JOB)

    tester_log = _tester_tail()["testerLog"]

    assert "MyEA" in tester_log
    assert "OtherUsersEA" not in tester_log


def test_tail_tester_log_of_a_finished_job_whose_log_was_emptied_is_empty(tester_job):
    tester_logs, state = tester_job
    day_log = tester_logs / "20261208.log"
    _append_utf16(day_log, PREVIOUS_JOB)
    handler._record_tester_log_start("job1")
    _append_utf16(day_log, THIS_JOB)
    handler._note_tester_log_end("job1")
    state.update(status="completed")
    # Rotated after the job: whatever is there now was written later.
    with open(day_log, "r+b") as handle:
        handle.truncate(0)
    _append_utf16(day_log, NEXT_JOB)

    assert _tester_tail()["testerLog"] == ""


def test_tail_tester_log_read_stays_bounded(tester_job, monkeypatch):
    tester_logs, _ = tester_job
    day_log = tester_logs / "20261208.log"
    _append_utf16(day_log, PREVIOUS_JOB)
    handler._record_tester_log_start("job1")
    _append_utf16(day_log, "".join(f"tick {i:08d}\n" for i in range(300_000)))  # ~8 MB
    reads = []
    real_read = handler._read_tail_text

    def spy(path, max_bytes=handler.TAIL_MAX_BYTES, start=0, end=None):
        reads.append(max_bytes)
        return real_read(path, max_bytes=max_bytes, start=start, end=end)

    monkeypatch.setattr(handler, "_read_tail_text", spy)

    tester_log = _tester_tail(lines=10)["testerLog"]

    assert tester_log.splitlines() == [f"tick {i:08d}" for i in range(299_990, 300_000)]
    assert reads == [handler.TAIL_MAX_BYTES]


def test_read_tail_text_range_starts_at_start(tmp_path):
    path = tmp_path / "t.log"
    _append_utf16(path, "old line\n")
    start = os.path.getsize(path)
    _append_utf16(path, "new line\n")
    end = os.path.getsize(path)
    _append_utf16(path, "later line\n")

    assert handler._read_tail_text(str(path), start=start, end=end) == "new line\n"
