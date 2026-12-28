#property strict
#property description "Publishes MT5 economic calendar changes without trading."

#define CALENDAR_WATCHER
#include "MT5NewsCalendarExporter.mq5"

const int SETTINGS_CHECK_SECONDS = 1;
const ulong MILLISECONDS_PER_SECOND = 1000;
const string WATCH_DIR = "chartctl\\calendar-live\\";
const string CHANGE_PREFIX = "changes_";
const string CHANGE_EXT = ".csv";
const string WATCH_MUTEX = "MT5HttpApiCalendarWatcher";

ulong g_cursor = 0;
ulong g_lastPollSeconds = 0;
datetime g_pendingHeartbeat = UNBOUNDED;
bool g_ownsWatch = false;

ulong CursorFromFilename(const string filename) {
    int start = StringLen(CHANGE_PREFIX);
    int end = StringLen(filename) - StringLen(CHANGE_EXT);
    ulong cursor = 0;
    for (int i = start; i < end; i++) {
        ushort c = StringGetCharacter(filename, i);
        if (c < '0' || c > '9') {
            return 0;
        }
        ulong digit = c - '0';
        if (cursor > (ULONG_MAX - digit) / 10) {
            return 0;
        }
        cursor = cursor * 10 + digit;
    }
    return cursor;
}

ulong RestoreCursor() {
    string filename;
    long search = FileFindFirst(WATCH_DIR + CHANGE_PREFIX + "*" + CHANGE_EXT, filename);
    if (search == INVALID_HANDLE) {
        return 0;
    }
    ulong latest = 0;
    do {
        ulong cursor = CursorFromFilename(filename);
        if (cursor > latest) {
            latest = cursor;
        }
    } while (FileFindNext(search, filename));
    FileFindClose(search);
    return latest;
}

long PollIntervalSeconds() {
    int file = FileOpen(WATCH_DIR + "interval.txt", FILE_READ | FILE_ANSI | FILE_TXT | FILE_SHARE_READ);
    if (file == INVALID_HANDLE) {
        return 0;
    }
    long interval = StringToInteger(FileReadString(file));
    FileClose(file);
    return interval;
}

bool PublishWatchFile(const int handle, const string staging, const string output,
                      const bool complete, const bool overwrite) {
    ResetLastError();
    FileClose(handle);
    if (complete && GetLastError() == 0 && !IsStopped()
        && FileMove(staging, 0, output, overwrite ? FILE_REWRITE : 0)) {
        return true;
    }
    PrintFormat("news_calendar watch_publish_failed path=%s error=%d", output, GetLastError());
    if (!FileDelete(staging)) {
        PrintFormat("news_calendar watch_cleanup_failed path=%s error=%d", staging, GetLastError());
    }
    return false;
}

bool PublishChanges(const ulong cursor, const MqlCalendarValue &values[], const int count,
                    const datetime serverNow, const datetime utcNow) {
    string output = WATCH_DIR + CHANGE_PREFIX + StringFormat("%I64u", cursor) + CHANGE_EXT;
    string staging = output + ".tmp";
    int handle = FileOpen(staging, FILE_WRITE | FILE_ANSI | FILE_TXT, 0, CP_UTF8);
    if (handle == INVALID_HANDLE) {
        PrintFormat("news_calendar watch_open_failed error=%d", GetLastError());
        return false;
    }
    ExportStats stats = {0, 0};
    bool complete = WriteSnapshotClock(handle, serverNow, utcNow) && WriteCsv(handle, CSV_HEADER);
    for (int i = 0; complete && i < count; i++) {
        complete = WriteValue(handle, values[i], stats);
    }
    long offsetBefore = serverNow - utcNow;
    long offsetAfter = TimeTradeServer() - TimeGMT();
    complete = complete && MathAbs(offsetAfter - offsetBefore) <= MAX_CLOCK_SKEW_SECONDS;
    return PublishWatchFile(handle, staging, output, complete, false);
}

