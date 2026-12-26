"""Windows launcher checks and cooperative shutdown for the local HTTP host."""
import ctypes as ct
from ctypes.wintypes import BOOL, DWORD, FILETIME, HANDLE, UINT, WCHAR
import os
import socket

from ..domain.errors import UserError


class _UniqueProcess(ct.Structure):
    _fields_ = [("pid", DWORD), ("started", FILETIME)]


class _ProcessInfo(ct.Structure):
    # RM_PROCESS_INFO from RestartManager.h
    _fields_ = [
        ("process", _UniqueProcess), ("name", WCHAR * 256), ("service", WCHAR * 64),
        ("kind", DWORD), ("status", DWORD), ("session", DWORD), ("restartable", BOOL),
    ]


def file_users(path):
    """Ask Windows Restart Manager which processes have this file open."""
    rm = ct.WinDLL("rstrtmgr.dll")
    session = DWORD()
    key = ct.create_unicode_buffer(33)
    error = rm.RmStartSession(ct.byref(session), 0, key)
    if error:
        raise ct.WinError(error)
    try:
        files = (ct.c_wchar_p * 1)(str(path))
        error = rm.RmRegisterResources(session, 1, files, 0, None, 0, None)
        if error:
            raise ct.WinError(error)
        needed, count, reasons = UINT(), UINT(), DWORD()
        rows = None
        for _ in range(3):
            error = rm.RmGetList(session, ct.byref(needed), ct.byref(count), rows, ct.byref(reasons))
            if not error:
                return {rows[i].process.pid for i in range(count.value)}
            if error != 234:  # ERROR_MORE_DATA
                break
            count.value = needed.value
            rows = (_ProcessInfo * count.value)()
        raise ct.WinError(error)
    finally:
        rm.RmEndSession(session)


class _Listener(ct.Structure):
    # MIB_TCPROW_OWNER_PID
    _fields_ = [
        ("state", DWORD), ("address", DWORD), ("port", DWORD),
        ("remote_address", DWORD), ("remote_port", DWORD), ("pid", DWORD),
    ]


def listener_pids(port):
    """IPv4 listeners that can answer a request to 127.0.0.1 on this port."""
    get_table = ct.WinDLL("iphlpapi.dll").GetExtendedTcpTable
    size = DWORD()
    buffer = None
    for _ in range(3):
        # TCP_TABLE_OWNER_PID_LISTENER = 3. The table can grow between calls.
        error = get_table(buffer, ct.byref(size), False, socket.AF_INET, 3, 0)
        if not error:
            count = DWORD.from_buffer(buffer).value
            rows = (_Listener * count).from_buffer(buffer, ct.sizeof(DWORD))
            return {row.pid for row in rows if row.address in (0, 0x0100007F)
                    and socket.ntohs(row.port & 0xFFFF) == port}
        if error != 122:  # ERROR_INSUFFICIENT_BUFFER
            break
        buffer = ct.create_string_buffer(size.value)
    raise ct.WinError(error)


def lock_owner(path):
    # StateLock locks byte zero. A retained file without that mandatory
    # Windows byte lock is normal, including after a crash.
    try:
        with path.open("rb", buffering=0) as stream:
            try:
                stream.read(1)
                return None
            except PermissionError:
                pass
    except FileNotFoundError:
        return None
    users = file_users(path)
    if len(users) != 1:
        raise UserError(f"Cannot identify a single owner of {path}. No process was stopped.")
    return users.pop()


def startup_owners(state, port, config):
    if config.runtime_role in ("worker", "consumer"):
        return {"host": None, "feishu": None}
    state = state.resolve()
    if config.runtime_role == "coordinator":
        return {"host": lock_owner(state / "coordinator.lock"), "feishu": None}
    name = {"control-plane": "control-plane.lock", "api": "api.lock"}.get(config.runtime_role, "host.lock")
    host = lock_owner(state / name)
    listeners = listener_pids(port) if port else set()
    if listeners - {host}:
        owners = ", ".join(map(str, sorted(listeners)))
        raise UserError(f"Port {port} is in use by another process (PID {owners}). "
                        "Choose a different -Port or stop that listener first.")
    if config.runtime_role == "api":
        return {"host": host, "feishu": None}
    # An old host may have launched a receiver even if the new config disables it.
    receiver = lock_owner(state / "feishu.lock") if host or config.feishu_enabled else None
    return {"host": host, "feishu": receiver}


class HostStopEvent:
    """Local to this Windows session. The launcher signals only the verified PID."""

    def __init__(self):
        self.kernel = ct.WinDLL("kernel32.dll", use_last_error=True)
        create = self.kernel.CreateEventW
        create.restype = HANDLE
        create.argtypes = [ct.c_void_p, BOOL, BOOL, ct.c_wchar_p]
        self.handle = HANDLE(create(None, True, False, rf"Local\SuperAgent.Stop.{os.getpid()}"))
        if not self.handle:
            raise ct.WinError(ct.get_last_error())

    def is_set(self):
        return self.kernel.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        self.kernel.CloseHandle(self.handle)
