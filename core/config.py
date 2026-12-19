"""外部設定ファイル (config.json) の読み込み・バリデーション。"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import get_app_dir, get_bundle_dir, is_frozen


CONFIG_NOT_FOUND_MESSAGE = (
    "config.json が見つかりません。"
    "config.example.json を config.json にコピーし、"
    "observation_point（name / latitude / longitude）を自分の観測地点に合わせて設定してください。"
)


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    webhook_path: str = "/kevi/eew"
    health_path: str = "/health"


@dataclass
class ObservationPointConfig:
    name: str = ""
    latitude: float | None = None
    longitude: float | None = None
    site_amplification_arv: float = 1.4
    fault_type_correction_d: float | str = "auto"


@dataclass
class TravelTimeConfig:
    method: str = "jma2001"  # "jma2001" または "simple"
    table_path: str = "data/jma2001.json.gz"
    simple_vp_km_s: float = 6.0
    simple_vs_km_s: float = 3.5


@dataclass
class IntensityPolicyConfig:
    plum_fallback_radius_km: float = 150.0
    default_depth_km_when_unknown: int = 10


@dataclass
class AlarmPlusConfig:
    host: str = "127.0.0.1"
    port: int = 50001
    bind_ip: str | None = None
    timeout_seconds: float = 3.0
    min_intensity: int = 3  # 0=1未満, 1..4=震度1..4, 5=5弱, 6=5強, 7=6弱, 8=6強, 9=7
    warning_min_intensity: int = 1  # 警報フラグ時はこの推定震度以上なら転送
    always_forward_warning: bool = True
    announced_office: int = 3  # 3=東京
    epicenter_csv_path: str = "auto"


@dataclass
class EventPolicyConfig:
    allow_replay: bool = False
    replay_time_shift: bool = False
    allow_test: bool = True
    allow_training: bool = True
    bypass_threshold_for_test: bool = True
    test_fallback_lead_seconds: int = 15
    state_ttl_seconds: int = 1800


@dataclass
class Esp32Config:
    enabled: bool = False
    port: str = "COM3"
    baudrate: int = 9600
    timeout_seconds: float = 1.0
    write_timeout_seconds: float = 1.0
    reconnect_interval_seconds: float = 30.0
    command_on: str = "EMG_ON"
    command_off: str = "EMG_OFF"
    line_ending: str = "\n"
    min_intensity: int = 4  # 震度4以上で緊急一斉接点 ON（既定）
    hold_after_arrival_seconds: int = 30
    min_on_seconds: int = 20
    max_on_seconds: int = 180
    allow_test: bool = False
    allow_training: bool = False
    send_off_on_shutdown: bool = True


@dataclass
class LoggingConfig:
    level: str = "INFO"
    file_path: str = "logs/bridge.log"
    max_bytes: int = 5 * 1024 * 1024
    backup_count: int = 5
    console: bool = True


@dataclass
class BridgeConfig:
    server: ServerConfig = field(default_factory=ServerConfig)
    observation_point: ObservationPointConfig = field(default_factory=ObservationPointConfig)
    travel_time: TravelTimeConfig = field(default_factory=TravelTimeConfig)
    intensity_policy: IntensityPolicyConfig = field(default_factory=IntensityPolicyConfig)
    alarm_plus: AlarmPlusConfig = field(default_factory=AlarmPlusConfig)
    event_policy: EventPolicyConfig = field(default_factory=EventPolicyConfig)
    esp32: Esp32Config = field(default_factory=Esp32Config)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    base_dir: Path = field(default_factory=get_app_dir)
    bundle_dir: Path = field(default_factory=get_bundle_dir)

    def resolve_runtime_path(self, raw_path: str) -> Path:
        """config.json / logs / ローカル epicenter.csv 等の外部ファイルを EXE/設定基準で解決する。"""
        p = Path(raw_path)
        return p if p.is_absolute() else (self.base_dir / p)

    def resolve_resource_path(self, raw_path: str) -> Path:
        """jma2001.json.gz 等の同梱リソースを解決する（EXE 時は sys._MEIPASS 基準を優先）。"""
        p = Path(raw_path)
        if p.is_absolute():
            return p
        if is_frozen():
            bundled = self.bundle_dir / p
            if bundled.exists():
                return bundled
            return self.base_dir / p
        candidate = self.base_dir / p
        if candidate.exists():
            return candidate
        bundled = self.bundle_dir / p
        return bundled if bundled.exists() else candidate

    def resolve_path(self, raw_path: str) -> Path:
        """後方互換エイリアス（外部ファイル基準解決）。"""
        return self.resolve_runtime_path(raw_path)


def _merge_dataclass(dc_cls: type, data: Any, section_name: str) -> Any:
    if data is None:
        return dc_cls()
    if not isinstance(data, dict):
        raise ValueError(f"config.json の {section_name} セクションは JSON オブジェクトである必要があります")
    valid_keys = set(dc_cls.__dataclass_fields__.keys())
    filtered = {k: v for k, v in data.items() if k in valid_keys}
    return dc_cls(**filtered)


def load_config(config_path: str | Path) -> BridgeConfig:
    path = Path(config_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(CONFIG_NOT_FOUND_MESSAGE)

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    if not isinstance(raw, dict):
        raise ValueError("config.json のルートは JSON オブジェクトである必要があります")

    cfg = BridgeConfig(
        server=_merge_dataclass(ServerConfig, raw.get("server"), "server"),
        observation_point=_merge_dataclass(ObservationPointConfig, raw.get("observation_point"), "observation_point"),
        travel_time=_merge_dataclass(TravelTimeConfig, raw.get("travel_time"), "travel_time"),
        intensity_policy=_merge_dataclass(IntensityPolicyConfig, raw.get("intensity_policy"), "intensity_policy"),
        alarm_plus=_merge_dataclass(AlarmPlusConfig, raw.get("alarm_plus"), "alarm_plus"),
        event_policy=_merge_dataclass(EventPolicyConfig, raw.get("event_policy"), "event_policy"),
        esp32=_merge_dataclass(Esp32Config, raw.get("esp32"), "esp32"),
        logging=_merge_dataclass(LoggingConfig, raw.get("logging"), "logging"),
        base_dir=path.parent,
        bundle_dir=get_bundle_dir(),
    )
    validate_config(cfg)
    return cfg


def validate_config(cfg: BridgeConfig) -> None:
    if not (1 <= cfg.server.port <= 65535):
        raise ValueError(f"server.port が範囲外です: {cfg.server.port}")
    if not (1 <= cfg.alarm_plus.port <= 65535):
        raise ValueError(f"alarm_plus.port が範囲外です: {cfg.alarm_plus.port}")

    raw_lat = cfg.observation_point.latitude
    if raw_lat is None:
        raise ValueError(
            "config.json の observation_point.latitude が未設定または null です。"
            "観測地点の緯度（-90〜90）を設定してください。"
        )
    if isinstance(raw_lat, bool) or not isinstance(raw_lat, (int, float)) or not math.isfinite(raw_lat):
        raise ValueError(
            f"config.json の observation_point.latitude が不正です: {raw_lat!r}（-90〜90 の数値を設定してください）"
        )
    lat_f = float(raw_lat)
    if not (-90.0 <= lat_f <= 90.0):
        raise ValueError(
            f"config.json の observation_point.latitude が範囲外です: {lat_f}（-90〜90 の範囲で設定してください）"
        )
    cfg.observation_point.latitude = lat_f

    raw_lon = cfg.observation_point.longitude
    if raw_lon is None:
        raise ValueError(
            "config.json の observation_point.longitude が未設定または null です。"
            "観測地点の経度（-180〜180）を設定してください。"
        )
    if isinstance(raw_lon, bool) or not isinstance(raw_lon, (int, float)) or not math.isfinite(raw_lon):
        raise ValueError(
            f"config.json の observation_point.longitude が不正です: {raw_lon!r}（-180〜180 の数値を設定してください）"
        )
    lon_f = float(raw_lon)
    if not (-180.0 <= lon_f <= 180.0):
        raise ValueError(
            f"config.json の observation_point.longitude が範囲外です: {lon_f}（-180〜180 の範囲で設定してください）"
        )
    cfg.observation_point.longitude = lon_f

    raw_name = cfg.observation_point.name
    if isinstance(raw_name, str) and raw_name.strip():
        cfg.observation_point.name = raw_name.strip()
    else:
        cfg.observation_point.name = "観測地点"

    if (
        isinstance(cfg.observation_point.site_amplification_arv, bool)
        or not isinstance(cfg.observation_point.site_amplification_arv, (int, float))
        or not math.isfinite(cfg.observation_point.site_amplification_arv)
        or cfg.observation_point.site_amplification_arv <= 0
    ):
        raise ValueError("observation_point.site_amplification_arv は正の有限数である必要があります")
    cfg.observation_point.site_amplification_arv = float(cfg.observation_point.site_amplification_arv)
    raw_d = cfg.observation_point.fault_type_correction_d
    if isinstance(raw_d, bool):
        raise ValueError("observation_point.fault_type_correction_d は数値または 'auto' を指定してください")
    if isinstance(raw_d, str):
        if raw_d.strip().lower() == "auto":
            cfg.observation_point.fault_type_correction_d = "auto"
        else:
            raise ValueError(
                f"observation_point.fault_type_correction_d は数値または 'auto' を指定してください: {raw_d!r}"
            )
    elif isinstance(raw_d, (int, float)):
        if not math.isfinite(raw_d):
            raise ValueError(f"observation_point.fault_type_correction_d が有限値ではありません: {raw_d!r}")
        cfg.observation_point.fault_type_correction_d = float(raw_d)
    else:
        raise ValueError(
            f"observation_point.fault_type_correction_d は数値または 'auto' を指定してください: {raw_d!r}"
        )
    if cfg.travel_time.method not in ("jma2001", "simple"):
        raise ValueError(f"travel_time.method は 'jma2001' または 'simple' を指定してください: {cfg.travel_time.method}")
    if not (-1 <= cfg.alarm_plus.min_intensity <= 9):
        raise ValueError(f"alarm_plus.min_intensity が範囲外です (-1..9): {cfg.alarm_plus.min_intensity}")
    if not (0 <= cfg.esp32.min_intensity <= 9):
        raise ValueError(f"esp32.min_intensity が範囲外です (0..9): {cfg.esp32.min_intensity}")
    if cfg.esp32.max_on_seconds < cfg.esp32.min_on_seconds:
        raise ValueError("esp32.max_on_seconds は min_on_seconds 以上である必要があります")