bool PublishHeartbeat(const datetime utcNow) {
    string output = WATCH_DIR + "heartbeat.txt";
    string staging = output + ".tmp";
    int handle = FileOpen(staging, FILE_WRITE | FILE_ANSI | FILE_TXT, 0, CP_UTF8);
    if (handle == INVALID_HANDLE) {
        PrintFormat("news_calendar heartbeat_open_failed error=%d", GetLastError());
        return false;
    }
    bool complete = WriteCsv(handle, StringFormat("%I64d,%I64u\r\n", (long)utcNow, g_cursor));
    return PublishWatchFile(handle, staging, output, complete, true);
}

int OnInit() {
    if (MQLInfoInteger(MQL_TESTER)) {
        return INIT_FAILED;
    }
    // A terminal can restore more than one chart before the loader reconciles.
    GlobalVariableTemp(WATCH_MUTEX);
    if (!GlobalVariableSetOnCondition(WATCH_MUTEX, 1, 0)) {
        PrintFormat("news_calendar watcher_lock_failed error=%d", GetLastError());
        return INIT_FAILED;
    }
    g_ownsWatch = true;
    g_cursor = RestoreCursor();
    PrintFormat("news_calendar watcher_started restored_cursor=%I64u", g_cursor);
    if (!EventSetTimer(SETTINGS_CHECK_SECONDS)) {
        PrintFormat("news_calendar watcher_timer_failed error=%d", GetLastError());
        return INIT_FAILED;
    }
    return INIT_SUCCEEDED;
}

void OnTimer() {
    if (!TerminalInfoInteger(TERMINAL_CONNECTED)) {
        return;
    }
    long interval = PollIntervalSeconds();
    if (interval <= 0) {
        return;
    }
    // A concurrent reader can briefly block replacement of the heartbeat on Windows.
    if (g_pendingHeartbeat != UNBOUNDED && PublishHeartbeat(g_pendingHeartbeat)) {
        g_pendingHeartbeat = UNBOUNDED;
    }
    ulong nowSeconds = GetTickCount64() / MILLISECONDS_PER_SECOND;
    if (g_lastPollSeconds != 0 && nowSeconds - g_lastPollSeconds < (ulong)interval) {
        return;
    }
    datetime serverNow = TimeTradeServer();
    if (serverNow <= UNBOUNDED) {
        return;
    }
    datetime utcNow = TimeGMT();
    g_lastPollSeconds = nowSeconds;

    ulong next = g_cursor;
    MqlCalendarValue values[];
    ResetLastError();
    int count = CalendarValueLast(next, values);
    int error = GetLastError();
    if (g_cursor == 0 && next == 0 && count == 0 && error == 0) {
        // A newly opened terminal can report a zero change ID until history is loaded.
        MqlCalendarValue initial[];
        ResetLastError();
        int loaded = CalendarValueHistory(initial, serverNow - MIN_RETRY_RANGE_SECONDS, 0);
        int loadError = GetLastError();
        if (loaded < 0 || loadError != 0) {
            PrintFormat("news_calendar watcher_warmup_failed error=%d", loadError);
            return;
        }
        ResetLastError();
        count = CalendarValueLast(next, values);
        error = GetLastError();
        if (next == 0) {
            PrintFormat("news_calendar watcher_warmup_no_cursor rows=%d error=%d", loaded, error);
            return;
        }
    }
    if (count < 0 || error != 0 || next == 0 || next < g_cursor
        || (next == g_cursor && count != 0)) {
        PrintFormat("news_calendar watch_read_failed cursor=%I64u next=%I64u rows=%d error=%d",
                    g_cursor, next, count, error);
        return;
    }
    if (next != g_cursor && !PublishChanges(next, values, count, serverNow, utcNow)) {
        return;
    }
    if (next != g_cursor) {
        PrintFormat("news_calendar watch_published cursor=%I64u rows=%d", next, count);
    }
    g_cursor = next;
    g_pendingHeartbeat = TimeGMT();
    if (PublishHeartbeat(g_pendingHeartbeat)) {
        g_pendingHeartbeat = UNBOUNDED;
    }
}

void OnDeinit(const int reason) {
    EventKillTimer();
    if (g_ownsWatch && !GlobalVariableDel(WATCH_MUTEX)) {
        PrintFormat("news_calendar watcher_unlock_failed error=%d", GetLastError());
    }
}
