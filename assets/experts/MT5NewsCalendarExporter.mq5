#ifndef CALENDAR_WATCHER
#property strict
#property description "Exports the MT5 economic calendar to a UTF-8 CSV without trading."
#endif

#define UNBOUNDED 0
const int RANGE_SECONDS = 28 * 86400;
const int MIN_RETRY_RANGE_SECONDS = 86400;
const int CONNECTION_POLL_SECONDS = 2;
const int CONNECTION_ATTEMPTS = 30;
const int SECONDS_PER_MINUTE = 60;
const int MAX_OFFSET_SECONDS = 14 * 3600;
const int MAX_CLOCK_SKEW_SECONDS = 5;
const string EXPORT_DIRECTORY = "NewsCalendar";
const string API_EXPORT_DIRECTORY = "chartctl\\calendar";
const string CSV_HEADER = "value_id,event_id,broker_time,period_broker_time,revision,actual,forecast,previous,revised_previous,country,currency,event_code,name,importance,time_mode,unit,multiplier,source_url\r\n";

input datetime InpFrom = UNBOUNDED; // Broker time, inclusive. Zero starts at the beginning.
input datetime InpTo = UNBOUNDED;   // Broker time, inclusive. Zero includes scheduled releases.
input string InpExportName = "calendar"; // CSV name without extension.
input bool InpApiExport = false; // Set by the API on its disposable chart.

struct ExportStats {
    int written;
    int missingMetadata;
};

int g_connectionAttempts = 0;

bool ValidExportName(const string name) {
    const int maxNameLength = 64;
    int length = StringLen(name);
    if (length == 0 || length > maxNameLength) {
        return false;
    }
    for (int i = 0; i < length; i++) {
        ushort c = StringGetCharacter(name, i);
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
              (c >= '0' && c <= '9') || c == '_' || c == '-')) {
            return false;
        }
    }
    return true;
}

string CsvField(string text) {
    StringReplace(text, "\"", "\"\"");
    return "\"" + text + "\"";
}

string CalendarNumber(const long raw) {
    const long scale = 1000000;
    if (raw == LONG_MIN) {
        return "";
    }
    long magnitude = raw < 0 ? -raw : raw;
    return StringFormat("%s%I64d.%06I64d", raw < 0 ? "-" : "", magnitude / scale, magnitude % scale);
}

bool WriteCsv(const int handle, const string row) {
    ResetLastError();
    uint written = FileWriteString(handle, row);
    int error = GetLastError();
    if (written == 0 || error != 0) {
        PrintFormat("news_calendar write_failed error=%d", error);
        return false;
    }
    return true;
}

bool ReadMetadata(const ulong eventId, string &metadata, ExportStats &stats) {
    MqlCalendarEvent event;
    ResetLastError();
    if (!CalendarEventById(eventId, event)) {
        int error = GetLastError();
        if (error == ERR_CALENDAR_NO_DATA) {
            metadata = ",,,,,,,,";
            stats.missingMetadata++;
            return true;
        }
        PrintFormat("news_calendar event_lookup_failed event_id=%I64u error=%d", eventId, error);
        return false;
    }

    MqlCalendarCountry country;
    ResetLastError();
    bool hasCountry = CalendarCountryById(event.country_id, country);
    int error = GetLastError();
    if (!hasCountry && error != ERR_CALENDAR_NO_DATA) {
        PrintFormat("news_calendar country_lookup_failed country_id=%I64u error=%d", event.country_id, error);
        return false;
    }
    if (!hasCountry) {
        stats.missingMetadata++;
    }

    metadata = StringFormat(
        "%s,%s,%s,%s,%d,%d,%d,%d,%s",
        hasCountry ? CsvField(country.code) : "", hasCountry ? CsvField(country.currency) : "",
        CsvField(event.event_code), CsvField(event.name), (int)event.importance,
        (int)event.time_mode, (int)event.unit, (int)event.multiplier, CsvField(event.source_url)
    );
    return true;
}

