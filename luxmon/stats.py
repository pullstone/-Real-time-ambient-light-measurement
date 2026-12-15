"""시계열 버퍼, 구간 통계, 수신 간격 통계. GUI에 의존하지 않는다."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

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


# ------------------------------------------------------------------ 수신 간격


@dataclass(frozen=True)
class IntervalStats:
    """프레임 수신 간격 요약 (초)."""

    frames: int  # 프레임 수
    count: int  # 중앙값·최소·최대 계산에 쓴 간격의 수 (묶음 수신 제외)
    median: float | None
    minimum: float | None
    maximum: float | None
    bundles: int  # 묶음 수신 횟수: 한 번에 읽혀 시각이 같은 프레임이 둘 이상이던 횟수
    per_frame: float | None  # 총 경과 시간 ÷ (프레임 수 − 1). 묶음 수신도 포함한 평균 주기


def interval_stats(segments: Iterable[Sequence[float]]) -> IntervalStats:
    """연결 구간별 수신 시각(단조 시계, 초) 목록에서 수신 간격을 계산한다.

    segments의 원소 하나가 끊김 없이 이어진 연결 하나다. 재연결을 넘어서는 간격은
    어느 구간에도 들지 않으므로 계산에 섞이지 않는다. 평균 주기도 구간마다 따로 더해
    (구간별 경과 시간의 합) ÷ (구간별 프레임 수 − 1의 합)으로 구한다. 구간이 하나면
    (총 경과 시간) ÷ (프레임 수 − 1)과 같다.
    """
    frames = bundles = steps = 0
    elapsed = 0.0
    gaps: list[np.ndarray] = []
    for segment in segments:
        t = np.asarray(segment, dtype=np.float64)
        frames += t.size
        if t.size < 2:
            continue
        diff = np.diff(t)
        same = diff == 0
        # 시각이 같은 프레임이 이어지는 묶음 하나를 한 번으로 센다.
        bundles += int(np.count_nonzero(same & ~np.concatenate(([False], same[:-1]))))
        gaps.append(diff[~same])
        steps += t.size - 1
        elapsed += float(t[-1] - t[0])
    used = np.concatenate(gaps) if gaps else np.empty(0)
    has = used.size > 0
    return IntervalStats(
        frames=frames,
        count=int(used.size),
        median=float(np.median(used)) if has else None,
        minimum=float(used.min()) if has else None,
        maximum=float(used.max()) if has else None,
        bundles=bundles,
        per_frame=elapsed / steps if steps else None,
    )
