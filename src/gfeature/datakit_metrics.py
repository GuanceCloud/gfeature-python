"""Provider-local delta metrics for the DataKit HTTP writer."""

from __future__ import annotations

import http.client
import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import SplitResult, urlsplit

_BOUNDS = (1, 5, 10, 25, 50, 100, 250, 500, 1000, 5000)
_log = logging.getLogger(__name__)


@dataclass
class _Series:
    name: str
    tags: dict[str, str]
    minimum: float
    maximum: float
    total: float = 0
    count: int = 0
    buckets: list[int] = field(default_factory=list)

    def points(self, stamp: int) -> list[dict[str, object]]:
        def point(fields: dict[str, float], tags: dict[str, str]) -> dict[str, object]:
            return {"measurement": "otel_service", "tags": tags, "fields": fields, "time": stamp}

        if not self.buckets:
            return [point({self.name: self.total}, self.tags)]
        result = [point({
            self.name + "_min": self.minimum, self.name + "_max": self.maximum,
            self.name + "_count": self.count, self.name + "_sum": self.total,
        }, self.tags)]
        for upper, count in zip((*_BOUNDS, "+Inf"), self.buckets):
            result.append(point({self.name + "_bucket": count}, {**self.tags, "le": str(upper)}))
        return result


class _Instrument:
    def __init__(self, meter: DataKitMeter, name: str, histogram: bool):
        self.meter = meter
        self.name = name
        self.histogram = histogram

    def add(self, value: float, attributes: Mapping[str, object]) -> None:
        self.meter.observe(self.name, value, attributes, self.histogram)

    record = add


class DataKitMeter:
    @classmethod
    def configured(cls) -> DataKitMeter | None:
        mode = os.getenv("GFEATURE_METRICS_EXPORTER") or "otel"
        if mode == "otel":
            return None
        if mode != "datakit":
            raise ValueError("GFEATURE_METRICS_EXPORTER must be otel or datakit")
        url = urlsplit(os.getenv("GFEATURE_DATAKIT_METRICS_ENDPOINT", ""))
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.fragment or url.path != "/v1/write/metric"):
            raise ValueError("GFEATURE_DATAKIT_METRICS_ENDPOINT must be an HTTP(S) /v1/write/metric URL")
        return cls(url)

    def __init__(self, url: SplitResult):
        self.url = url
        self.port = url.port
        self.series: dict[tuple[str, tuple[tuple[str, str], ...]], _Series] = {}
        self.lock = threading.Lock()
        self.sending = threading.Lock()
        self.timer: threading.Timer | None = None
        self.pid = os.getpid()
        self.host = socket.gethostname()
        self.service = os.getenv("OTEL_SERVICE_NAME")

    def _reset_after_fork(self) -> None:
        # Only the parent can send its pre-fork batch. Its timer thread and
        # possibly locked mutexes do not survive in the child.
        if self.pid != os.getpid():
            self.series = {}
            self.timer = None
            self.lock = threading.Lock()
            self.sending = threading.Lock()
            self.pid = os.getpid()

    def create_counter(self, name: str) -> _Instrument:
        return _Instrument(self, name, False)

    def create_histogram(self, name: str, unit: str) -> _Instrument:
        return _Instrument(self, name, True)

    def observe(self, name: str, value: float, attributes: Mapping[str, object], histogram: bool) -> None:
        self._reset_after_fork()
        labels = {k.replace(".", "_"): (str(v).lower() if isinstance(v, bool) else str(v)) for k, v in attributes.items()}
        if any(len(v.encode("utf-8", errors="replace")) > 512 for v in labels.values()):
            return
        key = (name, tuple(sorted(labels.items())))
        with self.lock:
            series = self.series.get(key)
            if series is None:
                if len(self.series) >= 128:
                    return
                labels.update(scope_name="gfeature-python", service_instance_id=f"{self.host}:{os.getpid()}",
                              __temporality="delta")
                if self.service:
                    labels["service"] = self.service
                if histogram:
                    labels["unit"] = "ms"
                series = _Series(name, labels, value, value)
                if histogram:
                    series.buckets = [0] * (len(_BOUNDS) + 1)
                self.series[key] = series
                if self.timer is None:
                    self.timer = threading.Timer(1, self.flush)
                    self.timer.daemon = True
                    self.timer.start()
            series.total += value
            if histogram:
                series.count += 1
                series.minimum = min(series.minimum, value)
                series.maximum = max(series.maximum, value)
                for i, bound in enumerate(_BOUNDS):
                    if value <= bound:
                        series.buckets[i] += 1
                series.buckets[-1] += 1

    def flush(self) -> None:
        self._reset_after_fork()
        with self.sending:
            with self.lock:
                batch, self.series = self.series, {}
                if self.timer:
                    self.timer.cancel()
                    self.timer = None
            if not batch:
                return
            stamp = time.time_ns()
            points = [p for s in batch.values() for p in s.points(stamp)]
            transport = http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
            connection = transport(self.url.hostname or "", self.port, timeout=2)
            try:
                path = self.url.path + ("?" + self.url.query if self.url.query else "")
                connection.request("POST", path, json.dumps(points).encode(), {"Content-Type": "application/json"})
                status = connection.getresponse().status
                if not 200 <= status < 300:
                    _log.warning("DataKit metric batch dropped (HTTP %s)", status)
            except (OSError, http.client.HTTPException, ValueError):
                _log.warning("DataKit metric batch could not be delivered")
            finally:
                connection.close()