bool WriteValue(const int handle, const MqlCalendarValue &value, ExportStats &stats) {
    string metadata;
    if (!ReadMetadata(value.event_id, metadata, stats)) {
        return false;
    }
    string row = StringFormat(
        "%I64u,%I64u,%I64d,%I64d,%d,%s,%s,%s,%s,%s\r\n",
        value.id, value.event_id, (long)value.time, (long)value.period, value.revision,
        CalendarNumber(value.actual_value), CalendarNumber(value.forecast_value),
        CalendarNumber(value.prev_value), CalendarNumber(value.revised_prev_value), metadata
    );
    return WriteCsv(handle, row);
}

bool ExportRange(const int handle, const datetime from, const datetime to, ExportStats &stats) {
    MqlCalendarValue values[];
    // Widen by one second so the explicit filter owns the inclusive bounds.
    datetime queryFrom = from > UNBOUNDED ? from - 1 : UNBOUNDED;
    datetime queryTo = to == UNBOUNDED ? UNBOUNDED : to + 1;
    ResetLastError();
    int count = CalendarValueHistory(values, queryFrom, queryTo);
    int error = GetLastError();
    if (count < 0 || error != 0) {
        if (to != UNBOUNDED && to - from >= MIN_RETRY_RANGE_SECONDS &&
            (error == ERR_CALENDAR_TIMEOUT || error == ERR_CALENDAR_MORE_DATA)) {
            datetime middle = from + (to - from) / 2;
            PrintFormat("news_calendar split_range from=%I64d to=%I64d error=%d", (long)from, (long)to, error);
            return ExportRange(handle, from, middle, stats) && ExportRange(handle, middle + 1, to, stats);
        }
        PrintFormat("news_calendar read_failed from=%I64d to=%I64d error=%d", (long)from, (long)to, error);
        return false;
    }

    for (int i = 0; i < count; i++) {
        datetime time = values[i].time;
        if (time < from || (to != UNBOUNDED && time > to)) {
            continue;
        }
        if (!WriteValue(handle, values[i], stats)) {
            return false;
        }
        stats.written++;
    }
    return true;
}

bool ExportValues(const int handle, const datetime serverNow, ExportStats &stats) {
    datetime from = InpFrom;
    datetime historyEnd = InpTo == UNBOUNDED ? serverNow : InpTo;
    while (from <= historyEnd) {
        if (IsStopped()) {
            return false;
        }
        datetime to = from + RANGE_SECONDS - 1;
        if (to > historyEnd) {
            to = historyEnd;
        }
        if (!ExportRange(handle, from, to, stats)) {
            return false;
        }
        from = to + 1;
    }
    return InpTo != UNBOUNDED || (!IsStopped() && ExportRange(handle, from, UNBOUNDED, stats));
}

bool WriteSnapshotClock(const int handle, const datetime serverNow, const datetime utcNow) {
    long measured = serverNow - utcNow;
    int offset = (int)MathRound((double)measured / SECONDS_PER_MINUTE) * SECONDS_PER_MINUTE;
    if (MathAbs(measured - offset) > MAX_CLOCK_SKEW_SECONDS || MathAbs(offset) > MAX_OFFSET_SECONDS) {
        Print("news_calendar snapshot_clock_unavailable");
        return false;
    }
    return WriteCsv(handle, StringFormat("mt5-calendar-v1,%I64d,%d\r\n", (long)utcNow, offset));
}

void ReportApiFailure() {
    if (!InpApiExport) {
        return;
    }
    string path = API_EXPORT_DIRECTORY + "\\" + InpExportName + ".failed";
    ResetLastError();
    int handle = FileOpen(path, FILE_WRITE | FILE_TXT | FILE_ANSI, 0, CP_UTF8);
    if (handle == INVALID_HANDLE) {
        PrintFormat("news_calendar failure_marker_error error=%d", GetLastError());
        return;
    }
    FileClose(handle);
}

