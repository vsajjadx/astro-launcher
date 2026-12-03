"""Track a known launcher-to-runtime handoff by executable path, not name."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from functools import lru_cache
import os
import time


def image_key(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def runtime_for_launch(exe):
    """Recognize the VI direct-play entry, including installations with a staged engine."""
    if os.path.basename(exe).lower() != "gta-vi.exe":
        return None
    folder = os.path.join(os.path.dirname(os.path.abspath(exe)), "VI-Runtime")
    if os.path.isdir(folder):
        return os.path.join(folder, "VI-Engine.exe")
    return None


class _ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
    ]


@lru_cache(maxsize=1)
def _api():
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    for name, args, result in [
        ("CreateToolhelp32Snapshot", [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
        ("Process32FirstW", [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)], wintypes.BOOL),
        ("Process32NextW", [wintypes.HANDLE, ctypes.POINTER(_ProcessEntry)], wintypes.BOOL),
        ("OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        ("QueryFullProcessImageNameW", [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("GetExitCodeProcess", [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL),
        ("TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        ("CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
    ]:
        fn = getattr(k, name)
        fn.argtypes, fn.restype = args, result
    return k


def _handle_image(k, handle):
    buf = ctypes.create_unicode_buffer(32768)
    size = wintypes.DWORD(len(buf))
    if k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
        return image_key(buf.value)
    return None


def running_image_pids(paths):
    """Return {canonical image path: live PID set}, or None if identity is uncertain."""
    wanted = {image_key(p): set() for p in paths if p}
    if not wanted or os.name != "nt":
        return wanted
    names = {os.path.basename(p).lower() for p in wanted}
    k = _api()
    snapshot = k.CreateToolhelp32Snapshot(2, 0)
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return None
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        if not k.Process32FirstW(snapshot, ctypes.byref(entry)):
            return None
        while True:
            if entry.szExeFile.lower() in names:
                pid = int(entry.th32ProcessID)
                h = k.OpenProcess(0x1000, False, pid)
                if h:
                    try:
                        path = _handle_image(k, h)
                        code = wintypes.DWORD()
                        if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                            return None
                        if code.value == 259:
                            if path is None:
                                return None
                            if path in wanted:
                                wanted[path].add(pid)
                    finally:
                        k.CloseHandle(h)
                elif ctypes.get_last_error() != 87:
                    # Do not mistake an inaccessible candidate for a confirmed exit.
                    return None
            if not k.Process32NextW(snapshot, ctypes.byref(entry)):
                return wanted if ctypes.get_last_error() == 18 else None
    finally:
        k.CloseHandle(snapshot)


def terminate_images(paths, timeout=3.0):
    """Explicit close action only: validate each image on the very handle we terminate."""
    if os.name != "nt":
        return False
    k = _api()
    keys = [image_key(p) for p in paths]
    deadline = time.monotonic() + timeout
    while True:
        found = running_image_pids(keys)
        if found is None:
            return False
        if not any(found.values()):
            return True
        for path in keys:  # stop the starter before the runtime
            for pid in found[path]:
                h = k.OpenProcess(0x1000 | 1, False, pid)
                if h:
                    try:
                        if _handle_image(k, h) == path:
                            k.TerminateProcess(h, 1)
                    finally:
                        k.CloseHandle(h)
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


@dataclass
class ProcessHandoff:
    entry_path: str
    runtime_path: str
    last_activity: float = field(default_factory=time.monotonic)
    runtime_pid: int | None = None
    runtime_seen: bool = False
    startup_grace: float = 15.0
    restart_grace: float = 3.0

    def __post_init__(self):
        self.entry_path = image_key(self.entry_path)
        self.runtime_path = image_key(self.runtime_path)

    def poll(self):
        return self.observe(running_image_pids((self.entry_path, self.runtime_path)))

    def observe(self, processes, now=None):
        now = time.monotonic() if now is None else now
        if processes is None:
            self.last_activity = now
            self.runtime_pid = None
            return "waiting"
        if processes.get(self.entry_path):
            # VI-Engine can also be the preload worker. Wait until GTA-VI has handed off.
            self.last_activity = now
            self.runtime_pid = None
            return "waiting"
        runtime_pids = processes.get(self.runtime_path, set())
        if runtime_pids:
            if self.runtime_pid not in runtime_pids:
                self.runtime_pid = min(runtime_pids)
            self.runtime_seen = True
            self.last_activity = now
            return "running"
        self.runtime_pid = None
        grace = self.restart_grace if self.runtime_seen else self.startup_grace
        return "waiting" if now - self.last_activity < grace else "ended"
