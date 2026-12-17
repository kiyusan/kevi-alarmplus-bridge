"""走時計算モジュール（JMA2001 走時表 / 単純速度近似 差し替え可能設計）。"""

from __future__ import annotations

import bisect
import gzip
import json
import logging
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from .config import BridgeConfig

logger = logging.getLogger(__name__)

# WGS84 楕円体定数（Hubeny 公式用）
_WGS84_A = 6378137.0
_WGS84_E2 = 0.00669437999019758
_WGS84_A_1_E2 = _WGS84_A * (1.0 - _WGS84_E2)
_EARTH_MEAN_RADIUS_KM = 6371.0088


def epicentral_distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """2 地点間の震央距離 (km) を算出する。

    日本付近の近〜中距離は WGS84 Hubeny 公式（高精度）、遠距離（>2500km）は Haversine を使用する。
    """
    dlat_deg = abs(lat1 - lat2)
    dlon_deg = abs(lon1 - lon2)
    if dlat_deg < 25.0 and dlon_deg < 30.0:
        rad_lat1 = math.radians(lat1)
        rad_lat2 = math.radians(lat2)
        dy = rad_lat1 - rad_lat2
        dx = math.radians(lon1 - lon2)
        p = (rad_lat1 + rad_lat2) * 0.5
        sin_p = math.sin(p)
        w = math.sqrt(1.0 - _WGS84_E2 * sin_p * sin_p)
        m = _WGS84_A_1_E2 / (w * w * w)
        n = _WGS84_A / w
        dist_m = math.hypot(dy * m, dx * n * math.cos(p))
        return dist_m / 1000.0

    # Haversine（地球規模の遠距離・テストイベントのランダム座標等）
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi * 0.5) ** 2 + math.cos(phi1) * math.cos(phi2) * (math.sin(dlam * 0.5) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))
    return _EARTH_MEAN_RADIUS_KM * c


@dataclass(frozen=True)
class TravelTimeResult:
    epicentral_distance_km: float
    hypocentral_distance_km: float
    p_seconds: float
    s_seconds: float
    method_used: str


class TravelTimeCalculator(ABC):
    """走時計算の差し替え可能インターフェース。"""

    @abstractmethod
    def calculate(self, epicentral_dist_km: float, depth_km: float) -> TravelTimeResult:
        """震央距離 (km) と震源深さ (km) から P 波・S 波走時（秒）を返す。"""


class SimpleVelocityTravelTimeCalculator(TravelTimeCalculator):
    """震源距離 ÷ 一定速度（Vp / Vs）によるフォールバック・単純近似モデル。"""

    def __init__(self, vp_km_s: float = 6.0, vs_km_s: float = 3.5) -> None:
        if vp_km_s <= 0 or vs_km_s <= 0:
            raise ValueError("Vp / Vs は正の値である必要があります")
        self.vp_km_s = vp_km_s
        self.vs_km_s = vs_km_s

    def calculate(self, epicentral_dist_km: float, depth_km: float) -> TravelTimeResult:
        dist = 0.0 if not math.isfinite(epicentral_dist_km) else max(0.0, epicentral_dist_km)
        depth = 0.0 if not math.isfinite(depth_km) else max(0.0, depth_km)
        hypo = math.hypot(dist, depth)
        return TravelTimeResult(
            epicentral_distance_km=dist,
            hypocentral_distance_km=hypo,
            p_seconds=hypo / self.vp_km_s,
            s_seconds=hypo / self.vs_km_s,
            method_used="simple",
        )


