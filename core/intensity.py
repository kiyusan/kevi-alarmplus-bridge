"""観測地点の推定震度算出モジュール（司・翠川 1999 距離減衰式＋翠川ほか 1999 計測震度変換）。"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .config import IntensityPolicyConfig, ObservationPointConfig
from .models import KeviEewEvent, intensity_code_from_instrumental


AUTO_INTRASLAB_MIN_DEPTH_KM = 60.0
AUTO_INTRASLAB_CORRECTION_D = 0.12


@dataclass(frozen=True)
class IntensityEstimate:
    intensity_code: int  # 0..9 (または -1=不明)
    instrumental_intensity: float | None
    pgv_surface_cm_s: float | None
    method: str  # "si_midorikawa_1999", "plum_fallback_near", "plum_fallback_far", "cancel"


def resolve_fault_type_correction_d(fault_type_correction_d: float | str, depth_km: float) -> float:
    """断層タイプ補正項 d を実数値へ解決する。

    - "auto": 司・翠川（1999）スラブ内地震補正にならい、深さ >= 60 km で +0.12、未満で 0.0
    - 数値（または数値文字列）: 指定値をそのまま返す（後方互換）
    """
    if isinstance(fault_type_correction_d, bool):
        raise ValueError("fault_type_correction_d に真偽値は指定できません")
    if isinstance(fault_type_correction_d, str):
        token = fault_type_correction_d.strip().lower()
        if token == "auto":
            return AUTO_INTRASLAB_CORRECTION_D if depth_km >= AUTO_INTRASLAB_MIN_DEPTH_KM else 0.0
        try:
            val = float(token)
        except ValueError as exc:
            raise ValueError(
                f"fault_type_correction_d は数値または 'auto' を指定してください: {fault_type_correction_d!r}"
            ) from exc
    elif isinstance(fault_type_correction_d, (int, float)):
        val = float(fault_type_correction_d)
    else:
        raise ValueError(
            f"fault_type_correction_d は数値または 'auto' を指定してください: {fault_type_correction_d!r}"
        )
    if not math.isfinite(val):
        raise ValueError(f"fault_type_correction_d は有限値である必要があります: {fault_type_correction_d!r}")
    return val


def estimate_pgv_and_intensity_si_midorikawa(
    magnitude_jma: float,
    epicentral_dist_km: float,
    depth_km: float,
    site_amplification_arv: float = 1.4,
    fault_type_correction_d: float | str = 0.0,
) -> tuple[float, float]:
    """司・翠川（1999）距離減衰式＋翠川ほか（1999）換算式で地表面 PGV (cm/s) と計測震度を算出する。

    計算手順（気象庁 EEW 標準モデル準拠）:
      1. Mw = Mj - 0.171
      2. 断層長 L = 10^(0.5*Mw - 1.85), 等価断層距離 x = max(3.0, sqrt(Δ^2 + D^2) - L/2)
      3. d = "auto" 時は深さ >= 60km で +0.12（スラブ内地震補正）、未満で 0.0
      4. log10(PGVb600) = 0.58*Mw + 0.0038*min(D, 200) + d - 1.29
                          - log10(x + 0.0028 * 10^(0.50*Mw)) - 0.002*x
      5. PGVb400 = 1.31 * PGVb600, PGVs = PGVb400 * ARV
      6. I = 2.68 + 1.72 * log10(PGVs)
    """
    mw = magnitude_jma - 0.171
    depth_clamped = max(0.0, min(depth_km, 200.0))
    d_val = resolve_fault_type_correction_d(fault_type_correction_d, depth_km)
    hypo_dist = math.hypot(max(0.0, epicentral_dist_km), max(0.0, depth_km))
    fault_length = 10.0 ** (0.5 * mw - 1.85)
    x_eq = max(3.0, hypo_dist - 0.5 * fault_length)

    log_pgv_b600 = (
        0.58 * mw
        + 0.0038 * depth_clamped
        + d_val
        - 1.29
        - math.log10(x_eq + 0.0028 * (10.0 ** (0.50 * mw)))
        - 0.002 * x_eq
    )
    pgv_b600 = 10.0 ** log_pgv_b600
    pgv_b400 = 1.31 * pgv_b600
    pgv_surface = max(1e-6, pgv_b400 * site_amplification_arv)

    instr = 2.68 + 1.72 * math.log10(pgv_surface)
    instr = max(-1.0, min(7.5, instr))
    return pgv_surface, instr


def estimate_site_intensity(
    event: KeviEewEvent,
    epicentral_dist_km: float | None,
    effective_depth_km: float,
    obs_cfg: ObservationPointConfig,
    policy_cfg: IntensityPolicyConfig,
) -> IntensityEstimate:
    """KEVi イベントから観測地点の推定震度コードを算出する。

    PLUM 法などの仮定震源要素（IsTemporaryEpicenter=True または M<=1.0）や震源情報欠損時は、
    震央距離が plum_fallback_radius_km 以内であれば安全側フォールバックとして KEVi 最大震度を採用し、
    遠方であれば過検知防止のため震度1未満 (0) とする。
    """
    if event.is_cancelled:
        return IntensityEstimate(
            intensity_code=-1,
            instrumental_intensity=None,
            pgv_surface_cm_s=None,
            method="cancel",
        )

    is_plum_or_missing = (
        event.is_temporary_epicenter
        or event.magnitude is None
        or event.magnitude <= 1.0
        or epicentral_dist_km is None
    )

    if is_plum_or_missing:
        if epicentral_dist_km is None or epicentral_dist_km <= policy_cfg.plum_fallback_radius_km:
            if event.max_intensity_code >= 0:
                fallback_code = event.max_intensity_code
            elif event.is_warning:
                fallback_code = 5  # 警報かつ震度不明時は安全側で5弱
            else:
                fallback_code = 0
            return IntensityEstimate(
                intensity_code=fallback_code,
                instrumental_intensity=None,
                pgv_surface_cm_s=None,
                method="plum_fallback_near",
            )
        return IntensityEstimate(
            intensity_code=0,
            instrumental_intensity=None,
            pgv_surface_cm_s=None,
            method="plum_fallback_far",
        )

    assert event.magnitude is not None and epicentral_dist_km is not None
    pgv_s, instr = estimate_pgv_and_intensity_si_midorikawa(
        magnitude_jma=event.magnitude,
        epicentral_dist_km=epicentral_dist_km,
        depth_km=effective_depth_km,
        site_amplification_arv=obs_cfg.site_amplification_arv,
        fault_type_correction_d=obs_cfg.fault_type_correction_d,
    )
    code = intensity_code_from_instrumental(instr)
    return IntensityEstimate(
        intensity_code=code,
        instrumental_intensity=instr,
        pgv_surface_cm_s=pgv_s,
        method="si_midorikawa_1999",
    )
