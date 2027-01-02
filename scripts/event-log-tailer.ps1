# Tail Windows System + Application event logs (Warning/Error/Critical) to
# the shared logs dir so OOM kills, process crashes, BSODs, etc. show up
# alongside the API logs and survive a VM reboot.
#
# Single-instance: if another copy is already running, exit. start.bat
# launches us at every boot, so stale tailers from a previous boot stay
# orphaned only until the next start.bat run, at which point this guard
# stops a second copy from piling on.

$ErrorActionPreference = 'Continue'
$shared = 'C:\Users\Docker\Desktop\Shared'
$logDir = Join-Path $shared 'logs'
$logFile = Join-Path $logDir 'windows-events.log'
$fullLog = Join-Path $logDir 'full.log'
$lockFile = Join-Path $logDir 'event-log-tailer.lock'

if (-not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

# Single-instance check -- if lock exists and that PID is alive, bail.
if (Test-Path $lockFile) {
    $oldPid = Get-Content $lockFile -ErrorAction SilentlyContinue
    if ($oldPid) {
        $proc = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
        if ($proc -and $proc.ProcessName -eq 'powershell') {
            exit 0
        }
    }
}
Set-Content -Path $lockFile -Value $PID -Force

# Resume from the last event written, kept in $cursorFile on the shared volume,
# so the events of a boot that took a long time to reach start.bat (and of the
# boots before it) are not lost. A first run, or a cursor that cannot be read,
# starts 5 minutes back; a cursor older than $maxCatchUpHours is clamped so one
# start never dumps days of history.
$cursorFile = Join-Path $logDir 'event-log-tailer.cursor'
$maxCatchUpHours = 24
$since = (Get-Date).AddMinutes(-5)
if (Test-Path $cursorFile) {
    try {
        $saved = [datetime]::Parse(
            (Get-Content -Path $cursorFile -Raw).Trim(),
            [Globalization.CultureInfo]::InvariantCulture,
            [Globalization.DateTimeStyles]::RoundtripKind
        ).ToLocalTime()
        $floor = (Get-Date).AddHours(-$maxCatchUpHours)
        $since = if ($saved -lt $floor) { $floor } else { $saved }
    } catch {
        Add-Content -Path $logFile -Value (
            "[" + (Get-Date).ToString('s') + "] [tailer] unreadable cursor, starting 5 minutes back: " +
            $_.Exception.Message
        ) -ErrorAction SilentlyContinue
    }
}
$lastWritten = $since

# full.log is written concurrently by start.bat, install.bat, and
# api_runner.bat via cmd's `>>`. Wrap our appends in try/silent-continue
# so a transient lock contention from one of those writers doesn't kill
# the tailer loop -- the canonical copy is in windows-events.log anyway.
function Add-FullLogLine($line) {
    try {
        Add-Content -Path $fullLog -Value $line -ErrorAction Stop
    } catch {
        # Deliberately non-fatal, but NOT silent. Report into $logFile
        # (windows-events.log) rather than $fullLog -- $fullLog is the file
        # that just failed, so retrying it would hit the same lock.
        Add-Content -Path $logFile -Value (
            "[" + (Get-Date).ToString('s') + "] [tailer] full.log append failed: " +
            $_.Exception.Message
        ) -ErrorAction SilentlyContinue
    }
}

$startMsg = "[" + (Get-Date).ToString('s') + "] [tailer] starting (pid=$PID, since=$since)"
Add-Content -Path $logFile -Value $startMsg
Add-FullLogLine ("[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] [winevt] tailer starting (pid=$PID)")

while ($true) {
    $now = Get-Date
    try {
        $events = @(
            Get-WinEvent -FilterHashtable @{
                LogName   = 'System', 'Application'
                StartTime = $since
                Level     = 1, 2, 3   # Critical, Error, Warning
            } -ErrorAction SilentlyContinue |
                Where-Object { $_.TimeCreated -gt $lastWritten } |
                Sort-Object TimeCreated
        )
        foreach ($evt in $events) {
            $ts = $evt.TimeCreated.ToString('s')
            $lvl = $evt.LevelDisplayName
            $log = $evt.LogName
            $prov = $evt.ProviderName
            $id = $evt.Id
            # Collapse multi-line messages onto one line for grep-ability.
            $msg = ($evt.Message -replace '\r?\n', ' ' -replace '\s+', ' ').Trim()
            $detailed = "[$ts] [$log/$lvl] [$prov] $id $msg"
            $condensed = "[$ts] [winevt] [$log/$lvl] [$prov] $id $msg"
            Add-Content -Path $logFile -Value $detailed
            Add-FullLogLine $condensed
            $lastWritten = $evt.TimeCreated
        }
        if ($events.Count -gt 0) {
            Set-Content -Path $cursorFile -Value $lastWritten.ToUniversalTime().ToString('o') -Force
        }
    } catch {
        $errMsg = "[" + (Get-Date).ToString('s') + "] [tailer] poll error: $_"
        Add-Content -Path $logFile -Value $errMsg
        Add-FullLogLine ("[" + (Get-Date).ToString('s') + "] [winevt] tailer poll error: $_")
    }
    $since = $now
    Start-Sleep -Seconds 15
}
