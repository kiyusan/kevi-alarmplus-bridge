"""KEVi EewEvent JSON モデルおよび震度・日時ユーティリティ。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

JST = timezone(timedelta(hours=9))

# KEVi JmaIntensity (camelCase) -> アラーム+ 震度コード (-1, 0..9)
KEVI_INTENSITY_TO_CODE: dict[str, int] = {
    "unknown": -1,
    "error": -1,
    "int0": 0,
    "int1": 1,
    "int2": 2,
    "int3": 3,
    "int4": 4,
    "int5lower": 5,
    "int5upper": 6,
    "int6lower": 7,
    "int6upper": 8,
    "int7": 9,
}

# 震度コード (0..9) -> 全角震度表記
CODE_TO_FULLWIDTH: dict[int, str] = {
    0: "１未満",
    1: "１",
    2: "２",
    3: "３",
    4: "４",
    5: "５弱",
    6: "５強",
    7: "６弱",
    8: "６強",
    9: "７",
}

CODE_TO_SHORT_NAME: dict[int, str] = {
    -1: "不明",
    0: "1未満",
    1: "1",
    2: "2",
    3: "3",
    4: "4",
    5: "5弱",
    6: "5強",
    7: "6弱",
    8: "6強",
    9: "7",
}

# .NET DateTime が7桁小数秒を出すケースに対応するための正規表現
_FRAC_RE = re.compile(r"(\.\d{6})\d+")


def parse_kevi_datetime(raw: str | None) -> datetime | None:
    """KEVi の ISO 8601 日時文字列を JST-aware datetime へ変換する。

    オフセット未付与（DateTimeKind.Unspecified）の場合は JST (+09:00) として解釈する。
    """
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    text = _FRAC_RE.sub(r"\1", text)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


def intensity_code_from_kevi(raw: str | None) -> int:
    if not raw or not isinstance(raw, str):
        return -1
    return KEVI_INTENSITY_TO_CODE.get(raw.strip().lower(), -1)


def intensity_code_from_instrumental(instr: float) -> int:
    """計測震度（浮動小数点）を気象庁震度階級に基づく震度コード (0..9) へ変換する。"""
    if instr < 0.5:
        return 0
    if instr < 1.5:
        return 1
    if instr < 2.5:
        return 2
    if instr < 3.5:
        return 3
    if instr < 4.5:
        return 4
    if instr < 5.0:
        return 5
    if instr < 5.5:
        return 6
    if instr < 6.0:
        return 7
    if instr < 6.5:
        return 8
    return 9


@dataclass(frozen=True)
class KeviEewEvent:
    event_type: str
    event_id: str
    event_sub_type: str
    eew_id: str
    eew_source: str
    serial_no: int
    occurrence_at: datetime | None
    announced_at: datetime | None
    intensity_raw: str
    max_intensity_code: int
    is_intensity_over: bool
    epicenter_place_name: str | None
    latitude: float | None
    longitude: float | None
    magnitude: float | None
    depth_km: int | None
    is_temporary_epicenter: bool
    is_warning: bool
    is_final: bool
    is_cancelled: bool
    is_true_cancelled: bool
    is_replay: bool
    is_training: bool
    is_test: bool

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> "KeviEewEvent":
        if not isinstance(data, dict):
            raise ValueError("JSON ルートはオブジェクトである必要があります")

        event_type = str(data.get("EventType") or "")
        if event_type and event_type != "Eew":
            raise ValueError(f"非対応の EventType です: {event_type!r}")

        eew_id = str(data.get("EewId") or "").strip()
        if not eew_id:
            raise ValueError("EewId が空または欠落しています")

        loc = data.get("EpicenterLocation")
        lat: float | None = None
        lon: float | None = None
        if isinstance(loc, dict):
            raw_lat = loc.get("Latitude")
            raw_lon = loc.get("Longitude")
            if raw_lat is not None and raw_lon is not None:
                try:
                    lat_f = float(raw_lat)
                    lon_f = float(raw_lon)
                    if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
                        lat = lat_f
                        lon = lon_f
                except (TypeError, ValueError):
                    pass

        mag: float | None = None
        if data.get("Magnitude") is not None:
            try:
                mag = float(data["Magnitude"])
            except (TypeError, ValueError):
                mag = None

        depth: int | None = None
        if data.get("Depth") is not None:
            try:
                depth = int(data["Depth"])
            except (TypeError, ValueError):
                depth = None

        try:
            serial_no = int(data.get("SerialNo") or 0)
        except (TypeError, ValueError):
            serial_no = 0

        intensity_raw = str(data.get("Intensity") or "unknown")
        sub_type = str(data.get("EventSubType") or "")

        is_cancelled = bool(data.get("IsCancelled", False)) or sub_type.lower() in ("cancel", "cancelwarning")
        is_final = bool(data.get("IsFinal", False)) or sub_type.lower() == "final"

        place_raw = data.get("EpicenterPlaceName")
        place = str(place_raw).strip() if place_raw is not None and str(place_raw).strip() else None

        announced_at: datetime | None = None
        for key in ("AnnouncedAt", "AnnouncedTime", "ReportedAt", "ReportTime", "EventedAt"):
            if data.get(key) is not None:
                announced_at = parse_kevi_datetime(data.get(key))
                if announced_at is not None:
                    break

        return cls(
            event_type=event_type or "Eew",
            event_id=str(data.get("EventId") or ""),
            event_sub_type=sub_type,
            eew_id=eew_id,
            eew_source=str(data.get("EewSource") or ""),
            serial_no=serial_no,
            occurrence_at=parse_kevi_datetime(data.get("OccurrenceAt")),
            announced_at=announced_at,
            intensity_raw=intensity_raw,
            max_intensity_code=intensity_code_from_kevi(intensity_raw),
            is_intensity_over=bool(data.get("IsIntensityOver", False)),
            epicenter_place_name=place,
            latitude=lat,
            longitude=lon,
            magnitude=mag,
            depth_km=depth,
            is_temporary_epicenter=bool(data.get("IsTemporaryEpicenter") or False),
            is_warning=bool(data.get("IsWarning", False)),
            is_final=is_final,
            is_cancelled=is_cancelled,
            is_true_cancelled=bool(data.get("IsTrueCancelled", False)),
            is_replay=bool(data.get("IsReplay", False)),
            is_training=bool(data.get("IsTraining", False)),
            is_test=bool(data.get("IsTest", False)),
        )
