"""Keeps the engine light once it has settled, and after each burst of work.

Two things, both done from one background thread:

* Once start is over (the app is up and its libraries are loaded), Python's
  garbage collector is told that everything made so far is here to stay
  (``gc.freeze``). A full pass used to walk some 350,000 objects, a quarter
  of a second in which no request is answered and no word of a reply moves,
  and it came round every few chat turns. Now a pass only looks at what was
  made since start.

* When the engine has been busy and then goes quiet, the memory it freed is
  handed back to the system. Python and the C library keep freed memory for
  reuse, so after a few turns in a long chat the engine sat tens of megabytes
  above what it was using. On Linux the C library is asked to return it
  (``malloc_trim``). On Windows the pages the engine is not touching are
  released from its working set: they are brought back when touched again, so
  an engine waiting in the background stops holding on to memory that other
  programs could use.

Nothing here runs while there is work: the thread wakes every
``CHECK_SECONDS``, looks at how much processor time the process used since it
last looked, and acts only on the first quiet look after a busy one.
"""
from __future__ import annotations

import ctypes
import gc
import linecache
import logging
import sys
import threading
import time

logger = logging.getLogger('cognitrix.log')

# How often the thread looks at whether the engine is busy.
CHECK_SECONDS = 30.0
# Processor time used between two looks that counts as busy. An idle engine
# answering an open page's background requests uses a few tenths of a second
# in that time; one chat turn uses a second or more.
BUSY_CPU_SECONDS = 1.0
# How long to wait for the libraries loaded in the background after start
# before settling anyway.
SETTLE_WAIT_SECONDS = 60.0
# How often that wait looks whether the engine is stopping.
STOP_CHECK_SECONDS = 0.1

_started = False
_stop = threading.Event()
_thread: threading.Thread | None = None
_lock = threading.Lock()
# Windows: kernel32 with the functions used here set up, loaded once.
_kernel32: tuple | None = None


def _windows_kernel32():
    """kernel32 and the memory counters structure, set up the first time they are needed."""
    global _kernel32
    if _kernel32 is None:
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [
                ('cb', wintypes.DWORD),
                ('PageFaultCount', wintypes.DWORD),
                ('PeakWorkingSetSize', ctypes.c_size_t),
                ('WorkingSetSize', ctypes.c_size_t),
                ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPagedPoolUsage', ctypes.c_size_t),
                ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                ('PagefileUsage', ctypes.c_size_t),
                ('PeakPagefileUsage', ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        kernel32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        kernel32.K32EmptyWorkingSet.argtypes = [wintypes.HANDLE]
        kernel32.K32EmptyWorkingSet.restype = wintypes.BOOL
        _kernel32 = (kernel32, Counters)
    return _kernel32


def resident_bytes() -> int | None:
    """The memory this process holds in RAM right now, or None where that can't be read."""
    try:
        if sys.platform.startswith('linux'):
            import os

            with open('/proc/self/statm', encoding='ascii') as statm:
                return int(statm.read().split()[1]) * os.sysconf('SC_PAGE_SIZE')
        if sys.platform == 'win32':
            kernel32, Counters = _windows_kernel32()
            counters = Counters()
            counters.cb = ctypes.sizeof(Counters)
            if kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return int(counters.WorkingSetSize)
    except Exception:  # noqa: BLE001 - only used for reporting
        logger.debug('Could not read how much memory is in use', exc_info=True)
    return None


def hand_back() -> bool:
    """Return freed memory to the system. True when the system was asked to take it."""
    # Source lines kept from reading route functions and from tracebacks; they
    # are read again if they are ever needed.
    linecache.clearcache()
    # Garbage in reference cycles is only freed by a collection: free it first,
    # so its memory is among what goes back.
    gc.collect()
    try:
        if sys.platform.startswith('linux'):
            trim = getattr(ctypes.CDLL(None), 'malloc_trim', None)  # glibc only
            if trim is None:
                return False
            trim.argtypes = [ctypes.c_size_t]
            trim.restype = ctypes.c_int
            trim(0)
            return True
        if sys.platform == 'win32':
            kernel32, _ = _windows_kernel32()
            return bool(kernel32.K32EmptyWorkingSet(kernel32.GetCurrentProcess()))
    except Exception:  # noqa: BLE001 - the memory simply stays where it is
        logger.debug('Could not hand memory back', exc_info=True)
    return False


def settle() -> int:
    """Tell the garbage collector that what exists now is here to stay. Returns how many objects that is."""
    # Collect first: garbage in reference cycles that is frozen is never freed.
    gc.collect()
    gc.freeze()
    return gc.get_freeze_count()


def _run(wait_for: threading.Event | None, check_seconds: float, stop: threading.Event | None = None) -> None:
    stop = _stop if stop is None else stop
    if wait_for is not None:
        # In short waits, so stop() doesn't wait out the warm-up.
        deadline = time.monotonic() + SETTLE_WAIT_SECONDS
        while not stop.is_set() and not wait_for.wait(min(STOP_CHECK_SECONDS, max(0.0, deadline - time.monotonic()))):
            if time.monotonic() >= deadline:
                break
    if stop.is_set():
        return
    try:
        settle()
    except Exception:  # noqa: BLE001 - the collector carries on as before
        logger.debug('Could not set start-up objects aside', exc_info=True)
    busy = True  # starting was work: hand back what it left on the first quiet look
    last = time.process_time()
    while not stop.wait(check_seconds):
        now = time.process_time()
        used, last = now - last, now
        if used >= BUSY_CPU_SECONDS * (check_seconds / CHECK_SECONDS):
            busy = True
        elif busy:
            busy = False
            hand_back()
            # Handing back costs a little processor time of its own.
            last = time.process_time()


def start(wait_for: threading.Event | None = None, check_seconds: float = CHECK_SECONDS) -> threading.Thread | None:
    """Begin looking after the engine's memory in a background thread. Does nothing the second time.

    ``wait_for`` is set when start-up work in the background is over (the
    warm-up's libraries are loaded); settling waits for it.
    """
    global _started, _stop, _thread
    with _lock:
        if _started:
            return None
        _started = True
        # A new event for each start: a thread from an earlier start that is
        # still winding down can't be woken back up by this one.
        _stop = threading.Event()
        thread = threading.Thread(target=_run, args=(wait_for, check_seconds, _stop), name='quiet', daemon=True)
        _thread = thread
    thread.start()
    return thread


def stop(timeout: float = 5.0) -> None:
    """Stop the background thread (when the app shuts down), so a later start() begins afresh."""
    global _started, _thread
    with _lock:
        thread, _thread = _thread, None
        _stop.set()
        _started = False
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)
