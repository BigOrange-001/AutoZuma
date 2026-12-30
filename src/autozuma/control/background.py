"""Window-only adapter. Never activates a window, moves a cursor or sends global input."""

from __future__ import annotations

import time
import weakref
from pathlib import Path
from threading import Event, local

import numpy as np

from autozuma.core.models import Point


class _ClientBuffer:
    """Reuse one top-down DIB per capturing thread, never a borrowed window DC."""

    def __init__(self, src: int) -> None:
        import ctypes as c
        import struct

        import win32gui as g

        dll = c.WinDLL("gdi32", use_last_error=True)
        create = dll.CreateDIBSection
        create.argtypes = (
            c.c_void_p,
            c.c_void_p,
            c.c_uint,
            c.POINTER(c.c_void_p),
            c.c_void_p,
            c.c_uint,
        )
        create.restype = c.c_void_p
        self._flush = dll.GdiFlush
        info = struct.pack("<IiiHH6I", 40, 640, -480, 1, 32, 0, 0, 0, 0, 0, 0)
        address = c.c_void_p()
        self.dc = g.CreateCompatibleDC(src)
        bitmap = create(src, info, 0, c.byref(address), None, 0)
        if not bitmap:
            error = c.get_last_error()
            g.DeleteDC(self.dc)
            raise c.WinError(error)
        try:
            old = g.SelectObject(self.dc, bitmap)
        except Exception:
            g.DeleteObject(bitmap)
            g.DeleteDC(self.dc)
            raise
        weakref.finalize(self, _ClientBuffer._release, self.dc, old, bitmap)
        buf = (c.c_ubyte * (480 * 640 * 4)).from_address(address.value)
        self.bgra = np.ctypeslib.as_array(buf).reshape(480, 640, 4)

    @staticmethod
    def _release(dc: int, old: int, bitmap: int) -> None:
        import win32gui as g

        try:
            g.SelectObject(dc, old)
        finally:
            g.DeleteDC(dc)
            g.DeleteObject(bitmap)

    def copy(self, src: int) -> np.ndarray:
        import cv2
        import win32gui as g

        g.BitBlt(self.dc, 0, 0, 640, 480, src, 0, 0, 0xCC0020)
        if not self._flush():
            raise OSError("GDI did not finish copying the game client")
        # The next capture overwrites the DIB, so return a separate BGR frame.
        return cv2.cvtColor(self.bgra, cv2.COLOR_BGRA2BGR)


class BackgroundWindow:
    """Bind to one verified game process and its unscaled client area."""

    def __init__(self, hwnd: int, cancelled: Event | None = None) -> None:
        import win32api
        import win32gui
        import win32process

        self.hwnd = int(hwnd)
        self._cancelled = cancelled
        self._thread = local()
        self.last_ui_press: float | None = None
        self.ui_timeouts = 0
        self._gui = win32gui
        self._pid = win32process.GetWindowThreadProcessId(self.hwnd)[1]
        proc = win32api.OpenProcess(0x0410, False, self._pid)
        try:
            name = Path(win32process.GetModuleFileNameEx(proc, 0)).name.lower()
        finally:
            proc.Close()
        if name not in {"zuma.exe", "popcapgame1.exe", "zumadeluxe.exe"}:
            raise RuntimeError(f"Unexpected Zuma process: {name}")
        self._check()

    def _check(self) -> None:
        import win32process

        g = self._gui
        h = self.hwnd
        if self._cancelled is not None and self._cancelled.is_set():
            raise InterruptedError("AutoZuma is safe")
        if not (
            g.IsWindow(h)
            and g.IsWindowVisible(h)
            and not g.IsIconic(h)
            and win32process.GetWindowThreadProcessId(h)[1] == self._pid
            and g.GetWindowText(h).lower().startswith("zuma deluxe")
            and g.GetClientRect(h) == (0, 0, 640, 480)
        ):
            raise RuntimeError("Zuma Deluxe requires a visible 640x480 client")

    def capture(self) -> np.ndarray:
        """Copy the client surface directly, including on an isolated desktop."""
        self._check()
        g = self._gui
        src = g.GetDC(self.hwnd)
        if not src:
            raise OSError("Failed to get a Zuma client DC")
        try:
            if not hasattr(self._thread, "buffer"):
                self._thread.buffer = _ClientBuffer(src)
            return self._thread.buffer.copy(src)
        finally:
            g.ReleaseDC(self.hwnd, src)

    def _click(self, target: Point, *, right: bool = False, ui: bool = False) -> None:
        self._check()
        x, y = int(target.x), int(target.y)
        if not (0 <= x < 640 and 0 <= y < 480):
            raise ValueError("Target outside the game client")
        pos = (y << 16) | x
        if not ui:
            # The game consumes queued mouse messages in order. Do not stall
            # detection for three separate round-trips to its message pump.
            if not right:
                self._gui.PostMessage(self.hwnd, 0x200, 0, pos)
            self._gui.PostMessage(self.hwnd, 0x204 if right else 0x201, 2 if right else 1, pos)
            self._gui.PostMessage(self.hwnd, 0x205 if right else 0x202, 0, pos)
            return
        self.last_ui_press = None
        # The game can stop pumping messages while loading a level. Probe
        # with a move only. On timeout let the next observation decide if the
        # button is still there, never replay a stale click over a new scene.
        try:
            self._gui.SendMessageTimeout(self.hwnd, 0x200, 0, pos, 0x0002, 650)
        except self._gui.error as error:
            if error.winerror != 1460:
                raise
            self.ui_timeouts += 1
            return
        time.sleep(0.035)
        self._check()
        self.last_ui_press = time.perf_counter()
        self._gui.PostMessage(self.hwnd, 0x201, 1, pos)
        try:
            time.sleep(0.045)
        finally:
            self._gui.PostMessage(self.hwnd, 0x202, 0, pos)

    def left_click(self, target: Point) -> None:
        self._click(target)

    def right_click(self) -> None:
        self._click(Point(320, 240), right=True)

    def ui_click(self, target: Point) -> None:
        self._click(target, ui=True)

    def wait(self, delay_ms: int) -> None:
        time.sleep(delay_ms / 1000.0)
