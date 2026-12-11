"""
Emulador de Pistola USB (Keyboard Wedge) para Windows usando Win32 SendInput.
En servidores Linux (como Render) el módulo se importa de forma segura sin fallar,
delegando la escritura de teclas al agente receptor_pc.py conectado por WebSocket.
"""

from __future__ import annotations

import ctypes
import sys
import time

IS_WINDOWS = sys.platform == "win32"

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

VK_TAB = 0x09
VK_RETURN = 0x0D
VK_CONTROL = 0x11
VK_SPACE = 0x20
VK_V = 0x56

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

SUFFIX_VK_MAP = {
    "enter": VK_RETURN,
    "tab": VK_TAB,
    "space": VK_SPACE,
    "none": None,
}

if IS_WINDOWS:
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ULONG_PTR = wintypes.WPARAM

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _fields_ = [
            ("type", wintypes.DWORD),
            ("union", _INPUT_UNION),
        ]

    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT

    kernel32.GlobalAlloc.argtypes = (wintypes.UINT, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalLock.restype = wintypes.LPVOID
    kernel32.GlobalUnlock.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = (wintypes.HGLOBAL,)
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32.OpenClipboard.argtypes = (wintypes.HWND,)
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = ()
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = (wintypes.UINT, wintypes.HANDLE)
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = ()
    user32.CloseClipboard.restype = wintypes.BOOL

    def _make_vk_input(vk: int, key_up: bool = False) -> INPUT:
        flags = KEYEVENTF_KEYUP if key_up else 0
        scan = user32.MapVirtualKeyW(vk, 0)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = KEYBDINPUT(
            wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0
        )
        return inp

    def _make_unicode_input(code_unit: int, key_up: bool = False) -> INPUT:
        flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if key_up else 0)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = KEYBDINPUT(
            wVk=0, wScan=code_unit, dwFlags=flags, time=0, dwExtraInfo=0
        )
        return inp

    def _send_inputs(inputs: list[INPUT]) -> int:
        if not inputs:
            return 0
        arr = (INPUT * len(inputs))(*inputs)
        sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise OSError(
                f"SendInput envió {sent}/{len(inputs)} eventos (WinError {err})"
            )
        return sent


def copy_to_clipboard(text: str) -> bool:
    """Copia texto Unicode al portapapeles de Windows."""
    if not IS_WINDOWS:
        return False
    encoded = (text + "\0").encode("utf-16-le")
    h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not h_mem:
        return False

    locked = kernel32.GlobalLock(h_mem)
    if not locked:
        kernel32.GlobalFree(h_mem)
        return False

    ctypes.memmove(locked, encoded, len(encoded))
    kernel32.GlobalUnlock(h_mem)

    opened = False
    for _ in range(5):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.01)

    if not opened:
        kernel32.GlobalFree(h_mem)
        return False

    try:
        user32.EmptyClipboard()
        res = user32.SetClipboardData(CF_UNICODETEXT, h_mem)
        if not res:
            kernel32.GlobalFree(h_mem)
            return False
        return True
    finally:
        user32.CloseClipboard()


def type_barcode(
    code: str,
    suffix: str = "enter",
    prefix: str = "",
    method: str = "unicode",
    copy_also: bool = False,
) -> None:
    """
    Escribe el código escaneado en la ventana activa de Windows como una pistola USB.
    """
    if not IS_WINDOWS:
        raise RuntimeError("La escritura directa de teclado requiere Windows (receptor_pc.py)")

    clean_code = code.strip("\r\n")
    full_text = f"{prefix}{clean_code}"

    if not full_text and suffix == "none":
        return

    if method == "clipboard":
        copy_to_clipboard(full_text)
        time.sleep(0.015)
        paste_events = [
            _make_vk_input(VK_CONTROL, False),
            _make_vk_input(VK_V, False),
            _make_vk_input(VK_V, True),
            _make_vk_input(VK_CONTROL, True),
        ]
        _send_inputs(paste_events)
    else:
        if copy_also:
            copy_to_clipboard(full_text)

        events: list[INPUT] = []
        utf16_bytes = full_text.encode("utf-16-le")
        for i in range(0, len(utf16_bytes), 2):
            unit = int.from_bytes(utf16_bytes[i : i + 2], "little")
            if unit == 0x000D:
                continue
            if unit == 0x000A:
                events.append(_make_vk_input(VK_RETURN, False))
                events.append(_make_vk_input(VK_RETURN, True))
            else:
                events.append(_make_unicode_input(unit, False))
                events.append(_make_unicode_input(unit, True))

        chunk_size = 120
        for idx in range(0, len(events), chunk_size):
            _send_inputs(events[idx : idx + chunk_size])
            if idx + chunk_size < len(events):
                time.sleep(0.005)

    vk_suffix = SUFFIX_VK_MAP.get(suffix.lower())
    if vk_suffix is not None:
        time.sleep(0.01)
        _send_inputs([_make_vk_input(vk_suffix, False), _make_vk_input(vk_suffix, True)])
