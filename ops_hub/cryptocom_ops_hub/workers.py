from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import BoundedSemaphore
from typing import Any, Callable
import ctypes
import os
import shutil
import tempfile
import time

from .live_activity import LiveActivityBuffer

try:
    import psutil
except ImportError:
    psutil = None


class HostLoadGuard:
    def __init__(
        self,
        *,
        enabled: bool,
        cpu_threshold: float,
        memory_threshold: float,
        temp_threshold: float,
        research_floor: int,
        research_ceiling: int,
    ) -> None:
        self.enabled = enabled
        self.cpu_threshold = cpu_threshold
        self.memory_threshold = memory_threshold
        self.temp_threshold = temp_threshold
        self.research_floor = max(1, research_floor)
        self.research_ceiling = max(
            self.research_floor,
            research_ceiling,
        )

    def snapshot(self) -> dict[str, object]:
        cpu = self._cpu_percent()
        memory = self._memory_percent()
        temp = self._temp_percent()
        throttled = self.enabled and (
            cpu >= self.cpu_threshold
            or memory >= self.memory_threshold
            or temp >= self.temp_threshold
        )
        return {
            "enabled": self.enabled,
            "cpu_percent": cpu,
            "memory_percent": memory,
            "temp_percent": temp,
            "throttled": throttled,
            "research_concurrency": (
                self.research_floor
                if throttled
                else self.research_ceiling
            ),
            "checked_at": datetime.now(timezone.utc).isoformat(),
        }

    def _cpu_percent(self) -> float:
        if psutil is not None:
            return float(psutil.cpu_percent(interval=None))
        try:
            load = os.getloadavg()[0]
            return min(100.0, load / os.cpu_count() * 100)
        except (AttributeError, OSError):
            return 0.0

    def _memory_percent(self) -> float:
        if psutil is not None:
            return float(psutil.virtual_memory().percent)
        try:
            if os.name == "nt":
                class MemoryStatus(ctypes.Structure):
                    _fields_ = [
                        ("length", ctypes.c_ulong),
                        ("memory_load", ctypes.c_ulong),
                        ("total_phys", ctypes.c_ulonglong),
                        ("avail_phys", ctypes.c_ulonglong),
                        ("total_page", ctypes.c_ulonglong),
                        ("avail_page", ctypes.c_ulonglong),
                        ("total_virtual", ctypes.c_ulonglong),
                        ("avail_virtual", ctypes.c_ulonglong),
                        ("avail_extended_virtual", ctypes.c_ulonglong),
                    ]
                status = MemoryStatus()
                status.length = ctypes.sizeof(MemoryStatus)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(
                    ctypes.byref(status)
                )
                return float(status.memory_load)
        except (AttributeError, OSError):
            pass
        return 0.0

    def _temp_percent(self) -> float:
        try:
            usage = shutil.disk_usage(tempfile.gettempdir())
            return usage.used / usage.total * 100
        except OSError:
            return 0.0


