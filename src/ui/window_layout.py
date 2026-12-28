"""Shared Tkinter window placement, chrome, modal grab, and scroll helpers."""

from __future__ import annotations

import logging
import ctypes
from ctypes import wintypes
import sys
import tkinter as tk
from typing import Any, Callable, Iterable

LOGGER = logging.getLogger(__name__)

_GA_ROOT = 2
_MONITOR_DEFAULTTONEAREST = 2
_SPI_GETWORKAREA = 0x0030
_SM_CYCAPTION = 4
_SM_CXSIZEFRAME = 32
_SM_CYSIZEFRAME = 33
_SM_CXPADDEDBORDER = 92
_GWL_STYLE = -16
_WS_MAXIMIZEBOX = 0x00010000
_WS_MINIMIZEBOX = 0x00020000
_WS_SYSMENU = 0x00080000
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020

_SELF_SCROLLING_CLASSES = frozenset({"Text", "Treeview", "Listbox", "Combobox", "TCombobox"})


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _win32_user32() -> Any | None:
    if sys.platform != "win32":
        return None
    user32 = ctypes.windll.user32
    long_ptr = ctypes.c_ssize_t

    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetParent.argtypes = [wintypes.HWND]
    user32.GetParent.restype = wintypes.HWND
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.SystemParametersInfoW.argtypes = [
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    user32.SystemParametersInfoW.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    if hasattr(user32, "GetWindowLongPtrW") and hasattr(user32, "SetWindowLongPtrW"):
        user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongPtrW.restype = long_ptr
        user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, long_ptr]
        user32.SetWindowLongPtrW.restype = long_ptr
    else:
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = wintypes.LONG
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
        user32.SetWindowLongW.restype = wintypes.LONG
    return user32


def resolve_outer_hwnd(window: Any) -> int:
    """Resolve the current Win32 top-level wrapper HWND without caching."""
    user32 = _win32_user32()
    winfo_id = getattr(window, "winfo_id", None)
    if user32 is None or not callable(winfo_id):
        return 0
    try:
        raw_hwnd = int(winfo_id())
    except Exception:
        return 0
    if not raw_hwnd:
        return 0
    try:
        root_hwnd = int(user32.GetAncestor(raw_hwnd, _GA_ROOT) or 0)
        if root_hwnd:
            return root_hwnd
        parent_hwnd = int(user32.GetParent(raw_hwnd) or 0)
        if parent_hwnd:
            return parent_hwnd
    except Exception:
        return raw_hwnd
    return raw_hwnd


def get_window_frame_chrome() -> tuple[int, int]:
    """Return estimated outer window frame (width, height) overhead beyond client area."""
    user32 = _win32_user32()
    if user32 is None:
        return (16, 39)
    try:
        padded = int(user32.GetSystemMetrics(_SM_CXPADDEDBORDER) or 0)
        border_x = int(user32.GetSystemMetrics(_SM_CXSIZEFRAME) or 4) + padded
        border_y = int(user32.GetSystemMetrics(_SM_CYSIZEFRAME) or 4) + padded
        caption_y = int(user32.GetSystemMetrics(_SM_CYCAPTION) or 23)
        chrome_w = max(16, min(64, border_x * 2))
        chrome_h = max(38, min(96, caption_y + border_y * 2))
        return (chrome_w, chrome_h)
    except Exception:
        return (16, 39)


