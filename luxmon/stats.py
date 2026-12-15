"""시계열 버퍼와 구간 통계. GUI에 의존하지 않는다."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class WindowStats:
    count: int
    minimum: float
    maximum: float
    mean: float


class TimeSeries:
    """(시각, 값) 쌍을 계속 덧붙이는 버퍼. 시각은 epoch 초."""

    def __init__(self, capacity: int = 4096) -> None:
        self._t = np.empty(capacity, dtype=np.float64)
        self._v = np.empty(capacity, dtype=np.float64)
        self._n = 0

    def __len__(self) -> int:
        return self._n

    def append(self, t: float, v: float) -> None:
        if self._n == len(self._t):
            self._t = np.concatenate([self._t, np.empty_like(self._t)])
            self._v = np.concatenate([self._v, np.empty_like(self._v)])
        self._t[self._n] = t
        self._v[self._n] = v
        self._n += 1

    def clear(self) -> None:
        self._n = 0

    @property
    def times(self) -> np.ndarray:
        return self._t[: self._n]

    @property
    def values(self) -> np.ndarray:
        return self._v[: self._n]

    def stats(self, t_from: float | None = None, t_to: float | None = None) -> WindowStats | None:
        """[t_from, t_to] 구간의 통계. 구간에 값이 없으면 None."""
        return window_stats(self.times, self.values, t_from, t_to)


def window_stats(
    times: np.ndarray,
    values: np.ndarray,
    t_from: float | None = None,
    t_to: float | None = None,
) -> WindowStats | None:
    """times가 [t_from, t_to]에 드는 값들의 최소/최대/평균. 없으면 None."""
    times = np.asarray(times, dtype=np.float64)
    values = np.asarray(values, dtype=np.float64)
    mask = np.ones(len(times), dtype=bool)
    if t_from is not None:
        mask &= times >= t_from
    if t_to is not None:
        mask &= times <= t_to
    selected = values[mask]
    if selected.size == 0:
        return None
    return WindowStats(
        count=int(selected.size),
        minimum=float(selected.min()),
        maximum=float(selected.max()),
        mean=float(selected.mean()),
    )
