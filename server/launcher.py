from contextlib import contextmanager, suppress
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path

from .catalog import ROOT


class WindowsJob:
    """Keep the worker's own 1C children tied to the worker's lifetime."""
    def __init__(self):
        self.handle = None
        if os.name != "nt":
            return
        import ctypes as c
        from ctypes import wintypes as w
        class Limits(c.Structure):
            _fields_ = [("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
                        ("min_working", c.c_size_t), ("max_working", c.c_size_t), ("process_limit", w.DWORD),
                        ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD)]
        class Extended(c.Structure):
            _fields_ = [("limits", Limits), ("io", c.c_ulonglong * 6), ("process_memory", c.c_size_t),
                        ("job_memory", c.c_size_t), ("peak_process_memory", c.c_size_t), ("peak_job_memory", c.c_size_t)]
        kernel = c.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
        kernel.CreateJobObjectW.restype = w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
        kernel.QueryInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise c.WinError(c.get_last_error())
        settings = Extended()
        settings.limits.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(self.handle, 9, c.byref(settings), c.sizeof(settings)):
            error = c.WinError(c.get_last_error())
            self.close()
            raise error

    def assign(self, process):
        if self.handle:
            self.assign_handle(int(process._handle))

    def assign_handle(self, process_handle):
        if not self.kernel.AssignProcessToJobObject(self.handle, process_handle):
            import ctypes
            raise ctypes.WinError(ctypes.get_last_error())

    def pids(self):
        import ctypes as c
        from ctypes import wintypes as w
        capacity = 16
        while True:
            class ProcessList(c.Structure):
                _fields_ = [("assigned", w.DWORD), ("count", w.DWORD), ("pids", c.c_size_t * capacity)]
            processes = ProcessList()
            if self.kernel.QueryInformationJobObject(self.handle, 3, c.byref(processes), c.sizeof(processes), None):
                return tuple(processes.pids[:processes.count])
            error = c.get_last_error()
            if error != 234:  # ERROR_MORE_DATA
                raise c.WinError(error)
            capacity = max(capacity * 2, processes.assigned)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class WindowsClient:
    def __init__(self, job, handle):
        self.job = job
        self.handle = handle
        self.lock = threading.Lock()

    def pids(self):
        with self.lock:
            return self.job.pids() if self.handle is not None else ()

    def poll(self):
        import _winapi
        with self.lock:
            if self.handle is None:
                return 0
            if self.job.pids() or _winapi.WaitForSingleObject(self.handle, 0) == _winapi.WAIT_TIMEOUT:
                return None
            return _winapi.GetExitCodeProcess(self.handle)

    def close(self):
        import _winapi
        with self.lock:
            self.job.close()
            if self.handle is not None:
                _winapi.CloseHandle(self.handle)
                self.handle = None


def launch_client(arguments, startupinfo=None):
    if os.name != "nt":
        return subprocess.Popen(arguments, startupinfo=startupinfo)
    import _winapi
    import ctypes as c
    from ctypes import wintypes as w

    resume = c.WinDLL("kernel32", use_last_error=True).ResumeThread
    resume.argtypes = [w.HANDLE]
    resume.restype = w.DWORD
    command = arguments if isinstance(arguments, str) else subprocess.list2cmdline(arguments)
    job = WindowsJob()
    try:
        # Assign the client before it can start a replacement process.
        create_suspended = 0x00000004
        handle, thread, _, _ = _winapi.CreateProcess(None, command, None, None, False, create_suspended,
                                                    None, None, startupinfo or subprocess.STARTUPINFO())
        try:
            job.assign_handle(handle)
            if resume(thread) == 0xFFFFFFFF:
                raise c.WinError(c.get_last_error())
        except OSError:
            try:
                with suppress(OSError):
                    _winapi.TerminateProcess(handle, 1)
            finally:
                _winapi.CloseHandle(handle)
            raise
        finally:
            _winapi.CloseHandle(thread)
    except OSError:
        job.close()
        raise
    return WindowsClient(job, handle)


@contextmanager
def launch_lock(path):
    if os.name != "nt":
        yield True
        return
    import msvcrt
    with path.open("a+b") as file:
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            yield False
        else:
            try:
                yield True
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)


def worker_command(args, port, run_dir):
    entry = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(ROOT / "start.py")]
    return [*entry, "--worker", "--no-browser", "--port", str(port),
            "--data-dir", str(args.data_dir), "--run-dir", str(run_dir)]


def supervise(args):
    endpoint = args.data_dir / "local-url"
    with launch_lock(args.data_dir / "launcher.lock") as acquired:
        if not acquired:
            if not args.no_browser and endpoint.is_file():
                webbrowser.open(endpoint.read_text(encoding="ascii"))
            return
        try:
            with tempfile.TemporaryDirectory(dir=args.data_dir, prefix="session-") as directory:
                monitor(args, Path(directory), endpoint)
        except (OSError, RuntimeError) as error:
            if os.name == "nt" and not args.no_browser:
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, str(error), "Аналитик 1С", 0x10)
            else:
                raise
        finally:
            endpoint.unlink(missing_ok=True)


def monitor(args, run_dir, endpoint):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    address = f"http://127.0.0.1:{port}"
    env = {**os.environ, "ANALYTIK_WORKSPACE_SECRET": secrets.token_urlsafe(32)}
    first = True
    restart_available = True
    ready_file = run_dir / "ready"
    exit_file = run_dir / "quit"
    while not exit_file.exists():
        ready_file.unlink(missing_ok=True)
        job = WindowsJob()
        child = None
        try:
            child = subprocess.Popen(worker_command(args, port, run_dir), env=env, cwd=ROOT,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            job.assign(child)
            started = time.monotonic()
            while child.poll() is None and not ready_file.exists():
                if time.monotonic() - started > 35:
                    raise RuntimeError("Сервер чата не запустился за 35 секунд.")
                time.sleep(.1)
            if child.poll() is None and ready_file.exists():
                if first:
                    endpoint.write_text(address, encoding="ascii")
                    if args.ready_file:
                        args.ready_file.write_text(address, encoding="ascii")
                    if sys.stdout:
                        print(address, flush=True)
                    if not args.no_browser:
                        webbrowser.open(address)
                    first = False
                child.wait()
                if time.monotonic() - started > 20:
                    restart_available = True
            if exit_file.exists():
                break
            if not restart_available:
                raise RuntimeError("Сервер чата остановился после фонового перезапуска.")
            restart_available = False
        except KeyboardInterrupt:
            break
        finally:
            job.close()
            if child and child.poll() is None:
                with suppress(OSError):
                    child.terminate()
            if child:
                with suppress(subprocess.TimeoutExpired):
                    child.wait(5)
            for command_file in run_dir.glob("1c-login-*.tmp"):
                command_file.unlink(missing_ok=True)
        if not exit_file.exists():
            time.sleep(.5)
