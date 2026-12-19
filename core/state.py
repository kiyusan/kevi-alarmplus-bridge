"""地震ID・報番号の状態管理、重複排除、発報判定、TTL自動クリーンアップ。"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from .config import BridgeConfig
from .epicenter import EpicenterMapper
from .intensity import IntensityEstimate, estimate_site_intensity
from .models import CODE_TO_SHORT_NAME, JST, KeviEewEvent
from .travel_time import TravelTimeCalculator, TravelTimeResult, epicentral_distance_km

logger = logging.getLogger(__name__)


def _eew_id_to_uint64(eew_id: str, fallback_time: datetime) -> int:
    digits = "".join(ch for ch in eew_id if ch.isdigit())
    if digits:
        val = int(digits)
        if 0 < val <= 0xFFFFFFFFFFFFFFFF:
            return val
    # 非数字IDのフォールバック（同一 eew_id 文字列なら常に同一の14桁級 uint64 になるよう決定的に生成）
    h = int.from_bytes(hashlib.sha256(eew_id.encode("utf-8")).digest()[:6], "big")
    return 90000000000000 + (h % 999999999999)


@dataclass
class EarthquakeRecord:
    eew_id: str
    eq_id_uint64: int
    last_serial: int
    last_fingerprint: tuple
    notified_alarm_plus: bool = False
    triggered_esp32: bool = False
    is_final: bool = False
    is_cancelled: bool = False
    last_arrive_time: datetime | None = None
    last_obs_time: datetime | None = None
    replay_time_offset: timedelta | None = None
    last_center_code: int | None = None
    last_lat: float | None = None
    last_lon: float | None = None
    last_magnitude: float | None = None
    last_depth_km: int | None = None
    updated_monotonic: float = 0.0


@dataclass(frozen=True)
class AlarmDispatchPayload:
    eew_id: str
    eq_id_uint64: int
    report_no: int
    obs_time: datetime
    announced_time: datetime
    arrive_time: datetime
    guess_intensity_code: int  # -1 (キャンセル等) または 0..9
    max_intensity_code: int  # -1 または 0..9
    center_code: int | None
    center_lat: float | None
    center_lon: float | None
    magnitude: float | None
    depth_km: int | None
    home_name: str
    announced_office: int
    is_final: bool
    is_cancel: bool
    is_wni_training: bool
    is_jma_training: bool


@dataclass(frozen=True)
class ProcessingDecision:
    action: Literal["forward", "drop"]
    reason: str
    eew_id: str
    serial_no: int
    estimated_intensity_code: int
    instrumental_intensity: float | None
    epicentral_dist_km: float | None
    travel_time: TravelTimeResult | None
    arrive_time: datetime | None
    alarm_payload: AlarmDispatchPayload | None
    esp32_action: Literal["none", "on", "off"]


class BridgeProcessor:
    """KEVi イベントの計算・状態遷移・転送判定を一元管理するスレッドセーフ処理器。"""

    def __init__(
        self,
        cfg: BridgeConfig,
        travel_time_calc: TravelTimeCalculator,
        epicenter_mapper: EpicenterMapper,
    ) -> None:
        self.cfg = cfg
        self.travel_time_calc = travel_time_calc
        self.epicenter_mapper = epicenter_mapper
        self._lock = threading.Lock()
        self._records: dict[str, EarthquakeRecord] = {}

    def prune_expired(self, now_mono: float | None = None) -> int:
        """TTL を超過した古い地震レコードを破棄してメモリ増加を防ぐ。"""
        now_m = time.monotonic() if now_mono is None else now_mono
        ttl = float(self.cfg.event_policy.state_ttl_seconds)
        with self._lock:
            expired = [eid for eid, rec in self._records.items() if (now_m - rec.updated_monotonic) > ttl]
            for eid in expired:
                del self._records[eid]
            return len(expired)

    def active_count(self) -> int:
        with self._lock:
            return len(self._records)

    def process_event(
        self,
        event: KeviEewEvent,
        now: datetime | None = None,
    ) -> ProcessingDecision:
        now_jst = datetime.now(JST) if now is None else now.astimezone(JST)
        now_mono = time.monotonic()
        self.prune_expired(now_mono)

        # 1. リプレイ・テスト・訓練のポリシーチェック
        if event.is_replay and not self.cfg.event_policy.allow_replay:
            return self._drop(event, "replay_ignored")
        if event.is_test and not self.cfg.event_policy.allow_test:
            return self._drop(event, "test_ignored")
        if event.is_training and not self.cfg.event_policy.allow_training:
            return self._drop(event, "training_ignored")

        # 2. 震央距離・走時・到達予想時刻の算出
        obs_cfg = self.cfg.observation_point
        dist_km: float | None = None
        tt_result: TravelTimeResult | None = None
        effective_depth = (
            float(event.depth_km)
            if (event.depth_km is not None and event.depth_km >= 0)
            else float(self.cfg.intensity_policy.default_depth_km_when_unknown)
        )

        if (
            event.latitude is not None
            and event.longitude is not None
            and obs_cfg.latitude is not None
            and obs_cfg.longitude is not None
        ):
            dist_km = epicentral_distance_km(
                event.latitude,
                event.longitude,
                obs_cfg.latitude,
                obs_cfg.longitude,
            )
            tt_result = self.travel_time_calc.calculate(dist_km, effective_depth)

        # 発生時刻・到達予想時刻の決定
        obs_time = event.occurrence_at if event.occurrence_at is not None else now_jst
        arrive_time: datetime | None = None
        if tt_result is not None and event.occurrence_at is not None:
            arrive_time = obs_time + timedelta(seconds=tt_result.s_seconds)

        # 3. 観測地点の推定震度算出（司・翠川 1999 ＋ PLUM 安全側フォールバック）
        est: IntensityEstimate = estimate_site_intensity(
            event=event,
            epicentral_dist_km=dist_km,
            effective_depth_km=effective_depth,
            obs_cfg=obs_cfg,
            policy_cfg=self.cfg.intensity_policy,
        )
        guess_code = est.intensity_code

        # KEVi「テスト実行」ボタン（地球全域ランダム座標）向けの疎通確認補正
        # ※ send_drill.py 等のリアル座標訓練（EewSource="強震モニタ"）では通常通りの距離減衰・しきい値判定を適用する
        is_kevi_test_button = event.is_test and event.eew_source == "ワークフローのテストボタン"
        if is_kevi_test_button and not event.is_cancelled and self.cfg.event_policy.bypass_threshold_for_test:
            if dist_km is None or dist_km > 2000.0:
                arrive_time = now_jst + timedelta(seconds=self.cfg.event_policy.test_fallback_lead_seconds)
                if guess_code < self.cfg.alarm_plus.min_intensity:
                    guess_code = max(event.max_intensity_code, self.cfg.alarm_plus.min_intensity)

        # 震央コード逆引き
        center_code = self.epicenter_mapper.lookup(event.epicenter_place_name)

        # 4. 状態管理（排他制御）・重複排除・続報／キャンセル／しきい値判定
        with self._lock:
            rec = self._records.get(event.eew_id)
            eq_id_u64 = rec.eq_id_uint64 if rec is not None else _eew_id_to_uint64(event.eew_id, now_jst)

            # キャンセル報等で震源や到達時刻が欠損している場合、過去の同地震レコードから補完
            if rec is not None:
                if arrive_time is None and rec.last_arrive_time is not None:
                    arrive_time = rec.last_arrive_time
                if event.occurrence_at is None and rec.last_obs_time is not None:
                    obs_time = rec.last_obs_time
                if center_code is None and rec.last_center_code is not None:
                    center_code = rec.last_center_code

            if arrive_time is None:
                arrive_time = now_jst

            effective_lat = event.latitude if event.latitude is not None else (rec.last_lat if rec else None)
            effective_lon = event.longitude if event.longitude is not None else (rec.last_lon if rec else None)
            effective_mag = event.magnitude if event.magnitude is not None else (rec.last_magnitude if rec else None)
            effective_depth_xml = (
                event.depth_km if event.depth_km is not None else (rec.last_depth_km if rec else None)
            )

            # 既にキャンセル済みの地震への後続非キャンセル報は破棄
            if rec is not None and rec.is_cancelled:
                rec.updated_monotonic = now_mono
                return self._drop(event, "already_cancelled", guess_code, est.instrumental_intensity, dist_km, tt_result, arrive_time)

            # 報番号が巻き戻った古いイベントは破棄（キャンセル報を除く）
            if rec is not None and not event.is_cancelled and event.serial_no > 0 and event.serial_no < rec.last_serial:
                return self._drop(event, f"stale_serial({event.serial_no}<{rec.last_serial})", guess_code, est.instrumental_intensity, dist_km, tt_result, arrive_time)

            # 同一報番号での重複発火判定（KEVi の複数トリガー条件同時発火対策）
            arrive_bucket = int(arrive_time.timestamp() // 2)  # 2秒以上の到達時刻変化を有意とみなす
            fingerprint = (
                event.serial_no,
                event.is_final,
                event.is_cancelled,
                event.is_warning,
                guess_code,
                event.max_intensity_code,
                round(effective_mag, 1) if effective_mag is not None else None,
                effective_depth_xml,
                center_code,
                arrive_bucket,
            )
            if rec is not None and event.serial_no == rec.last_serial:
                upgraded = (
                    (event.is_cancelled and not rec.is_cancelled)
                    or (event.is_final and not rec.is_final)
                    or event.event_sub_type.lower() == "updatewithmoreaccurate"
                )
                if not upgraded and fingerprint == rec.last_fingerprint:
                    rec.updated_monotonic = now_mono
                    return self._drop(event, "duplicate_report", guess_code, est.instrumental_intensity, dist_km, tt_result, arrive_time)

            # 転送対象の report_no（強震モニタ欠損で 0 の場合もアラーム+ には 1 以上を渡す）
            if event.serial_no > 0:
                report_no = event.serial_no
            elif rec is not None:
                report_no = rec.last_serial + (1 if event.is_cancelled else 0)
            else:
                report_no = 1

            # アラーム+ 転送しきい値判定
            already_notified = rec.notified_alarm_plus if rec is not None else False
            if event.is_cancelled:
                should_forward_alarm = already_notified
            else:
                meets_normal = guess_code >= self.cfg.alarm_plus.min_intensity
                meets_warning = (
                    self.cfg.alarm_plus.always_forward_warning
                    and event.is_warning
                    and guess_code >= self.cfg.alarm_plus.warning_min_intensity
                )
                meets_test = is_kevi_test_button and self.cfg.event_policy.bypass_threshold_for_test
                should_forward_alarm = already_notified or meets_normal or meets_warning or meets_test

            # ESP32 緊急一斉接点トリガー判定
            esp32_action: Literal["none", "on", "off"] = "none"
            already_esp32 = rec.triggered_esp32 if rec is not None else False
            if event.is_cancelled:
                if already_esp32:
                    esp32_action = "off"
            else:
                esp32_allowed_kind = (
                    not event.is_replay
                    and (not event.is_test or self.cfg.esp32.allow_test)
                    and (not event.is_training or self.cfg.esp32.allow_training)
                )
                if esp32_allowed_kind and (guess_code >= self.cfg.esp32.min_intensity or already_esp32):
                    esp32_action = "on"

            # レコード作成・更新
            if rec is None:
                rec = EarthquakeRecord(
                    eew_id=event.eew_id,
                    eq_id_uint64=eq_id_u64,
                    last_serial=max(event.serial_no, report_no),
                    last_fingerprint=fingerprint,
                )
                self._records[event.eew_id] = rec
            else:
                rec.last_serial = max(rec.last_serial, event.serial_no)
                rec.last_fingerprint = fingerprint

            rec.is_final = rec.is_final or event.is_final
            rec.is_cancelled = rec.is_cancelled or event.is_cancelled
            rec.last_arrive_time = arrive_time
            rec.last_obs_time = obs_time
            rec.last_center_code = center_code
            rec.last_lat = effective_lat
            rec.last_lon = effective_lon
            rec.last_magnitude = effective_mag
            rec.last_depth_km = effective_depth_xml
            rec.updated_monotonic = now_mono

            # KEVi リプレイ用時刻シフト（allow_replay=True かつ replay_time_shift=True かつ IsReplay=True のみ適用）
            # 初回受信時のオフセットを地震レコードへ固定保持し、続報・キャンセル報にも同一オフセットを加算する
            dispatch_obs_time = obs_time
            dispatch_arrive_time = arrive_time
            if (
                event.is_replay
                and self.cfg.event_policy.allow_replay
                and self.cfg.event_policy.replay_time_shift
            ):
                if rec.replay_time_offset is None:
                    ref_time = event.announced_at if event.announced_at is not None else event.occurrence_at
                    if ref_time is not None:
                        rec.replay_time_offset = now_jst - ref_time
                        logger.info(
                            "リプレイ時刻シフトを適用します: EqID=%s ref=%s offset=%+.1fs",
                            event.eew_id,
                            "AnnouncedAt" if event.announced_at is not None else "OriginTime",
                            rec.replay_time_offset.total_seconds(),
                        )
                if rec.replay_time_offset is not None:
                    dispatch_obs_time = obs_time + rec.replay_time_offset
                    dispatch_arrive_time = arrive_time + rec.replay_time_offset

            if not should_forward_alarm and esp32_action == "none":
                return self._drop(
                    event,
                    f"below_threshold(guess={CODE_TO_SHORT_NAME.get(guess_code, str(guess_code))}<min={CODE_TO_SHORT_NAME.get(self.cfg.alarm_plus.min_intensity, str(self.cfg.alarm_plus.min_intensity))})",
                    guess_code,
                    est.instrumental_intensity,
                    dist_km,
                    tt_result,
                    dispatch_arrive_time,
                )

            if should_forward_alarm:
                rec.notified_alarm_plus = True
            if esp32_action == "on":
                rec.triggered_esp32 = True
            elif esp32_action == "off":
                rec.triggered_esp32 = False

            # 最大震度整合性（推定震度 > 最大震度 の逆転を防止）
            if event.is_cancelled:
                max_code = -1
            else:
                max_code = max(event.max_intensity_code, guess_code) if guess_code >= 0 else event.max_intensity_code

            alarm_payload: AlarmDispatchPayload | None = None
            if should_forward_alarm:
                alarm_payload = AlarmDispatchPayload(
                    eew_id=event.eew_id,
                    eq_id_uint64=eq_id_u64,
                    report_no=report_no,
                    obs_time=dispatch_obs_time,
                    announced_time=now_jst,
                    arrive_time=dispatch_arrive_time,
                    guess_intensity_code=-1 if event.is_cancelled else guess_code,
                    max_intensity_code=max_code,
                    center_code=center_code,
                    center_lat=effective_lat,
                    center_lon=effective_lon,
                    magnitude=effective_mag,
                    depth_km=effective_depth_xml,
                    home_name=self.cfg.observation_point.name,
                    announced_office=self.cfg.alarm_plus.announced_office,
                    is_final=event.is_final or event.is_cancelled,
                    is_cancel=event.is_cancelled,
                    is_wni_training=event.is_test or event.is_replay,
                    is_jma_training=event.is_training,
                )

            reason = "cancel_forwarded" if event.is_cancelled else f"forwarded({est.method})"
            return ProcessingDecision(
                action="forward",
                reason=reason,
                eew_id=event.eew_id,
                serial_no=report_no,
                estimated_intensity_code=guess_code,
                instrumental_intensity=est.instrumental_intensity,
                epicentral_dist_km=dist_km,
                travel_time=tt_result,
                arrive_time=dispatch_arrive_time,
                alarm_payload=alarm_payload,
                esp32_action=esp32_action,
            )

    @staticmethod
    def _drop(
        event: KeviEewEvent,
        reason: str,
        guess_code: int = -1,
        instr: float | None = None,
        dist_km: float | None = None,
        tt: TravelTimeResult | None = None,
        arrive_time: datetime | None = None,
    ) -> ProcessingDecision:
        return ProcessingDecision(
            action="drop",
            reason=reason,
            eew_id=event.eew_id,
            serial_no=event.serial_no,
            estimated_intensity_code=guess_code,
            instrumental_intensity=instr,
            epicentral_dist_km=dist_km,
            travel_time=tt,
            arrive_time=arrive_time,
            alarm_payload=None,
            esp32_action="none",
        )
