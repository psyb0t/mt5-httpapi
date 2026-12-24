"""Point Windows' own time service at public time servers and sync the clock.

    sync_clock.py [--quiet] <start.log> <full.log>

Windows asks only time.windows.com by default, and that lookup failed in the
VM on every boot, so the guest clock was never corrected and every timestamp
the API and the event log wrote drifted with it. start.bat runs this once per
boot, before any terminal starts, and again every 10 minutes from its status
loop with --quiet, which logs only corrections and warnings.

The network may not be up yet right after logon, so the sync is retried for a
short while. When no server answers, the clock is left alone and a warning is
logged. The script always exits 0: a clock problem must never stop a boot.

Runs inside the VM with only the standard library. Keep it ASCII (WIN1, WIN2
apply to what start.bat calls).
"""

from __future__ import annotations

import datetime
import subprocess
import sys
import time

TIME_SERVERS = ("time.cloudflare.com", "0.pool.ntp.org", "1.pool.ntp.org", "2.pool.ntp.org")
# 0x8 sends plain client requests; w32time's default mode is refused by some servers.
CLIENT_MODE_FLAG = "0x8"
QUIET_FLAG = "--quiet"
SYNC_ATTEMPTS = 6
RETRY_WAIT_SECONDS = 5
COMMAND_TIMEOUT_SECONDS = 30
# A smaller correction is normal upkeep and not worth a log line of its own.
REPORT_SHIFT_SECONDS = 2.0


def run(command: list[str]) -> tuple[bool, str]:
    """Run a command; return whether it exited 0, and its output on one line."""
    try:
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=COMMAND_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as err:
        return False, str(err)
    return done.returncode == 0, " ".join(done.stdout.decode("ascii", "replace").split())


def configure() -> tuple[bool, str]:
    """Start the time service and give it the server list. Safe to repeat."""
    peers = " ".join(f"{server},{CLIENT_MODE_FLAG}" for server in TIME_SERVERS)
    run(["sc", "config", "w32time", "start=", "auto"])
    # Fails when the service already runs; the w32tm call below reports a real problem.
    run(["net", "start", "w32time"])
    return run(["w32tm", "/config", f"/manualpeerlist:{peers}", "/syncfromflags:MANUAL", "/update"])


def sync() -> tuple[bool, str]:
    output = ""
    for attempt in range(SYNC_ATTEMPTS):
        if attempt:
            time.sleep(RETRY_WAIT_SECONDS)
        ok, output = run(["w32tm", "/resync", "/rediscover"])
        if ok:
            return True, output
    return False, output


def log_line(paths: list[str], message: str) -> None:
    stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # strict=False: start.bat passes both logs, but a hand run may pass fewer.
    for path, tag in zip(paths, ("", "[clock] "), strict=False):
        try:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {tag}{message}\n")
        except OSError:
            pass


def main(argv: list[str]) -> int:
    quiet = QUIET_FLAG in argv[1:]
    logs = [arg for arg in argv[1:] if arg != QUIET_FLAG]
    ok, output = configure()
    if not ok:
        log_line(logs, f"WARN: clock sync: could not set the time servers: {output}")
        return 0
    wall, steady = time.time(), time.monotonic()
    ok, output = sync()
    if not ok:
        log_line(logs, f"WARN: clock sync: no time server answered; clock left as is: {output}")
        return 0
    shift = (time.time() - wall) - (time.monotonic() - steady)
    if abs(shift) > REPORT_SHIFT_SECONDS:
        log_line(logs, f"clock sync: guest clock moved by {shift:+.1f}s")
        return 0
    if not quiet:
        log_line(logs, "clock sync: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
