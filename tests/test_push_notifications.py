"""Push notifications: the config.yaml rule, the Notifications page driver and
the re-apply that sets the page after every terminal start."""

import pytest

from mt5api import config
from mt5api.chartctl import notifications_apply as na
from mt5api.chartctl import terminal_pid, winnotify
from mt5api.chartctl import winoptions as w
from mt5api.chartctl.winoptions import OptionsError

ID_A = "ABCD1234"
ID_B = "EF567890"


def _push(ids, **fields):
    return {"push": {"metaquotes_ids": ids, **fields}}


def _setting(ids, terminal=True, trade_server=True):
    return {"metaquotes_ids": ids, "terminal": terminal, "trade_server": trade_server}


# --- config.yaml rule ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "global_raw, terminal_entry, expected",
    [
        pytest.param(None, {}, None, id="unset"),
        pytest.param(_push([ID_A]), {}, _setting([ID_A]), id="global-applies-to-every-terminal"),
        pytest.param(
            _push([ID_A], trade_server=False),
            {},
            _setting([ID_A], trade_server=False),
            id="global-source-off",
        ),
        pytest.param(_push([ID_A]), {"notifications": False}, None, id="terminal-turns-all-off"),
        pytest.param(
            _push([ID_A]), {"notifications": {"push": False}}, None, id="terminal-turns-push-off"
        ),
        pytest.param(
            _push([ID_A], trade_server=False),
            {"notifications": _push([ID_B])},
            _setting([ID_B], trade_server=False),
            id="terminal-overrides-only-the-keys-it-names",
        ),
        pytest.param(
            None,
            {"notifications": _push([ID_B], terminal=False)},
            _setting([ID_B], terminal=False),
            id="terminal-only",
        ),
        pytest.param(
            {"push": {"metaquotes_ids": f"{ID_A}, {ID_B}"}},
            {},
            _setting([ID_A, ID_B]),
            id="comma-separated-string",
        ),
        pytest.param(_push([ID_A, ID_A]), {}, _setting([ID_A]), id="duplicate-dropped"),
        pytest.param(False, {}, None, id="global-false"),
        pytest.param({"email": {}}, {}, None, id="other-channel-only"),
    ],
)
def test_push_setting_follows_global_and_terminal_blocks(global_raw, terminal_entry, expected):
    setting, _warnings = config.push_notifications_setting(global_raw, terminal_entry)
    assert setting == expected


def test_push_keeps_at_most_four_ids_and_warns():
    ids = ["AAAA1111", "BBBB2222", "CCCC3333", "DDDD4444", "EEEE5555"]
    setting, warnings = config.push_notifications_setting(_push(ids), {})
    assert setting["metaquotes_ids"] == ids[:4]
    assert any("at most 4" in w_ for w_ in warnings)


@pytest.mark.parametrize(
    "ids",
    [
        pytest.param([], id="empty"),
        pytest.param(["no spaces"], id="space"),
        pytest.param(["AB1"], id="too-short"),
        pytest.param(["A" * 33], id="too-long"),
        pytest.param([{"id": ID_A}], id="mapping"),
        pytest.param("", id="empty-string"),
        pytest.param(12, id="number-not-list"),
    ],
)
def test_push_without_a_valid_id_stays_off_with_a_warning(ids):
    setting, warnings = config.push_notifications_setting(_push(ids), {})
    assert setting is None
    assert warnings


def test_a_non_bool_source_falls_back_to_on_with_a_warning():
    setting, warnings = config.push_notifications_setting(_push([ID_A], terminal="yes"), {})
    assert setting["terminal"] is True
    assert any("not true or false" in w_ for w_ in warnings)


def test_a_bad_valid_id_mix_keeps_the_valid_ones():
    setting, warnings = config.push_notifications_setting(_push(["bad id", ID_A]), {})
    assert setting["metaquotes_ids"] == [ID_A]
    assert len(warnings) == 1


# --- the Notifications page driver ---------------------------------------------------------