class WorkerPoolManager:
    def __init__(
        self,
        *,
        worker_cap: int,
        research_workers: int,
        feature_workers: int,
        autobalance_workers: int,
        oms_workers: int,
        cpu_affinity: tuple[int, ...],
        process_priority: str,
        load_guard: HostLoadGuard,
        live_activity: LiveActivityBuffer | None = None,
    ) -> None:
        self.worker_cap = max(1, worker_cap)
        self.cpu_affinity = cpu_affinity
        self.process_priority = process_priority
        self.load_guard = load_guard
        self.live_activity = live_activity
        self._global_slots = BoundedSemaphore(self.worker_cap)
        self._research_pool = ThreadPoolExecutor(
            max_workers=max(1, min(research_workers, worker_cap)),
            thread_name_prefix="cryptocom-research",
        )
        self._feature_pool = ThreadPoolExecutor(
            max_workers=max(1, min(feature_workers, worker_cap)),
            thread_name_prefix="cryptocom-feature",
        )
        self._autobalance_pool = ThreadPoolExecutor(
            max_workers=max(1, min(autobalance_workers, worker_cap)),
            thread_name_prefix="cryptocom-autobalance",
        )
        self._oms_pool = ThreadPoolExecutor(
            max_workers=max(1, min(oms_workers, worker_cap)),
            thread_name_prefix="cryptocom-oms",
        )
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._apply_process_controls()
        self._started = True

    def stop(self) -> None:
        self._research_pool.shutdown(wait=True, cancel_futures=False)
        self._feature_pool.shutdown(wait=True, cancel_futures=False)
        self._autobalance_pool.shutdown(wait=True, cancel_futures=False)
        self._oms_pool.shutdown(wait=True, cancel_futures=False)

    def submit_research(
        self,
        function: Callable[..., Any],
        *args: object,
        **kwargs: object,
    ) -> Future[Any]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="research_pool",
                stage="queue",
                task="research_fetch",
                looking_for="source fetch",
                status="running",
            )
        load = self.load_guard.snapshot()
        if load["throttled"]:
            time.sleep(0.1)
        self._global_slots.acquire()
        try:
            return self._research_pool.submit(
                self._run_with_slot,
                function,
                args,
                kwargs,
            )
        except Exception:
            self._global_slots.release()
            raise

    def submit_feature(
        self,
        function: Callable[..., Any],
        *args: object,
        **kwargs: object,
    ) -> Future[Any]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="feature_pool",
                stage="queue",
                task="feature_scoring",
                looking_for="adaptive features",
                status="running",
            )
        return self._submit(self._feature_pool, function, args, kwargs)

    def submit_autobalance(
        self,
        function: Callable[..., Any],
        *args: object,
        **kwargs: object,
    ) -> Future[Any]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="autobalance_pool",
                stage="queue",
                task="autobalance_evaluation",
                looking_for="performance gates",
                status="running",
            )
        return self._submit(self._autobalance_pool, function, args, kwargs)

    def submit_oms(
        self,
        function: Callable[..., Any],
        *args: object,
        **kwargs: object,
    ) -> Future[Any]:
        if self.live_activity is not None:
            self.live_activity.emit(
                worker="oms_pool",
                stage="queue",
                task="oms_submission",
                looking_for="order execution",
                status="running",
            )
        return self._submit(self._oms_pool, function, args, kwargs)

    def _submit(
        self,
        pool: ThreadPoolExecutor,
        function: Callable[..., Any],
        args: tuple[object, ...],
        kwargs: dict[str, object],
    ) -> Future[Any]:
        self._global_slots.acquire()
        try:
            return pool.submit(
                self._run_with_slot,
                function,
                args,
                kwargs,
            )
        except Exception:
            self._global_slots.release()
            raise

    def _run_with_slot(
        self,
        function: Callable[..., Any],
        args: tuple[object, ...],
        kwargs: dict[str, object],
    ) -> Any:
        try:
            return function(*args, **kwargs)
        finally:
            self._global_slots.release()

    def status(self) -> dict[str, object]:
        return {
            "worker_cap": self.worker_cap,
            "cpu_affinity": list(self.cpu_affinity),
            "process_priority": self.process_priority,
            "load_guard": self.load_guard.snapshot(),
        }

    def _apply_process_controls(self) -> None:
        if self.cpu_affinity:
            try:
                if hasattr(os, "sched_setaffinity"):
                    os.sched_setaffinity(0, set(self.cpu_affinity))
                elif os.name == "nt":
                    mask = sum(1 << cpu for cpu in self.cpu_affinity)
                    process = ctypes.windll.kernel32.GetCurrentProcess()
                    ctypes.windll.kernel32.SetProcessAffinityMask(
                        process,
                        ctypes.c_size_t(mask),
                    )
            except (AttributeError, OSError):
                pass
        priority = self.process_priority.lower()
        try:
            if os.name == "nt":
                classes = {
                    "idle": 0x00000040,
                    "below_normal": 0x00004000,
                    "normal": 0x00000020,
                    "above_normal": 0x00008000,
                    "high": 0x00000080,
                }
                process = ctypes.windll.kernel32.GetCurrentProcess()
                ctypes.windll.kernel32.SetPriorityClass(
                    process,
                    classes.get(priority, 0x00000020),
                )
            elif priority == "idle":
                os.nice(19)
            elif priority == "below_normal":
                os.nice(10)
            elif priority == "above_normal":
                os.nice(-5)
            elif priority == "high":
                os.nice(-10)
        except (AttributeError, OSError, PermissionError):
            pass
