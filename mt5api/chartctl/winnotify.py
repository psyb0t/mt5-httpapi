"""MT5's Tools > Options > Notifications page, set the way a user sets it.

A terminal started with ``/config:<file>`` forgets its push notification
settings on every restart, like the WebRequest list (winoptions.py), and the
startup config has no keys for them. So the API opens the running terminal's
Options dialog, finds the page with the "Enable Push notifications" box, ticks
it, enters the MetaQuotes IDs, sets the "Notifications from the local
terminal" and "Notifications from the trade server" boxes, reads the page
back and presses OK.

The page is found by a button whose text contains "Push", which every
language MT5 ships keeps. Its three checkboxes are told apart by position,
top to bottom (enable, local terminal, trade server), not by their
translated labels; the MetaQuotes ID field is the page's only edit box.
Everything goes through window messages, like winoptions.py.

Windows only.
"""

from __future__ import annotations

import ctypes

from mt5api.chartctl import winoptions as w
from mt5api.chartctl.winoptions import OptionsError

WM_SETTEXT = 0x000C
BS_TYPEMASK = 0x0F
BS_CHECKBOX = 0x02
BS_AUTOCHECKBOX = 0x03
_MARK = "push"
# Enable, "from the local terminal", "from the trade server".
_CHECKBOX_COUNT = 3
_ID_SEPARATOR = ","
_PAGE_WAIT_SECONDS = 1.5
_PAGE_POLL_SECONDS = 0.15

FIELD_ENABLED = "enabled"
FIELD_IDS = "metaquotes_ids"
FIELD_TERMINAL = "terminal"
FIELD_TRADE_SERVER = "trade_server"


def split_ids(text: str) -> list[str]:
    """The MetaQuotes IDs in the dialog's comma-separated field."""
    return [part.strip() for part in text.split(_ID_SEPARATOR) if part.strip()]


def plan_push(current: dict, wanted: dict) -> list[str]:
    """The fields that differ between the page as read and the wanted
    settings, in the order they are set. Empty when nothing needs to change."""
    changes = []
    if not current[FIELD_ENABLED]:
        changes.append(FIELD_ENABLED)
    if split_ids(current[FIELD_IDS]) != list(wanted[FIELD_IDS]):
        changes.append(FIELD_IDS)
    for field in (FIELD_TERMINAL, FIELD_TRADE_SERVER):
        if current[field] != wanted[field]:
            changes.append(field)
    return changes


def _is_checkbox(hwnd) -> bool:
    return w._style(hwnd) & BS_TYPEMASK in (BS_CHECKBOX, BS_AUTOCHECKBOX)


def _top(hwnd) -> int:
    from ctypes import wintypes

    rect = wintypes.RECT()
    w._user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.top


def _find_page(sheet: int) -> tuple[int, list[int], int]:
    """(page, [enable, terminal, trade_server] boxes, ID edit box) of the
    Notifications page, switching pages as needed."""

    def on_current():
        page = w._send(sheet, w.PSM_GETCURRENTPAGEHWND) or sheet
        visible = [c for c in w._children(page) if w._user32.IsWindowVisible(c)]
        buttons = [c for c in visible if w._class(c) == "Button"]
        if not any(_MARK in w._text(b).lower() for b in buttons):
            return None
        boxes = sorted((b for b in buttons if _is_checkbox(b)), key=_top)
        edits = [c for c in visible if w._class(c) == "Edit"]
        if len(boxes) < _CHECKBOX_COUNT or not edits:
            return None
        return page, boxes[:_CHECKBOX_COUNT], edits[0]

    hit = on_current()
    if hit:
        return hit
    tab = w._send(sheet, w.PSM_GETTABCONTROL)
    count = w._send(tab, w.TCM_GETITEMCOUNT) if tab else 0
    for i in range(int(count)):
        w._send(sheet, w.PSM_SETCURSEL, i, 0)
        hit = w._wait(on_current, _PAGE_WAIT_SECONDS, _PAGE_POLL_SECONDS)
        if hit:
            return hit
    raise OptionsError(
        "push_page_not_found",
        "no page of the Options dialog has the push notification settings",
        {"pages": int(count), "controls": w._describe(sheet)},
    )


def _read(boxes: list[int], edit: int) -> dict:
    checked = [w._send(b, w.BM_GETCHECK) == w.BST_CHECKED for b in boxes]
    return {
        FIELD_ENABLED: checked[0],
        FIELD_IDS: w._text(edit),
        FIELD_TERMINAL: checked[1],
        FIELD_TRADE_SERVER: checked[2],
    }


def _set_text(edit: int, text: str) -> None:
    # A single-line edit control sends EN_CHANGE to the page after WM_SETTEXT,
    # so the page sees the change as if typed.
    buf = ctypes.create_unicode_buffer(text)
    w._send(edit, WM_SETTEXT, 0, ctypes.cast(buf, ctypes.c_void_p).value)


def apply_push(pid: int, wanted: dict, *, wait_window: float = 30.0) -> dict:
    """Set the terminal's push notifications to ``wanted`` ({"metaquotes_ids",
    "terminal", "trade_server"}) through its Options dialog.

    Returns {"enabled", "metaquotes_ids", "terminal", "trade_server",
    "changed"}. Raises OptionsError; the dialog is never left open, and OK is
    pressed only when the page reads back as wanted."""
    main = w.wait_main_window(pid, wait_window)
    with w._LOCK:
        sheet = w.open_options(pid, main)
        return _session(sheet, wanted)


def _session(sheet: int, wanted: dict) -> dict:
    ok = False
    try:
        page, boxes, edit = _find_page(sheet)
        before = _read(boxes, edit)
        changes = plan_push(before, wanted)
        if not changes:
            return _result(before, changed=False)
        # The enable box goes first: MT5 greys the other controls out while it
        # is unticked.
        w._set_box(page, boxes[0], True)
        if FIELD_IDS in changes:
            _set_text(edit, _ID_SEPARATOR.join(wanted[FIELD_IDS]))
        w._set_box(page, boxes[1], wanted[FIELD_TERMINAL])
        w._set_box(page, boxes[2], wanted[FIELD_TRADE_SERVER])
        after = _read(boxes, edit)
        if plan_push(after, wanted):
            raise OptionsError(
                "push_not_changed",
                "the Notifications page did not take the change",
                {"read_back": _result(after, changed=False)},
            )
        ok = True
        return _result(after, changed=True)
    finally:
        closed = w._press(sheet, ok)
        if ok and not closed:
            w._press(sheet, False)
            raise OptionsError(
                "options_not_saved", "the Options dialog did not close on OK; nothing was saved"
            )


def _result(page: dict, *, changed: bool) -> dict:
    return {
        FIELD_ENABLED: page[FIELD_ENABLED],
        FIELD_IDS: split_ids(page[FIELD_IDS]),
        FIELD_TERMINAL: page[FIELD_TERMINAL],
        FIELD_TRADE_SERVER: page[FIELD_TRADE_SERVER],
        "changed": changed,
    }
