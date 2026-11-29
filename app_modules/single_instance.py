# -*- coding: utf-8 -*-
"""Защита от второго экземпляра программы.

Именованный мьютекс Windows: система снимает его сама, когда процесс
завершается, даже аварийно, поэтому никаких файлов-замков на диске.
Вторая копия перед выходом взводит именованное событие, а первая по нему
разворачивает своё окно.
"""
import sys
import threading

_MUTEX_NAME = "Local\\YamuPlay_single_instance"
_EVENT_NAME = "Local\\YamuPlay_activate"
_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_SYNCHRONIZE = 0x00100000
_ASFW_ANY = -1
_INFINITE = 0xFFFFFFFF
_WAIT_OBJECT_0 = 0

_mutex = None
_event = None
_handler = None


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    k.CreateMutexW.restype = wintypes.HANDLE
    k.CreateEventW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR)
    k.CreateEventW.restype = wintypes.HANDLE
    k.OpenEventW.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR)
    k.OpenEventW.restype = wintypes.HANDLE
    k.SetEvent.argtypes = (wintypes.HANDLE,)
    k.SetEvent.restype = wintypes.BOOL
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    k.CloseHandle.restype = wintypes.BOOL
    k.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    k.WaitForSingleObject.restype = wintypes.DWORD
    return ctypes, k


def acquire():
    """True — мы единственная копия. False — программа уже запущена,
    первая копия получила сигнал развернуться, эту нужно закрыть."""
    global _mutex, _event
    if sys.platform != "win32":
        return True
    try:
        ctypes, k = _kernel32()
    except Exception:
        return True
    ctypes.set_last_error(0)
    handle = k.CreateMutexW(None, False, _MUTEX_NAME)
    already = ctypes.get_last_error() == _ERROR_ALREADY_EXISTS
    if not handle:
        # Мьютекс не создался — не мешаем запуску.
        return True
    if already:
        k.CloseHandle(handle)
        _signal_first(ctypes, k)
        return False
    _mutex = handle  # держим до конца процесса
    _event = k.CreateEventW(None, False, False, _EVENT_NAME)
    if _event:
        threading.Thread(
            target=_listen, args=(k,), name="второй экземпляр", daemon=True
        ).start()
    return True


def _signal_first(ctypes, k):
    """Разрешить первой копии выйти на передний план и разбудить её."""
    try:
        ctypes.WinDLL("user32").AllowSetForegroundWindow(_ASFW_ANY)
    except Exception:
        pass
    event = k.OpenEventW(_EVENT_MODIFY_STATE | _SYNCHRONIZE, False, _EVENT_NAME)
    if event:
        k.SetEvent(event)
        k.CloseHandle(event)


def _listen(k):
    while True:
        if k.WaitForSingleObject(_event, _INFINITE) != _WAIT_OBJECT_0:
            return
        handler = _handler
        if handler is not None:
            try:
                handler()
            except Exception:
                pass


def set_handler(callback):
    """Что делать, когда запускают вторую копию. Вызывается из фонового
    потока, поэтому окно трогать только через wx.CallAfter."""
    global _handler
    _handler = callback


def bring_to_front(hwnd):
    """Вывести окно на передний план поверх остальных."""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        import ctypes

        ctypes.WinDLL("user32").SetForegroundWindow(ctypes.c_void_p(int(hwnd)))
    except Exception:
        pass
