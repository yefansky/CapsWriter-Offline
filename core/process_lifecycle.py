# coding: utf-8
"""进程生命周期工具：Windows Job 进程树、身份校验与实例记录。"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
from pathlib import Path
from typing import Any

IS_WINDOWS = os.name == "nt"

_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JobObjectExtendedLimitInformation = 9
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000

if IS_WINDOWS:
    from ctypes import wintypes

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", wintypes.LARGE_INTEGER),
            ("PerJobUserTimeLimit", wintypes.LARGE_INTEGER),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    _kernel32.SetInformationJobObject.restype = wintypes.BOOL
    _kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    _kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    _kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateJobObject.restype = wintypes.BOOL
    _kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    _kernel32.TerminateProcess.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [wintypes.HANDLE]
    _ntdll.NtResumeProcess.restype = ctypes.c_long


class WindowsJob:
    """绑定到单个子进程的 Job Object；关闭句柄即清理整棵进程树。"""

    def __init__(self, handle: int) -> None:
        self._handle = int(handle)
        self._closed = False

    @classmethod
    def create(cls) -> "WindowsJob | None":
        if not IS_WINDOWS:
            return None
        handle = _kernel32.CreateJobObjectW(None, None)
        if not handle:
            return None
        job = cls(handle)
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = _kernel32.SetInformationJobObject(
            wintypes.HANDLE(job._handle),
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            job.close()
            return None
        return job

    def assign(self, process_handle: int) -> bool:
        if self._closed or not self._handle or not process_handle:
            return False
        return bool(
            _kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(self._handle),
                wintypes.HANDLE(int(process_handle)),
            )
        )

    def terminate(self) -> bool:
        if self._closed or not self._handle:
            return False
        return bool(
            _kernel32.TerminateJobObject(wintypes.HANDLE(self._handle), 1)
        )

    def close(self) -> None:
        if self._closed:
            return
        handle = self._handle
        self._closed = True
        self._handle = 0
        if handle and IS_WINDOWS:
            _kernel32.CloseHandle(wintypes.HANDLE(handle))

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def _resume_suspended_process(process_handle: int) -> bool:
    if not IS_WINDOWS or not process_handle:
        return True
    try:
        return _ntdll.NtResumeProcess(wintypes.HANDLE(int(process_handle))) == 0
    except Exception:
        return False


def spawn_managed_process(
    command: list[str],
    cwd: Path | str,
    *,
    creationflags: int = 0,
) -> subprocess.Popen:
    """启动子进程并立即纳入 Job；使用挂起启动避免 venv 二层进程逃逸。"""
    flags = creationflags | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    suspended_flag = getattr(subprocess, "CREATE_SUSPENDED", 0) if IS_WINDOWS else 0
    process = subprocess.Popen(
        [str(part) for part in command],
        cwd=str(cwd),
        creationflags=flags | suspended_flag,
    )
    if not suspended_flag:
        return process
    handle = getattr(process, "_handle", None)
    if not isinstance(handle, int) or not handle:
        # 测试替身或无法取得系统句柄的实现不进入挂起/恢复流程。
        return process
    job = WindowsJob.create()
    try:
        attached = bool(job is not None and job.assign(handle))
    except Exception:
        attached = False
    if job is not None and not attached:
        job.close()
        job = None
    if not _resume_suspended_process(handle):
        if job is not None:
            job.terminate()
            job.close()
        if handle:
            try:
                _kernel32.TerminateProcess(wintypes.HANDLE(int(handle)), 1)
            except Exception:
                pass
        raise OSError("无法恢复已创建的受管进程")
    if job is not None:
        try:
            setattr(process, "_cw_job", job)
        except Exception:
            # 极少数替代 Popen 实现不支持附加属性，退回句柄终止。
            job.close()
    return process


def _load_psutil():
    try:
        import psutil
        return psutil
    except ImportError:
        return None


def _terminate_popen_fallback(process: Any) -> None:
    psutil = _load_psutil()
    if isinstance(process, subprocess.Popen) and psutil is not None:
        try:
            parent = psutil.Process(process.pid)
            children = parent.children(recursive=True)
        except Exception:
            children = []
        for child in reversed(children):
            try:
                if child.is_running():
                    child.kill()
            except Exception:
                pass
    handle = getattr(process, "_handle", None)
    if IS_WINDOWS and isinstance(handle, int) and handle:
        try:
            _kernel32.TerminateProcess(wintypes.HANDLE(handle), 1)
            return
        except Exception:
            pass
    kill = getattr(process, "kill", None)
    if callable(kill):
        try:
            kill()
        except Exception:
            pass


def stop_managed_process_tree(process: Any, timeout: float | None = None) -> None:
    """立即结束受管进程树；Job 路径不阻塞等待，也不按 PID 猜测目标。"""
    if process is None:
        return
    job = getattr(process, "_cw_job", None)
    if isinstance(job, WindowsJob):
        job.terminate()
        job.close()
        try:
            delattr(process, "_cw_job")
        except Exception:
            pass
        return
    try:
        if process.poll() is not None:
            return
    except Exception:
        pass
    _terminate_popen_fallback(process)


def process_matches_role(
    process: Any,
    root_dir: Path | str,
    role: str,
    expected_create_time: float | None = None,
) -> bool:
    """校验进程确为当前源码目录的指定 CapsWriter 角色。"""
    try:
        root = Path(root_dir).resolve()
        if expected_create_time is not None:
            actual = float(process.create_time())
            if abs(actual - float(expected_create_time)) > 0.5:
                return False
        cmdline = list(process.cmdline())
        if not cmdline:
            return False
        try:
            cwd = Path(process.cwd()).resolve()
        except Exception:
            cwd = None
        script_name = f"start_{role}.py".lower()
        exe_name = f"start_{role}.exe".lower()
        for raw in cmdline:
            if not isinstance(raw, str):
                continue
            candidate = Path(raw)
            name = candidate.name.lower()
            if name not in {script_name, exe_name}:
                continue
            base = candidate if candidate.is_absolute() else (
                (cwd / candidate) if cwd is not None else None
            )
            if base is None:
                continue
            if base.resolve() != (root / name).resolve():
                continue
            if role == "manager" or cwd == root:
                return True
        return False
    except Exception:
        return False


def find_capswriter_process(
    pid: int,
    root_dir: Path | str,
    role: str,
    expected_create_time: float | None = None,
):
    psutil = _load_psutil()
    if psutil is None or not pid:
        return None
    try:
        process = psutil.Process(int(pid))
    except Exception:
        return None
    if not process_matches_role(process, root_dir, role, expected_create_time):
        return None
    return process


def process_create_time(process: Any) -> float | None:
    try:
        return float(process.create_time())
    except Exception:
        return None


def terminate_verified_process_tree(process: Any) -> bool:
    """结束已校验归属的进程及其后代；不等待，不使用会复用 PID 的外部命令。"""
    try:
        children = process.children(recursive=True)
    except Exception:
        children = []
    for child in reversed(children):
        try:
            if child.is_running():
                child.kill()
        except Exception:
            pass
    try:
        if process.is_running():
            process.kill()
        return True
    except Exception:
        return False


def current_process_create_time() -> float | None:
    psutil = _load_psutil()
    if psutil is None:
        return None
    try:
        return float(psutil.Process().create_time())
    except Exception:
        return None


def _create_time_from_handle(handle: int) -> float | None:
    if not IS_WINDOWS or not handle:
        return None
    creation = wintypes.FILETIME()
    exit_time = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    try:
        ok = _kernel32.GetProcessTimes(
            wintypes.HANDLE(handle),
            ctypes.byref(creation), ctypes.byref(exit_time),
            ctypes.byref(kernel), ctypes.byref(user),
        )
    except Exception:
        return None
    if not ok:
        return None
    ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    # FILETIME 起点 1601-01-01，Unix 起点差 11644473600 秒。
    return ticks / 10_000_000 - 11_644_473_600


def wait_for_process_exit(
    pid: int,
    expected_create_time: float | None = None,
    timeout_ms: int = 3000,
) -> bool:
    """事件式等待进程退出；不使用固定 sleep 轮询。"""
    if not IS_WINDOWS:
        return False
    if timeout_ms <= 0:
        return True
    handle = _kernel32.OpenProcess(
        _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid),
    )
    if not handle:
        error = ctypes.get_last_error()
        # 87 = PID 已不存在；其他错误不假定进程已退出。
        return error == 87
    try:
        if expected_create_time is not None:
            actual = _create_time_from_handle(handle)
            if actual is not None and abs(actual - float(expected_create_time)) > 0.5:
                return True
        return _kernel32.WaitForSingleObject(wintypes.HANDLE(handle), int(timeout_ms)) == 0
    finally:
        _kernel32.CloseHandle(wintypes.HANDLE(handle))


def inspect_listening_service(
    port: int,
    root_dir: Path | str,
    role: str = "server",
) -> tuple[str, Any, str]:
    """识别端口监听者：none / ours / foreign / unknown。"""
    psutil = _load_psutil()
    if psutil is None:
        return "unknown", None, "缺少进程检查组件，无法确认端口监听进程"
    try:
        listener = next(
            (
                item for item in psutil.net_connections(kind="tcp")
                if item.status == psutil.CONN_LISTEN and item.laddr.port == int(port)
            ),
            None,
        )
    except Exception:
        return "unknown", None, "无法检查端口监听进程，已拒绝结束或复用"
    if listener is None or listener.pid is None:
        return "none", None, "没有遗留服务端"
    try:
        process = psutil.Process(listener.pid)
    except Exception:
        return "unknown", None, "无法确认端口监听进程的归属，已拒绝结束"
    if not process_matches_role(process, root_dir, role):
        return (
            "foreign",
            None,
            f"{int(port)} 正由非当前 CapsWriter 服务占用（PID {listener.pid}），已拒绝结束",
        )
    return "ours", process, f"检测到当前 CapsWriter 服务端正在运行（PID {listener.pid}）"


def read_instance_record(path: Path) -> tuple[int, float | None] | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        pid = int(record["pid"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None
    if pid <= 0:
        return None
    create_time = None
    if record.get("create_time") is not None:
        try:
            create_time = float(record["create_time"])
        except (TypeError, ValueError):
            create_time = None
    return pid, create_time


def write_instance_record(path: Path, pid: int, create_time: float | None = None) -> None:
    record: dict[str, Any] = {"pid": int(pid)}
    if create_time is not None:
        record["create_time"] = float(create_time)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def remove_instance_record_if_owned(
    path: Path,
    pid: int,
    create_time: float | None = None,
) -> None:
    record = read_instance_record(path)
    if record is None:
        return
    recorded_pid, recorded_create_time = record
    if recorded_pid != int(pid):
        return
    if (
        recorded_create_time is not None
        and create_time is not None
        and abs(recorded_create_time - create_time) > 0.5
    ):
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
