from __future__ import annotations

import random
import threading
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from .diagnostics import ProviderState
from .sse import consume_sse

if TYPE_CHECKING:
    from .runtime import SnapshotRuntime


class DeliveryWorkers:
    def __init__(self, runtime: SnapshotRuntime) -> None:
        self._runtime = runtime
        self._stop = threading.Event()
        self._random = random.Random()
        self._random_lock = threading.Lock()
        self._threads: list[threading.Thread] = []

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def start(self) -> None:
        self._threads = [
            threading.Thread(target=self._poll_loop, name="gfeature-poll", daemon=True)
        ]
        if not self._runtime.config.disable_sse:
            self._threads.append(
                threading.Thread(
                    target=self._sse_loop, name="gfeature-sse", daemon=True
                )
            )
        for thread in self._threads:
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._runtime.close_stream()
        for thread in self._threads:
            thread.join(timeout=max(self._runtime.config.timeout, 1.0) + 1.0)
            if thread.is_alive():
                self._runtime.logger.warning(
                    "gfeature background worker did not stop",
                    extra={"worker": thread.name},
                )
        self._threads.clear()

    def _poll_loop(self) -> None:
        retry = self._runtime.config.retry_initial
        delay = (
            retry
            if self._runtime.diagnostics().state is ProviderState.STALE
            else self._runtime.config.refresh_interval
        )
        while not self._stop.wait(self._jitter(delay)):
            try:
                self._runtime.refresh()
                delay = self._runtime.config.refresh_interval
                retry = self._runtime.config.retry_initial
            except Exception:
                delay = retry
                retry = min(retry * 2, self._runtime.config.retry_max)

    def _sse_loop(self) -> None:
        retry = self._runtime.config.retry_initial
        while not self._stop.is_set():
            error: Exception | None = None
            with self._runtime.telemetry.operation("gfeature.sse.connect") as finish:
                try:
                    consume_sse(self._runtime, self._stop.is_set)
                    retry = self._runtime.config.retry_initial
                except Exception as caught:
                    error = caught
                    if not self._stop.is_set():
                        self._runtime.record_error("sse", caught)
                finally:
                    if finish:
                        finish(error if not self._stop.is_set() else None)
            connected_at = self._runtime.sse_connected_at()
            if connected_at and (
                datetime.now(timezone.utc) - connected_at
            ).total_seconds() >= self._runtime.config.retry_max:
                retry = self._runtime.config.retry_initial
            if self._stop.wait(self._jitter(retry)):
                return
            retry = min(retry * 2, self._runtime.config.retry_max)

    def _jitter(self, duration: float) -> float:
        if self._runtime.config.jitter_ratio == 0:
            return duration
        with self._random_lock:
            factor = 1 + self._random.uniform(
                -self._runtime.config.jitter_ratio,
                self._runtime.config.jitter_ratio,
            )
        return max(0.0, duration * factor)