@pytest.mark.parametrize(
    "current, wanted, expected",
    [
        pytest.param(
            {"enabled": False, "metaquotes_ids": "", "terminal": False, "trade_server": False},
            _setting([ID_A]),
            ["enabled", "metaquotes_ids", "terminal", "trade_server"],
            id="fresh-terminal",
        ),
        pytest.param(
            {"enabled": True, "metaquotes_ids": ID_A, "terminal": True, "trade_server": True},
            _setting([ID_A]),
            [],
            id="already-set",
        ),
        pytest.param(
            {
                "enabled": True,
                "metaquotes_ids": f" {ID_A} ,{ID_B}",
                "terminal": True,
                "trade_server": False,
            },
            _setting([ID_A, ID_B], trade_server=False),
            [],
            id="spaces-in-field-ignored",
        ),
        pytest.param(
            {"enabled": True, "metaquotes_ids": f"{ID_B},{ID_A}", "terminal": True,
             "trade_server": True},
            _setting([ID_A, ID_B]),
            ["metaquotes_ids"],
            id="order-matters",
        ),
        pytest.param(
            {"enabled": True, "metaquotes_ids": ID_A, "terminal": True, "trade_server": True},
            _setting([ID_A], terminal=False),
            ["terminal"],
            id="one-source-off",
        ),
    ],
)
def test_plan_push_lists_only_what_differs(current, wanted, expected):
    assert winnotify.plan_push(current, wanted) == expected


class FakePage:
    """The Notifications page's four controls behind the Win32 helpers:
    enable, local terminal and trade server boxes (ids 1 to 3), the ID edit
    box (id 4), and whether OK or Cancel closed the dialog."""

    def __init__(self, *, takes_text=True, closes_on_ok=True):
        self.checked = {1: False, 2: False, 3: False}
        self.text = ""
        self.takes_text = takes_text
        self.closes_on_ok = closes_on_ok
        self.pressed = []

    def send(self, hwnd, msg, wparam=0, lparam=0, timeout_ms=0):
        if msg == w.BM_GETCHECK:
            return w.BST_CHECKED if self.checked[hwnd] else w.BST_UNCHECKED
        if msg == winnotify.WM_SETTEXT:
            import ctypes

            if self.takes_text:
                self.text = ctypes.wstring_at(lparam)
            return 1
        return 0

    def set_box(self, page, box, checked):
        if box != 1 and not self.checked[1]:
            return  # MT5 greys the source boxes out while push is off
        self.checked[box] = checked

    def press(self, sheet, ok):
        self.pressed.append("ok" if ok else "cancel")
        return self.closes_on_ok or not ok


@pytest.fixture
def page(monkeypatch):
    fake = FakePage()
    monkeypatch.setattr(winnotify, "_find_page", lambda sheet: (99, [1, 2, 3], 4))
    monkeypatch.setattr(w, "_send", fake.send)
    monkeypatch.setattr(w, "_text", lambda hwnd: fake.text)
    monkeypatch.setattr(w, "_set_box", fake.set_box)
    monkeypatch.setattr(w, "_press", fake.press)
    return fake


def test_a_fresh_page_is_filled_in_and_saved_with_ok(page):
    result = winnotify._session(7, _setting([ID_A, ID_B], trade_server=False))
    assert result == {
        "enabled": True,
        "metaquotes_ids": [ID_A, ID_B],
        "terminal": True,
        "trade_server": False,
        "changed": True,
    }
    assert page.text == f"{ID_A},{ID_B}"
    assert page.pressed == ["ok"]


def test_a_page_already_set_is_left_alone_and_cancelled(page):
    page.checked = {1: True, 2: True, 3: True}
    page.text = ID_A
    result = winnotify._session(7, _setting([ID_A]))
    assert result["changed"] is False
    assert page.pressed == ["cancel"]


def test_a_page_that_does_not_take_the_ids_is_cancelled(page):
    page.takes_text = False
    with pytest.raises(OptionsError) as err:
        winnotify._session(7, _setting([ID_A]))
    assert err.value.code == "push_not_changed"
    assert page.pressed == ["cancel"]


def test_a_dialog_that_stays_open_on_ok_is_cancelled_and_reported(page):
    page.closes_on_ok = False
    with pytest.raises(OptionsError) as err:
        winnotify._session(7, _setting([ID_A]))
    assert err.value.code == "options_not_saved"
    assert page.pressed == ["ok", "cancel"]