class Jma2001TravelTimeCalculator(TravelTimeCalculator):
    """JMA2001 標準走時表（上野ほか 2002）による双線形補間計算機。

    表の範囲（深さ 0..700 km, 震央距離 0..2000 km）外では単純速度近似へフォールバックする。
    """

    def __init__(self, table_path: Path, fallback: SimpleVelocityTravelTimeCalculator) -> None:
        self.table_path = table_path
        self.fallback = fallback
        self._depths: list[int] = []
        # depth -> (dists_list, p_ms_list, s_ms_list)
        self._rows: dict[int, tuple[list[int], list[int], list[int]]] = {}
        self._max_dist_km: float = 0.0
        self._load(table_path)

    def _load(self, path: Path) -> None:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as f:
            raw = json.load(f)

        self._depths = sorted(int(d) for d in raw["depths_km"])
        table = raw["table"]
        for d in self._depths:
            entries = table[str(d)]
            dists = [int(e[0]) for e in entries]
            p_ms = [int(e[1]) for e in entries]
            s_ms = [int(e[2]) for e in entries]
            self._rows[d] = (dists, p_ms, s_ms)
            if dists and dists[-1] > self._max_dist_km:
                self._max_dist_km = float(dists[-1])

        logger.info(
            "JMA2001 走時表をロードしました: %s (深さ %d..%d km / %d 層, 最大距離 %.0f km)",
            path,
            self._depths[0],
            self._depths[-1],
            len(self._depths),
            self._max_dist_km,
        )

    def _interp_at_depth(self, depth: int, dist_km: float) -> tuple[float, float]:
        dists, p_ms, s_ms = self._rows[depth]
        if dist_km <= dists[0]:
            return p_ms[0] / 1000.0, s_ms[0] / 1000.0
        if dist_km >= dists[-1]:
            return p_ms[-1] / 1000.0, s_ms[-1] / 1000.0

        idx = bisect.bisect_right(dists, dist_km)
        d0, d1 = dists[idx - 1], dists[idx]
        ratio = (dist_km - d0) / (d1 - d0)
        p_sec = (p_ms[idx - 1] + (p_ms[idx] - p_ms[idx - 1]) * ratio) / 1000.0
        s_sec = (s_ms[idx - 1] + (s_ms[idx] - s_ms[idx - 1]) * ratio) / 1000.0
        return p_sec, s_sec

    def calculate(self, epicentral_dist_km: float, depth_km: float) -> TravelTimeResult:
        dist = 0.0 if not math.isfinite(epicentral_dist_km) else max(0.0, epicentral_dist_km)
        depth = 0.0 if not math.isfinite(depth_km) else max(0.0, depth_km)
        hypo = math.hypot(dist, depth)

        # JMA2001 表範囲外は単純近似にフォールバック
        if dist > self._max_dist_km or depth > self._depths[-1]:
            return self.fallback.calculate(dist, depth)

        idx = bisect.bisect_right(self._depths, depth)
        if idx == 0:
            p_sec, s_sec = self._interp_at_depth(self._depths[0], dist)
        elif idx >= len(self._depths):
            p_sec, s_sec = self._interp_at_depth(self._depths[-1], dist)
        else:
            z0 = self._depths[idx - 1]
            z1 = self._depths[idx]
            if depth == z0:
                p_sec, s_sec = self._interp_at_depth(z0, dist)
            else:
                p0, s0 = self._interp_at_depth(z0, dist)
                p1, s1 = self._interp_at_depth(z1, dist)
                ratio = (depth - z0) / (z1 - z0)
                p_sec = p0 + (p1 - p0) * ratio
                s_sec = s0 + (s1 - s0) * ratio

        return TravelTimeResult(
            epicentral_distance_km=dist,
            hypocentral_distance_km=hypo,
            p_seconds=p_sec,
            s_seconds=s_sec,
            method_used="jma2001",
        )


def create_travel_time_calculator(cfg: BridgeConfig) -> TravelTimeCalculator:
    """設定に応じて走時計算モジュールを生成する。"""
    simple = SimpleVelocityTravelTimeCalculator(
        vp_km_s=cfg.travel_time.simple_vp_km_s,
        vs_km_s=cfg.travel_time.simple_vs_km_s,
    )
    if cfg.travel_time.method == "simple":
        logger.info(
            "単純速度近似走時モデルを使用します (Vp=%.2f km/s, Vs=%.2f km/s)",
            simple.vp_km_s,
            simple.vs_km_s,
        )
        return simple

    table_path = cfg.resolve_resource_path(cfg.travel_time.table_path)
    if not table_path.exists():
        logger.warning(
            "JMA2001 走時表が見つかりません (%s)。単純速度近似へフォールバックします。",
            table_path,
        )
        return simple
    return Jma2001TravelTimeCalculator(table_path=table_path, fallback=simple)