def get_monitor_work_area(widget: Any = None) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of the active monitor work area excluding taskbar."""
    user32 = _win32_user32()
    if user32 is not None:
        try:
            hwnd = resolve_outer_hwnd(widget) if widget is not None else 0
            monitor = user32.MonitorFromWindow(hwnd, _MONITOR_DEFAULTTONEAREST)
            if monitor:
                info = _MONITORINFO()
                info.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                    work = info.rcWork
                    if work.right > work.left and work.bottom > work.top:
                        return (int(work.left), int(work.top), int(work.right), int(work.bottom))
        except Exception:
            LOGGER.debug("Ignored error in get_monitor_work_area", exc_info=True)
        try:
            rect = _RECT()
            if user32.SystemParametersInfoW(_SPI_GETWORKAREA, 0, ctypes.byref(rect), 0):
                if rect.right > rect.left and rect.bottom > rect.top:
                    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            LOGGER.debug("Ignored error in get_monitor_work_area", exc_info=True)

    screen_w = 1280
    screen_h = 720
    sw_fn = getattr(widget, "winfo_screenwidth", None)
    sh_fn = getattr(widget, "winfo_screenheight", None)
    try:
        if callable(sw_fn):
            screen_w = max(320, int(sw_fn()))
        if callable(sh_fn):
            screen_h = max(240, int(sh_fn()))
    except Exception:
        LOGGER.debug("Ignored error in get_monitor_work_area", exc_info=True)
    usable_h = screen_h - 48 if screen_h > 240 else screen_h
    return (0, 0, screen_w, usable_h)


def compute_clamped_geometry(
    preferred_width: int,
    preferred_height: int,
    work_area: tuple[int, int, int, int],
    *,
    min_width: int | None = None,
    min_height: int | None = None,
    anchor_rect: tuple[int, int, int, int] | None = None,
    chrome_width: int = 16,
    chrome_height: int = 39,
    margin: int = 8,
) -> tuple[int, int, int, int, int | None, int | None]:
    """Clamp client size and center outer window frame inside work_area (negative coords safe)."""
    left, top, right, bottom = (int(v) for v in work_area)
    work_w = max(240, right - left)
    work_h = max(200, bottom - top)
    avail_w = max(240, work_w - chrome_width - margin * 2)
    avail_h = max(200, work_h - chrome_height - margin * 2)

    width = max(240, min(int(preferred_width), avail_w))
    height = max(200, min(int(preferred_height), avail_h))
    eff_min_w = min(int(min_width), width) if min_width is not None else None
    eff_min_h = min(int(min_height), height) if min_height is not None else None

    outer_w = width + chrome_width
    outer_h = height + chrome_height
    if anchor_rect is not None and anchor_rect[2] > 1 and anchor_rect[3] > 1:
        ax, ay, aw, ah = anchor_rect
        x = ax + (aw - outer_w) // 2
        y = ay + (ah - outer_h) // 2
    else:
        x = left + (work_w - outer_w) // 2
        y = top + (work_h - outer_h) // 2

    min_x = left + margin if work_w >= outer_w + margin * 2 else left
    max_x = max(min_x, right - margin - outer_w)
    min_y = top + margin if work_h >= outer_h + margin * 2 else top
    max_y = max(min_y, bottom - margin - outer_h)
    x = max(min_x, min(x, max_x))
    y = max(min_y, min(y, max_y))
    return (width, height, x, y, eff_min_w, eff_min_h)


def _mapped_anchor_rect(widget: Any) -> tuple[int, int, int, int] | None:
    if widget is None or not isinstance(widget, tk.Misc):
        return None
    try:
        if not widget.winfo_exists() or not widget.winfo_ismapped():
            return None
        width = int(widget.winfo_width())
        height = int(widget.winfo_height())
        if width <= 1 or height <= 1:
            return None
        return (int(widget.winfo_rootx()), int(widget.winfo_rooty()), width, height)
    except Exception:
        return None


def place_window_in_work_area(
    window: Any,
    preferred_width: int | None = None,
    preferred_height: int | None = None,
    *,
    parent: Any = None,
    min_width: int | None = None,
    min_height: int | None = None,
    fit_content: bool = False,
    margin: int = 8,
) -> tuple[int, int, int, int] | None:
    """Size, set clamped minsize, and center a Tk window within its monitor work area."""
    geometry_fn = getattr(window, "geometry", None)
    if not callable(geometry_fn):
        return None

    req_w = int(preferred_width or 640)
    req_h = int(preferred_height or 420)
    if (fit_content or preferred_width is None or preferred_height is None) and isinstance(window, tk.Misc):
        try:
            window.update_idletasks()
            measured_w = int(window.winfo_reqwidth())
            measured_h = int(window.winfo_reqheight())
            req_w = max(int(preferred_width or 0), measured_w) if fit_content else int(preferred_width or measured_w)
            req_h = max(int(preferred_height or 0), measured_h) if fit_content else int(preferred_height or measured_h)
        except Exception:
            LOGGER.debug("Ignored error in place_window_in_work_area", exc_info=True)

    anchor_widget = parent if _mapped_anchor_rect(parent) is not None else (parent if parent is not None else window)
    work_area = get_monitor_work_area(anchor_widget)
    chrome_w, chrome_h = get_window_frame_chrome()
    width, height, x, y, eff_min_w, eff_min_h = compute_clamped_geometry(
        req_w,
        req_h,
        work_area,
        min_width=min_width,
        min_height=min_height,
        anchor_rect=_mapped_anchor_rect(parent),
        chrome_width=chrome_w,
        chrome_height=chrome_h,
        margin=margin,
    )
    minsize_fn = getattr(window, "minsize", None)
    if callable(minsize_fn) and eff_min_w is not None and eff_min_h is not None:
        try:
            minsize_fn(eff_min_w, eff_min_h)
        except Exception:
            LOGGER.debug("Ignored error in place_window_in_work_area", exc_info=True)
    try:
        # Use explicit "+{x}+{y}" so negative coordinates encode as "+-100+-50" in Tk.
        geometry_fn(f"{width}x{height}+{x}+{y}")
    except Exception:
        return None
    return (width, height, x, y)


def apply_window_minmax_buttons(window: Any) -> bool:
    """Ensure Win32 minimize and maximize caption buttons remain enabled on transient Toplevels."""
    user32 = _win32_user32()
    if user32 is None:
        return False
    exists_fn = getattr(window, "winfo_exists", None)
    try:
        if callable(exists_fn) and not exists_fn():
            return False
    except Exception:
        return False
    hwnd = resolve_outer_hwnd(window)
    if not hwnd:
        return False
    try:
        if hasattr(user32, "GetWindowLongPtrW") and hasattr(user32, "SetWindowLongPtrW"):
            get_long = user32.GetWindowLongPtrW
            set_long = user32.SetWindowLongPtrW
        else:
            get_long = user32.GetWindowLongW
            set_long = user32.SetWindowLongW
        style = int(get_long(hwnd, _GWL_STYLE))
        if style == 0:
            return False
        desired = style | _WS_MAXIMIZEBOX | _WS_MINIMIZEBOX | _WS_SYSMENU
        if desired != style:
            set_long(hwnd, _GWL_STYLE, desired)
            user32.SetWindowPos(
                hwnd,
                0,
                0,
                0,
                0,
                0,
                _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE | _SWP_FRAMECHANGED,
            )
        return True
    except Exception:
        return False


def enable_window_minmax_buttons(window: Any) -> None:
    """Restore minimize/maximize titlebar buttons now, on idle, and on future <Map> events."""
    if not callable(getattr(window, "winfo_id", None)):
        return
    apply_window_minmax_buttons(window)
    after_idle = getattr(window, "after_idle", None)
    if callable(after_idle):
        try:
            after_idle(lambda: apply_window_minmax_buttons(window))
        except Exception:
            LOGGER.debug("Ignored error in enable_window_minmax_buttons", exc_info=True)
    if getattr(window, "_mp_minmax_hooked", False):
        return
    bind_fn = getattr(window, "bind", None)
    if not callable(bind_fn):
        return

    def _on_map(event: Any) -> None:
        if getattr(event, "widget", None) is not window:
            return
        apply_window_minmax_buttons(window)
        if callable(after_idle):
            try:
                after_idle(lambda: apply_window_minmax_buttons(window))
            except Exception:
                LOGGER.debug("Ignored error in _on_map", exc_info=True)

    try:
        bind_fn("<Map>", _on_map, add="+")
        setattr(window, "_mp_minmax_hooked", True)
    except Exception:
        LOGGER.debug("Ignored error in enable_window_minmax_buttons", exc_info=True)


def transfer_modal_grab(window: Any, *, force: bool = False) -> Callable[[], None]:
    """Transfer any active Tk grab to window (or force grab) and restore the prior owner on close."""
    def _restore() -> None:
        prev = getattr(window, "_mp_prev_grab", None)
        try:
            setattr(window, "_mp_prev_grab", None)
        except Exception:
            LOGGER.debug("Ignored error in _restore", exc_info=True)
        try:
            if callable(getattr(window, "winfo_exists", None)) and window.winfo_exists():
                if window.grab_current() is window:
                    window.grab_release()
        except Exception:
            LOGGER.debug("Ignored error in _restore", exc_info=True)
        if prev is not None and prev is not window:
            def _reacquire_prev(target: Any = prev) -> None:
                try:
                    if not target.winfo_exists():
                        return
                    if target.grab_current() in (None, window):
                        target.grab_set()
                        target.lift()
                except Exception:
                    LOGGER.debug("Ignored error in _reacquire_prev", exc_info=True)

            try:
                if prev.winfo_exists():
                    prev.grab_set()
                    prev.lift()
            except Exception:
                try:
                    if prev.winfo_exists():
                        prev.after_idle(_reacquire_prev)
                except Exception:
                    LOGGER.debug("Ignored error in _restore", exc_info=True)

    if not isinstance(window, tk.Misc):
        return _restore

    try:
        current = window.grab_current()
    except Exception:
        current = None
    if current is not None and current is not window:
        window._mp_prev_grab = current  # type: ignore[attr-defined]

    should_grab = force or (current is not None and current is not window)
    if should_grab:
        def _acquire() -> None:
            try:
                if not window.winfo_exists():
                    return
                active = window.grab_current()
                prev_owner = getattr(window, "_mp_prev_grab", None)
                if active is None or active is prev_owner:
                    window.grab_set()
            except tk.TclError:
                pass

        try:
            window.grab_set()
        except tk.TclError:
            try:
                window.after_idle(_acquire)
            except Exception:
                LOGGER.debug("Ignored error in transfer_modal_grab", exc_info=True)

    if not getattr(window, "_mp_grab_restore_hooked", False):
        def _on_destroy(event: Any) -> None:
            if getattr(event, "widget", None) is window:
                _restore()

        try:
            window.bind("<Destroy>", _on_destroy, add="+")
            window._mp_grab_restore_hooked = True  # type: ignore[attr-defined]
        except Exception:
            LOGGER.debug("Ignored error in transfer_modal_grab", exc_info=True)

    return _restore


def normalize_mousewheel_units(delta: int | float) -> int:
    """Convert Windows MouseWheel delta (including precision touchpads) to scroll units."""
    if not delta:
        return 0
    units = int(-delta / 120)
    if units == 0:
        return -1 if delta > 0 else 1
    return units


def _has_self_scrolling_ancestor(widget: Any, stop_at: Any) -> bool:
    current = widget
    while current is not None:
        wclass_fn = getattr(current, "winfo_class", None)
        if not callable(wclass_fn):
            return False
        try:
            if wclass_fn() in _SELF_SCROLLING_CLASSES:
                return True
        except Exception:
            return False
        if current is stop_at:
            break
        current = getattr(current, "master", None)
    return False


def bind_mousewheel_to_canvas(
    toplevel: Any,
    canvas: Any,
    *,
    should_scroll: Callable[[], bool] | None = None,
) -> Callable[[Any], None] | None:
    """Bind per-toplevel vertical wheel scrolling to canvas without touching global bind_all."""
    if not isinstance(toplevel, tk.Misc) or not isinstance(canvas, tk.Misc):
        return None

    def _on_mousewheel(event: Any) -> None:
        try:
            if not canvas.winfo_exists():
                return
            if should_scroll is not None and not should_scroll():
                return
            if _has_self_scrolling_ancestor(getattr(event, "widget", None), toplevel):
                return
            first, last = canvas.yview()
            if first <= 0.0 and last >= 1.0:
                return
            units = normalize_mousewheel_units(getattr(event, "delta", 0))
            if units:
                canvas.yview_scroll(units, "units")
        except Exception:
            LOGGER.debug("Ignored error in _on_mousewheel", exc_info=True)

    toplevel.bind("<MouseWheel>", _on_mousewheel, add="+")
    return _on_mousewheel


def bind_dynamic_wraplength(
    container: Any,
    labels: Iterable[Any],
    *,
    padding: int = 24,
    min_wrap: int = 180,
    extra_padding_fn: Callable[[], int] | None = None,
) -> Callable[[], None]:
    """Update label wraplength values as container width changes and return a manual refresh hook."""
    if not isinstance(container, tk.Misc):
        return lambda: None
    targets = list(labels)

    def _apply(width: int) -> None:
        if width <= 1:
            return
        extra = 0
        if extra_padding_fn is not None:
            try:
                extra = max(0, int(extra_padding_fn()))
            except Exception:
                extra = 0
        wrap = max(min_wrap, int(width) - padding - extra)
        for label in targets:
            try:
                if not label.winfo_exists():
                    continue
                current = int(float(label.cget("wraplength") or 0))
                if abs(current - wrap) >= 2:
                    label.configure(wraplength=wrap)
            except Exception:
                LOGGER.debug("Ignored error in _apply", exc_info=True)

    def _refresh() -> None:
        try:
            if container.winfo_exists():
                _apply(int(container.winfo_width()))
        except Exception:
            LOGGER.debug("Ignored error in _refresh", exc_info=True)

    def _on_configure(event: Any) -> None:
        if getattr(event, "widget", None) is container:
            _apply(int(getattr(event, "width", 0)))

    container.bind("<Configure>", _on_configure, add="+")
    return _refresh


def attach_tooltip(
    widget: Any,
    text_source: str | Callable[[], str],
    *,
    delay_ms: int = 350,
    wraplength: int = 420,
) -> None:
    """Attach a lightweight hover tooltip to a Tk widget without altering focus or grab."""
    state: dict[str, Any] = {"after_id": None, "tip": None}

    def _hide(_event: Any = None) -> None:
        after_id = state.pop("after_id", None)
        if after_id is not None:
            try:
                widget.after_cancel(after_id)
            except Exception:
                LOGGER.debug("Ignored error in _hide", exc_info=True)
        tip = state.pop("tip", None)
        if tip is not None:
            try:
                tip.destroy()
            except Exception:
                LOGGER.debug("Ignored error in _hide", exc_info=True)

    def _show() -> None:
        state["after_id"] = None
        try:
            if not widget.winfo_exists():
                return
            text = str(text_source() if callable(text_source) else text_source or "").strip()
            if not text:
                return
            tip = tk.Toplevel(widget)
            tip.wm_overrideredirect(True)
            tip.attributes("-topmost", True)
            label = tk.Label(
                tip,
                text=text,
                justify="left",
                wraplength=wraplength,
                bg="#0f172a",
                fg="#f8fafc",
                font=("Segoe UI", 8),
                padx=8,
                pady=5,
                relief="solid",
                bd=1,
            )
            label.pack()
            x = widget.winfo_rootx() + 12
            y = widget.winfo_rooty() + widget.winfo_height() + 6
            tip.wm_geometry(f"+{x}+{y}")
            state["tip"] = tip
        except Exception:
            _hide()

    def _schedule(_event: Any = None) -> None:
        _hide()
        try:
            state["after_id"] = widget.after(delay_ms, _show)
        except Exception:
            LOGGER.debug("Ignored error in _schedule", exc_info=True)

    try:
        widget.bind("<Enter>", _schedule, add="+")
        widget.bind("<Leave>", _hide, add="+")
        widget.bind("<ButtonPress>", _hide, add="+")
        widget.bind("<Destroy>", _hide, add="+")
    except Exception:
        LOGGER.debug("Ignored error in attach_tooltip", exc_info=True)