def test_a_missing_page_still_closes_the_dialog(page, monkeypatch):
    def missing(sheet):
        raise OptionsError("push_page_not_found", "no page")

    monkeypatch.setattr(winnotify, "_find_page", missing)
    with pytest.raises(OptionsError):
        winnotify._session(7, _setting([ID_A]))
    assert page.pressed == ["cancel"]


# --- re-apply ------------------------------------------------------------------------------


@pytest.fixture
def driver(monkeypatch):
    calls = {"pids": [], "raise": None}

    def fake_apply_push(pid, wanted, *, wait_window=30.0):
        calls["pids"].append(pid)
        if calls["raise"] is not None:
            raise calls["raise"]
        return {**wanted, "enabled": True, "changed": True}

    monkeypatch.setattr(config, "PUSH_NOTIFICATIONS", _setting([ID_A]))
    monkeypatch.setattr(na, "_applied_generation", None)
    monkeypatch.setattr(na.wa, "backtest_running", lambda: False)
    monkeypatch.setattr(terminal_pid, "find_terminal", lambda *_a: (4242, 1.0))
    monkeypatch.setattr(winnotify, "apply_push", fake_apply_push)
    return calls


def test_apply_sets_push_and_records_the_terminal_process(driver):
    assert na.is_stale((4242, 1.0)) is True
    status, detail = na.apply_now("api start")
    assert status == "OK" and detail["changed"] is True
    assert driver["pids"] == [4242]
    assert na.is_stale((4242, 1.0)) is False
    assert na.is_stale((5151, 2.0)) is True


def test_apply_does_nothing_when_push_is_off(driver, monkeypatch):
    monkeypatch.setattr(config, "PUSH_NOTIFICATIONS", None)
    assert na.apply_now("api start") == ("OK", {"changed": False})
    assert driver["pids"] == []
    assert na.is_stale((4242, 1.0)) is False


def test_a_failed_apply_reports_its_code_and_stays_stale(driver):
    driver["raise"] = OptionsError("terminal_busy", "a dialog is open")
    status, detail = na.apply_now("terminal restart")
    assert status == "FAIL:terminal_busy"
    assert detail["error"] == "a dialog is open"
    assert na.is_stale((4242, 1.0)) is True


def test_apply_waits_for_a_running_backtest(driver, monkeypatch):
    monkeypatch.setattr(na.wa, "backtest_running", lambda: True)
    status, _detail = na.apply_now("api start")
    assert status == "FAIL:backtest_running"
    assert driver["pids"] == []


def test_an_unexpected_error_answers_without_its_message(driver):
    driver["raise"] = RuntimeError("C:\\secret\\path")
    status, detail = na.apply_now("api start")
    assert status == "FAIL:internal_error"
    assert "secret" not in detail["error"]


def test_the_background_reapply_retries_until_it_works(driver, monkeypatch):
    monkeypatch.setattr(na.time, "sleep", lambda _s: None)
    outcomes = iter([OptionsError("terminal_busy", "busy"), None])

    def flaky(pid, wanted, *, wait_window=30.0):
        driver["pids"].append(pid)
        err = next(outcomes)
        if err is not None:
            raise err
        return {**wanted, "enabled": True, "changed": True}

    monkeypatch.setattr(winnotify, "apply_push", flaky)
    na._once(0, "api start")
    assert driver["pids"] == [4242, 4242]
    assert na.is_stale((4242, 1.0)) is False


def test_the_background_reapply_gives_up_after_three_attempts(driver, monkeypatch):
    monkeypatch.setattr(na.time, "sleep", lambda _s: None)
    driver["raise"] = OptionsError("terminal_busy", "busy")
    na._once(0, "api start")
    assert len(driver["pids"]) == 3


def test_reapply_is_a_no_op_off_windows_or_without_push(driver, monkeypatch):
    started = []
    monkeypatch.setattr(na.threading, "Thread", lambda **kw: started.append(kw))
    monkeypatch.setattr(na, "available", lambda: False)
    na.reapply_in_background(0, "api start")
    monkeypatch.setattr(na, "available", lambda: True)
    monkeypatch.setattr(config, "PUSH_NOTIFICATIONS", None)
    na.reapply_in_background(0, "api start")
    assert started == []
