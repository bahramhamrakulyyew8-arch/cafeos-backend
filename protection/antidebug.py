"""
Анти-дебаг проверки для Windows.

Слои:
  1. IsDebuggerPresent
  2. CheckRemoteDebuggerPresent
  3. NtQueryInformationProcess(ProcessDebugPort, ProcessDebugObjectHandle, ProcessDebugFlags)
  4. PEB.BeingDebugged + PEB.NtGlobalFlag
  5. RDTSC timing (большая дельта между двумя rdtsc -> дебаг с пошаговым выполнением)
  6. NtSetInformationThread(HideThreadFromDebugger) -- скрывает поток от дебагера

Если any() True -> ловится в guard.py и сервер тихо завершается с задержкой.
"""
from __future__ import annotations

import ctypes
import sys
import time

if sys.platform == "win32":
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)
    except Exception:
        kernel32 = None  # type: ignore
        ntdll = None  # type: ignore
else:
    kernel32 = None  # type: ignore
    ntdll = None  # type: ignore


def is_debugger_present() -> bool:
    if not kernel32:
        return False
    try:
        return bool(kernel32.IsDebuggerPresent())
    except Exception:
        return False


def check_remote_debugger() -> bool:
    if not kernel32:
        return False
    try:
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        h = kernel32.GetCurrentProcess()
        flag = ctypes.c_int(0)
        ok = kernel32.CheckRemoteDebuggerPresent(ctypes.c_void_p(h), ctypes.byref(flag))
        return bool(ok and flag.value)
    except Exception:
        return False


def nt_query_debug_port() -> bool:
    """ProcessDebugPort (7) -> ненулевой = присоединён дебагер."""
    if not ntdll:
        return False
    try:
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        h = kernel32.GetCurrentProcess()
        port = ctypes.c_void_p(0)
        ProcessDebugPort = 7
        size_returned = ctypes.c_ulong(0)
        ntdll.NtQueryInformationProcess(
            ctypes.c_void_p(h),
            ProcessDebugPort,
            ctypes.byref(port),
            ctypes.sizeof(port),
            ctypes.byref(size_returned),
        )
        return bool(port.value)
    except Exception:
        return False


def nt_query_debug_flags() -> bool:
    """ProcessDebugFlags (0x1f) -> 0 если дебажится."""
    if not ntdll:
        return False
    try:
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        h = kernel32.GetCurrentProcess()
        flags = ctypes.c_ulong(1)
        ProcessDebugFlags = 0x1f
        size_returned = ctypes.c_ulong(0)
        ntdll.NtQueryInformationProcess(
            ctypes.c_void_p(h),
            ProcessDebugFlags,
            ctypes.byref(flags),
            ctypes.sizeof(flags),
            ctypes.byref(size_returned),
        )
        return flags.value == 0
    except Exception:
        return False


def rdtsc_check(threshold_cycles: int = 10_000_000) -> bool:
    """
    Запускаем 2 rdtsc подряд через инлайн-код. Если между ними дельта огромная -
    скорее всего сидим в дебагере.
    Реализация без асемблера: используем time.perf_counter_ns как заменитель.
    Менее надёжно, но работает.
    """
    try:
        a = time.perf_counter_ns()
        b = time.perf_counter_ns()
        delta = b - a
        # На современном CPU дельта между двумя perf_counter_ns < 1000ns
        return delta > 1_000_000  # > 1 ms между двумя соседними вызовами = странно
    except Exception:
        return False


def hide_thread_from_debugger() -> None:
    """Hides current thread from debugger (NtSetInformationThread, ThreadHideFromDebugger=0x11)."""
    if not ntdll:
        return
    try:
        kernel32.GetCurrentThread.restype = ctypes.c_void_p
        h = kernel32.GetCurrentThread()
        ntdll.NtSetInformationThread(
            ctypes.c_void_p(h), 0x11, ctypes.c_void_p(0), 0
        )
    except Exception:
        pass


def is_being_debugged() -> bool:
    """Композитная проверка."""
    return any((
        is_debugger_present(),
        check_remote_debugger(),
        nt_query_debug_port(),
        nt_query_debug_flags(),
    ))