void CloseApiChart() {
    if (InpApiExport && !ChartClose(ChartID())) {
        PrintFormat("news_calendar chart_close_failed error=%d", GetLastError());
    }
}

bool ExportCalendar(const datetime serverNow) {
    string output = (InpApiExport ? API_EXPORT_DIRECTORY : EXPORT_DIRECTORY) + "\\" + InpExportName + ".csv";
    string staging = StringFormat("%s.%I64d.%I64u.tmp", output, ChartID(), GetTickCount64());
    ResetLastError();
    int handle = FileOpen(staging, FILE_WRITE | FILE_TXT | FILE_ANSI, 0, CP_UTF8);
    if (handle == INVALID_HANDLE) {
        PrintFormat("news_calendar open_failed error=%d", GetLastError());
        return false;
    }

    ExportStats stats = {0, 0};
    datetime utcNow = TimeGMT();
    PrintFormat("news_calendar export_started from=%I64d to=%I64d", (long)InpFrom, (long)InpTo);
    bool complete = (!InpApiExport || WriteSnapshotClock(handle, serverNow, utcNow))
        && WriteCsv(handle, CSV_HEADER) && ExportValues(handle, serverNow, stats) && !IsStopped();
    if (InpApiExport && complete) {
        long offsetBefore = serverNow - utcNow;
        long offsetAfter = TimeTradeServer() - TimeGMT();
        if (MathAbs(offsetAfter - offsetBefore) > MAX_CLOCK_SKEW_SECONDS) {
            Print("news_calendar snapshot_clock_changed");
            complete = false;
        }
    }
    ResetLastError();
    FileClose(handle);
    int closeError = GetLastError();
    if (closeError != 0) {
        PrintFormat("news_calendar close_failed error=%d", closeError);
        complete = false;
    }
    if (complete) {
        ResetLastError();
        if (FileMove(staging, 0, output, FILE_REWRITE)) {
            PrintFormat("news_calendar export_complete path=%s rows=%d missing_metadata=%d", output, stats.written, stats.missingMetadata);
            return true;
        }
        PrintFormat("news_calendar publish_failed path=%s error=%d", output, GetLastError());
    }
    ResetLastError();
    if (!FileDelete(staging)) {
        PrintFormat("news_calendar staging_cleanup_failed path=%s error=%d", staging, GetLastError());
    }
    return false;
}

#ifndef CALENDAR_WATCHER
int OnInit() {
    if (MQLInfoInteger(MQL_TESTER)) {
        Print("news_calendar requires a connected chart terminal outside the Strategy Tester");
        return INIT_FAILED;
    }
    if (!ValidExportName(InpExportName) || (InpTo != UNBOUNDED && InpFrom > InpTo)) {
        Print("news_calendar invalid range or export name");
        return INIT_PARAMETERS_INCORRECT;
    }
    g_connectionAttempts = 0;
    ResetLastError();
    if (!EventSetTimer(CONNECTION_POLL_SECONDS)) {
        PrintFormat("news_calendar timer_failed error=%d", GetLastError());
        return INIT_FAILED;
    }
    return INIT_SUCCEEDED;
}

void OnTimer() {
    datetime serverNow = TimeTradeServer();
    if (!TerminalInfoInteger(TERMINAL_CONNECTED) || serverNow <= UNBOUNDED) {
        g_connectionAttempts++;
        if (g_connectionAttempts >= CONNECTION_ATTEMPTS) {
            EventKillTimer();
            Print("news_calendar connection_timeout");
            ReportApiFailure();
            CloseApiChart();
        }
        return;
    }
    EventKillTimer();
    if (!ExportCalendar(serverNow)) {
        ReportApiFailure();
    }
    CloseApiChart();
}

void OnDeinit(const int reason) {
    EventKillTimer();
}
#endif
