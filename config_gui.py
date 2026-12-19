#!/usr/bin/env python3
"""KEVi ⇔ 緊急地震速報アラーム+ 常駐ブリッジ向け GUI 設定エディタ (config.json)。

Python 標準ライブラリ (tkinter / ttk) のみで動作し、config.json を安全に編集・保存します。
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import sys
import tempfile
import webbrowser
from pathlib import Path
from typing import Any

# スクリプト単体実行時でもリポジトリ直下の core パッケージを確実に解決する
if not getattr(sys, "frozen", False):
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))

from core.config import (
    AlarmPlusConfig,
    BridgeConfig,
    Esp32Config,
    EventPolicyConfig,
    IntensityPolicyConfig,
    LoggingConfig,
    ObservationPointConfig,
    ServerConfig,
    TravelTimeConfig,
    validate_config,
)
from core.paths import get_app_dir

APP_TITLE = "KEVi ⇔ アラーム+ ブリッジ 設定ツール"
JSHIS_URL = "https://www.j-shis.bosai.go.jp/map/"
GSI_MAP_URL = "https://maps.gsi.go.jp/"

SAVE_SUCCESS_MESSAGE = (
    "config.json を保存しました。\n"
    "\n"
    "連携を動かすには以下も必要です:\n"
    "・KEVi の「設定画面を開く」→「ワークフロー」で「新しいワークフローを作成」→「トリガー」に「（強震モニタ）緊急地震速報」を選択、"
    "その後、「アクション」の＋を押し「指定したURLに内容をPOST」を選択、その後 Webhook URL を設定して有効化\n"
    "・緊急地震速報アラーム+ の「各種設定」を開き（タスクバーの^を開き緊急地震速報アラーム＋を右クリック）"
    "『その他の設定（２）』で 「TCP 受信をオン」した後、サーバーアドレスとポートを入力\n"
    "・bridge_server.exe（または bridge_server_bg.exe）を起動／再起動"
)

KEVI_WEBHOOK_NOTICE = (
    "※ KEVi 側でも設定が必要です：KEVi のワークフロー設定で緊急地震速報受信時のアクションに "
    "Webhook を追加し、上の URL を貼り付けて有効にしてください。"
)

ALARM_PLUS_NOTICE = (
    "※ アラーム+ 側でも設定が必要です：緊急地震速報アラーム+ の『その他の設定（2）』で "
    "TCP 受信をオンにし、ポート番号を上の値（既定 50001）と一致させてください。"
)

REQUIRED_THREE_STEPS_TEXT = (
    "このツールで設定を保存しただけでは連携は動きません。以下の 3 点を確認してください。\n"
    "1. KEVi 側：ワークフローで上の Webhook URL を送信先にして有効化\n"
    "2. アラーム+ 側：『その他の設定（2）』で TCP 受信をオン（ポートを一致）\n"
    "3. ブリッジ起動：bridge_server.exe（または常駐版 bridge_server_bg.exe）を起動"
)

# 震度コード <-> コンボボックス表示ラベル
INTENSITY_CHOICES: list[tuple[int, str]] = [
    (0, "震度1未満 (0)"),
    (1, "震度1 (1)"),
    (2, "震度2 (2)"),
    (3, "震度3 (3)"),
    (4, "震度4 (4)"),
    (5, "震度5弱 (5)"),
    (6, "震度5強 (6)"),
    (7, "震度6弱 (7)"),
    (8, "震度6強 (8)"),
    (9, "震度7 (9)"),
]
CODE_TO_COMBO_LABEL: dict[int, str] = dict(INTENSITY_CHOICES)
COMBO_LABEL_TO_CODE: dict[str, int] = {label: code for code, label in INTENSITY_CHOICES}

LOG_LEVEL_CHOICES: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")
BAUDRATE_CHOICES: tuple[str, ...] = ("9600", "19200", "38400", "57600", "115200")


def default_config_template() -> dict[str, Any]:
    """config.example.json が無い場合の初期フォーム用テンプレート（東京サンプル既定値）。"""
    return {
        "server": {
            "host": "127.0.0.1",
            "port": 8765,
            "webhook_path": "/kevi/eew",
            "health_path": "/health",
        },
        "observation_point": {
            "name": "東京都千代田区（サンプル）",
            "latitude": 35.6812,
            "longitude": 139.7671,
            "site_amplification_arv": 1.4,
            "fault_type_correction_d": "auto",
        },
        "travel_time": {
            "method": "jma2001",
            "table_path": "data/jma2001.json.gz",
            "simple_vp_km_s": 6.0,
            "simple_vs_km_s": 3.5,
        },
        "intensity_policy": {
            "plum_fallback_radius_km": 150.0,
            "default_depth_km_when_unknown": 10,
        },
        "alarm_plus": {
            "host": "127.0.0.1",
            "port": 50001,
            "bind_ip": None,
            "timeout_seconds": 3.0,
            "min_intensity": 3,
            "warning_min_intensity": 1,
            "always_forward_warning": True,
            "announced_office": 3,
            "epicenter_csv_path": "auto",
        },
        "event_policy": {
            "allow_replay": False,
            "replay_time_shift": False,
            "allow_test": True,
            "allow_training": True,
            "bypass_threshold_for_test": True,
            "test_fallback_lead_seconds": 15,
            "state_ttl_seconds": 1800,
        },
        "esp32": {
            "enabled": False,
            "port": "COM3",
            "baudrate": 9600,
            "timeout_seconds": 1.0,
            "write_timeout_seconds": 1.0,
            "reconnect_interval_seconds": 30.0,
            "command_on": "EMG_ON",
            "command_off": "EMG_OFF",
            "line_ending": "\n",
            "min_intensity": 4,
            "hold_after_arrival_seconds": 30,
            "min_on_seconds": 20,
            "max_on_seconds": 180,
            "allow_test": False,
            "allow_training": False,
            "send_off_on_shutdown": True,
        },
        "logging": {
            "level": "INFO",
            "file_path": "logs/bridge.log",
            "max_bytes": 5242880,
            "backup_count": 5,
            "console": True,
        },
    }


def deep_merge_dict(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """既存キーを保持しながら辞書を再帰的にマージして新しい辞書を返す。"""
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge_dict(merged[key], val)
        else:
            merged[key] = copy.deepcopy(val)
    return merged


def _read_json_dict(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} のルートは JSON オブジェクトである必要があります。")
    return data


def load_template_defaults(base_dir: Path) -> tuple[dict[str, Any], str]:
    """初期値（config.example.json があれば優先、無ければ組み込み東京サンプル）を返す。"""
    base = default_config_template()
    example_path = base_dir / "config.example.json"
    if example_path.is_file():
        try:
            raw_ex = _read_json_dict(example_path)
            return deep_merge_dict(base, raw_ex), "config.example.json"
        except Exception:
            pass
    return base, "組み込み既定値"


def load_initial_config_dict(
    config_path: Path,
) -> tuple[dict[str, Any], dict[str, Any], str, str | None]:
    """GUI 起動時の初期表示データと既存生 JSON を読み込む。

    Returns:
        (form_data, existing_raw_for_merge, source_label, warning_message)
    """
    base_dir = config_path.parent
    template, tmpl_source = load_template_defaults(base_dir)

    if config_path.is_file():
        try:
            existing_raw = _read_json_dict(config_path)
            merged = deep_merge_dict(template, existing_raw)
            return merged, existing_raw, config_path.name, None
        except Exception as exc:
            warn = (
                f"既存の {config_path.name} を読み込めませんでした（{exc}）。\n"
                f"{tmpl_source} を初期値として表示します。"
            )
            return template, copy.deepcopy(template), tmpl_source, warn

    return template, copy.deepcopy(template), f"{tmpl_source}（新規作成）", None


def _parse_float(raw: Any, label: str) -> float:
    text = str(raw).strip() if raw is not None else ""
    if not text:
        raise ValueError(f"{label} を入力してください。")
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(f"{label} には数値を入力してください（入力値: {text!r}）。") from exc
    if not math.isfinite(val):
        raise ValueError(f"{label} には有限の数値を入力してください。")
    return val


def _parse_int(raw: Any, label: str) -> int:
    text = str(raw).strip() if raw is not None else ""
    if not text:
        raise ValueError(f"{label} を入力してください。")
    try:
        val = int(text)
    except ValueError as exc:
        raise ValueError(f"{label} には整数を入力してください（入力値: {text!r}）。") from exc
    return val


def _parse_intensity_code(raw: Any, label: str) -> int:
    if isinstance(raw, bool):
        raise ValueError(f"{label} の値が不正です。")
    if isinstance(raw, int):
        code = raw
    else:
        text = str(raw).strip()
        if text in COMBO_LABEL_TO_CODE:
            code = COMBO_LABEL_TO_CODE[text]
        else:
            code = _parse_int(text, label)
    if not (0 <= code <= 9):
        raise ValueError(f"{label} は 0〜9（震度1未満〜震度7）の範囲で選択してください。")
    return code


def _validate_via_core_config(merged: dict[str, Any], base_dir: Path) -> None:
    """bridge_server.py と同一の core.config.validate_config で最終整合性を検証する。"""

    def _build(dc_cls: type, section: str) -> Any:
        raw_sec = merged.get(section)
        if not isinstance(raw_sec, dict):
            return dc_cls()
        valid_keys = set(dc_cls.__dataclass_fields__.keys())
        return dc_cls(**{k: v for k, v in raw_sec.items() if k in valid_keys})

    cfg = BridgeConfig(
        server=_build(ServerConfig, "server"),
        observation_point=_build(ObservationPointConfig, "observation_point"),
        travel_time=_build(TravelTimeConfig, "travel_time"),
        intensity_policy=_build(IntensityPolicyConfig, "intensity_policy"),
        alarm_plus=_build(AlarmPlusConfig, "alarm_plus"),
        event_policy=_build(EventPolicyConfig, "event_policy"),
        esp32=_build(Esp32Config, "esp32"),
        logging=_build(LoggingConfig, "logging"),
        base_dir=base_dir,
    )
    validate_config(cfg)


def build_and_validate_config_dict(
    existing_raw: dict[str, Any] | None,
    form: dict[str, Any],
    *,
    base_dir: Path | None = None,
) -> dict[str, Any]:
    """フォーム入力値をバリデーションし、既存の config.json 辞書へ非破壊マージする。

    GUI で編集しないキー（travel_time, intensity_policy, logging.max_bytes や
    ユーザー独自キー等）は既存の値をそのまま保持します。
    """
    # --- タブ1: 観測地点 ---
    obs_name = str(form.get("obs_name", "")).strip()
    if not obs_name:
        raise ValueError("観測地点名（name）を入力してください。")

    lat = _parse_float(form.get("obs_latitude"), "緯度（latitude）")
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"緯度（latitude）は -90〜90 の範囲で入力してください（入力値: {lat}）。")

    lon = _parse_float(form.get("obs_longitude"), "経度（longitude）")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"経度（longitude）は -180〜180 の範囲で入力してください（入力値: {lon}）。")

    arv = _parse_float(form.get("obs_arv"), "地盤増幅率 ARV（site_amplification_arv）")
    if arv <= 0.0:
        raise ValueError(f"地盤増幅率 ARV は 0 より大きい数値を入力してください（入力値: {arv}）。")

    fault_auto = bool(form.get("obs_fault_d_auto", True))
    if fault_auto:
        fault_d: float | str = "auto"
    else:
        fault_d = _parse_float(form.get("obs_fault_d_manual"), "断層タイプ補正 d（手動値）")

    # --- タブ2: KEVi / アラーム+ ---
    srv_host = str(form.get("server_host", "")).strip()
    if not srv_host:
        raise ValueError("Webhook 待ち受けホスト（server.host）を入力してください。")

    srv_port = _parse_int(form.get("server_port"), "Webhook 待ち受けポート（server.port）")
    if not (1 <= srv_port <= 65535):
        raise ValueError(f"Webhook 待ち受けポートは 1〜65535 の範囲で入力してください（入力値: {srv_port}）。")

    webhook_path = str(form.get("server_webhook_path", "")).strip()
    if not webhook_path or not webhook_path.startswith("/"):
        raise ValueError("Webhook パス（server.webhook_path）は '/' から始まるパスを入力してください（例: /kevi/eew）。")

    alarm_host = str(form.get("alarm_host", "")).strip()
    if not alarm_host:
        raise ValueError("アラーム+ 接続先ホスト（alarm_plus.host）を入力してください。")

    alarm_port = _parse_int(form.get("alarm_port"), "アラーム+ 接続先ポート（alarm_plus.port）")
    if not (1 <= alarm_port <= 65535):
        raise ValueError(f"アラーム+ 接続先ポートは 1〜65535 の範囲で入力してください（入力値: {alarm_port}）。")

    min_intensity = _parse_intensity_code(form.get("alarm_min_intensity"), "アラーム+ 最小震度（min_intensity）")
    warning_min_intensity = _parse_intensity_code(
        form.get("alarm_warning_min_intensity"),
        "警報時最小震度（warning_min_intensity）",
    )
    always_forward_warning = bool(form.get("alarm_always_forward_warning", True))

    epicenter_csv_path = str(form.get("alarm_epicenter_csv_path", "")).strip() or "auto"

    # --- タブ3: 詳細・拡張 ---
    allow_test = bool(form.get("policy_allow_test", True))
    allow_training = bool(form.get("policy_allow_training", True))
    allow_replay = bool(form.get("policy_allow_replay", False))
    replay_time_shift = bool(form.get("policy_replay_time_shift", False))

    log_level = str(form.get("logging_level", "INFO")).strip().upper()
    if log_level not in LOG_LEVEL_CHOICES:
        raise ValueError(f"ログレベルは {', '.join(LOG_LEVEL_CHOICES)} から選択してください。")
    log_console = bool(form.get("logging_console", True))

    esp32_enabled = bool(form.get("esp32_enabled", False))
    esp32_port = str(form.get("esp32_port", "")).strip()
    if not esp32_port:
        if esp32_enabled:
            raise ValueError("ESP32 連携が有効のときは COM ポート（例: COM3）を入力してください。")
        esp32_port = "COM3"

    esp32_baudrate = _parse_int(form.get("esp32_baudrate"), "ESP32 ボーレート（esp32.baudrate）")
    if esp32_baudrate <= 0:
        raise ValueError(f"ESP32 ボーレートは正の整数を入力してください（入力値: {esp32_baudrate}）。")

    esp32_min_intensity = _parse_intensity_code(form.get("esp32_min_intensity"), "ESP32 最小震度（esp32.min_intensity）")

    # 既存設定をベースに非破壊マージ（未設定セクションはテンプレート既定値で補完）
    base = default_config_template()
    if isinstance(existing_raw, dict):
        merged = deep_merge_dict(base, existing_raw)
    else:
        merged = base

    updates: dict[str, Any] = {
        "server": {
            "host": srv_host,
            "port": srv_port,
            "webhook_path": webhook_path,
        },
        "observation_point": {
            "name": obs_name,
            "latitude": lat,
            "longitude": lon,
            "site_amplification_arv": arv,
            "fault_type_correction_d": fault_d,
        },
        "alarm_plus": {
            "host": alarm_host,
            "port": alarm_port,
            "min_intensity": min_intensity,
            "warning_min_intensity": warning_min_intensity,
            "always_forward_warning": always_forward_warning,
            "epicenter_csv_path": epicenter_csv_path,
        },
        "event_policy": {
            "allow_test": allow_test,
            "allow_training": allow_training,
            "allow_replay": allow_replay,
            "replay_time_shift": replay_time_shift,
        },
        "esp32": {
            "enabled": esp32_enabled,
            "port": esp32_port,
            "baudrate": esp32_baudrate,
            "min_intensity": esp32_min_intensity,
        },
        "logging": {
            "level": log_level,
            "console": log_console,
        },
    }
    merged = deep_merge_dict(merged, updates)
    _validate_via_core_config(merged, base_dir or get_app_dir())
    return merged


def save_config_dict(config_path: Path, data: dict[str, Any]) -> None:
    """UTF-8 / indent=2 / ensure_ascii=False で安全（原子的）に config.json を保存する。"""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".config_", suffix=".tmp", dir=str(config_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp_name, config_path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def resolve_setup_guide_path(base_dir: Path) -> Path:
    """実行ファイル（または config.json）と同階層の docs/setup_guide.md パスを返す。"""
    return base_dir / "docs" / "setup_guide.md"


def build_webhook_url(host: str, port: str, path: str) -> str:
    h = host.strip() or "127.0.0.1"
    p = port.strip() or "8765"
    w = path.strip() or "/kevi/eew"
    if not w.startswith("/"):
        w = "/" + w
    return f"http://{h}:{p}{w}"


def _enable_windows_dpi_awareness() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            import ctypes

            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


class ConfigEditorApp:
    """ttk.Notebook 3 タブ構成の config.json 設定 GUI。"""

    def __init__(self, root: Any, config_path: Path) -> None:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.filedialog = filedialog
        self.root = root
        self.config_path = config_path.resolve()

        self.root.title(APP_TITLE)
        self.root.minsize(680, 680)
        self.root.geometry("700x710")
        self.root.resizable(True, True)

        style = ttk.Style(self.root)
        for theme in ("vista", "xpnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
        default_font = ("Meiryo UI", 9) if sys.platform == "win32" else ("TkDefaultFont", 10)
        style.configure(".", font=default_font)
        style.configure("TLabelframe.Label", font=(default_font[0], default_font[1], "bold"))

        # 初期データ読み込み
        initial_data, existing_raw, source_label, warn_msg = load_initial_config_dict(self.config_path)
        self.existing_raw: dict[str, Any] = existing_raw

        # Tk 変数定義
        self.var_obs_name = tk.StringVar()
        self.var_obs_lat = tk.StringVar()
        self.var_obs_lon = tk.StringVar()
        self.var_obs_arv = tk.StringVar()
        self.var_obs_fault_auto = tk.BooleanVar()
        self.var_obs_fault_manual = tk.StringVar()

        self.var_srv_host = tk.StringVar()
        self.var_srv_port = tk.StringVar()
        self.var_srv_path = tk.StringVar()
        self.var_webhook_preview = tk.StringVar()

        self.var_alarm_host = tk.StringVar()
        self.var_alarm_port = tk.StringVar()
        self.var_alarm_min_int = tk.StringVar()
        self.var_alarm_warn_min_int = tk.StringVar()
        self.var_alarm_always_warn = tk.BooleanVar()
        self.var_alarm_csv_path = tk.StringVar()

        self.var_allow_test = tk.BooleanVar()
        self.var_allow_training = tk.BooleanVar()
        self.var_allow_replay = tk.BooleanVar()
        self.var_replay_shift = tk.BooleanVar()
        self.var_log_level = tk.StringVar()
        self.var_log_console = tk.BooleanVar()

        self.var_esp32_enabled = tk.BooleanVar()
        self.var_esp32_port = tk.StringVar()
        self.var_esp32_baud = tk.StringVar()
        self.var_esp32_min_int = tk.StringVar()

        self.var_status = tk.StringVar(value=f"読み込み元: {source_label} | 保存先: {self.config_path}")

        self._build_ui()
        self._apply_dict_to_form(initial_data)

        # URL プレビュー自動更新
        for v in (self.var_srv_host, self.var_srv_port, self.var_srv_path):
            v.trace_add("write", lambda *_: self._refresh_webhook_preview())
        self._refresh_webhook_preview()

        if warn_msg:
            self.root.after(150, lambda: self.messagebox.showwarning("設定ファイル読み込み警告", warn_msg))

    def _build_ui(self) -> None:
        ttk = self.ttk
        tk = self.tk

        outer = ttk.Frame(self.root, padding=10)
        outer.pack(fill=tk.BOTH, expand=True)

        notebook = ttk.Notebook(outer)
        notebook.pack(fill=tk.BOTH, expand=True)

        tab_obs = ttk.Frame(notebook, padding=12)
        tab_net = ttk.Frame(notebook, padding=12)
        tab_adv = ttk.Frame(notebook, padding=12)
        notebook.add(tab_obs, text=" 観測地点 ")
        notebook.add(tab_net, text=" KEVi / アラーム+ ")
        notebook.add(tab_adv, text=" 詳細・拡張 ")

        self._build_tab_observation(tab_obs)
        self._build_tab_network(tab_net)
        self._build_tab_advanced(tab_adv)

        # 下部常時表示バー
        ttk.Separator(outer, orient=tk.HORIZONTAL).pack(fill=tk.X, pady=(10, 8))
        bottom = ttk.Frame(outer)
        bottom.pack(fill=tk.X)

        status_lbl = ttk.Label(bottom, textvariable=self.var_status, foreground="#444444")
        status_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))

        btn_close = ttk.Button(bottom, text="閉じる", width=10, command=self.root.destroy)
        btn_close.pack(side=tk.RIGHT, padx=(6, 0))

        btn_save = ttk.Button(bottom, text="保存", width=12, command=self._on_save)
        btn_save.pack(side=tk.RIGHT, padx=(6, 0))

        btn_reset = ttk.Button(bottom, text="初期値に戻す", width=13, command=self._on_reset)
        btn_reset.pack(side=tk.RIGHT)

    def _build_tab_observation(self, parent: Any) -> None:
        ttk = self.ttk
        tk = self.tk

        lf = ttk.LabelFrame(parent, text="観測地点パラメータ（推定震度・到達秒数の計算基準）", padding=12)
        lf.pack(fill=tk.X)
        lf.columnconfigure(1, weight=1)

        ttk.Label(lf, text="地点名 (name):").grid(row=0, column=0, sticky=tk.W, pady=5, padx=(0, 10))
        ttk.Entry(lf, textvariable=self.var_obs_name).grid(row=0, column=1, columnspan=2, sticky=tk.EW, pady=5)

        ttk.Label(lf, text="緯度 (latitude):").grid(row=1, column=0, sticky=tk.W, pady=5, padx=(0, 10))
        ttk.Entry(lf, textvariable=self.var_obs_lat, width=18).grid(row=1, column=1, sticky=tk.W, pady=5)
        ttk.Label(lf, text="例: 35.6812（-90〜90）", foreground="#666666").grid(row=1, column=2, sticky=tk.W, padx=8)

        ttk.Label(lf, text="経度 (longitude):").grid(row=2, column=0, sticky=tk.W, pady=5, padx=(0, 10))
        ttk.Entry(lf, textvariable=self.var_obs_lon, width=18).grid(row=2, column=1, sticky=tk.W, pady=5)
        ttk.Label(lf, text="例: 139.7671（-180〜180）", foreground="#666666").grid(row=2, column=2, sticky=tk.W, padx=8)

        ttk.Label(lf, text="地盤増幅率 ARV:").grid(row=3, column=0, sticky=tk.W, pady=5, padx=(0, 10))
        ttk.Entry(lf, textvariable=self.var_obs_arv, width=18).grid(row=3, column=1, sticky=tk.W, pady=5)
        ttk.Label(lf, text="既定 1.4（J-SHIS の表層地盤増幅率を推奨）", foreground="#666666").grid(
            row=3, column=2, sticky=tk.W, padx=8
        )

        ttk.Label(lf, text="断層タイプ補正 (d):").grid(row=4, column=0, sticky=tk.W, pady=5, padx=(0, 10))
        fault_frame = ttk.Frame(lf)
        fault_frame.grid(row=4, column=1, columnspan=2, sticky=tk.EW, pady=5)
        ttk.Checkbutton(
            fault_frame,
            text='自動 ("auto": 深さ60km以上で +0.12)',
            variable=self.var_obs_fault_auto,
            command=self._toggle_fault_manual_entry,
        ).pack(side=tk.LEFT)
        ttk.Label(fault_frame, text="  手動値:").pack(side=tk.LEFT)
        self.entry_fault_manual = ttk.Entry(fault_frame, textvariable=self.var_obs_fault_manual, width=10)
        self.entry_fault_manual.pack(side=tk.LEFT, padx=(4, 0))

        # 外部リンク補助
        helper = ttk.LabelFrame(parent, text="座標・地盤増幅率（ARV）の調査リンク（既定ブラウザで開きます）", padding=10)
        helper.pack(fill=tk.X, pady=(12, 0))

        btn_row = ttk.Frame(helper)
        btn_row.pack(fill=tk.X)
        ttk.Button(
            btn_row,
            text="J-SHIS（地盤増幅率 ARV を調べる）",
            command=lambda: webbrowser.open(JSHIS_URL),
        ).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(
            btn_row,
            text="地理院地図（緯度・経度を調べる）",
            command=lambda: webbrowser.open(GSI_MAP_URL),
        ).pack(side=tk.LEFT)

        ttk.Label(
            helper,
            text="※ J-SHIS「地震ハザードカルテ」または「表層地盤」で対象地点の ARV 値を確認できます。",
            foreground="#555555",
        ).pack(anchor=tk.W, pady=(8, 0))

    def _build_tab_network(self, parent: Any) -> None:
        ttk = self.ttk
        tk = self.tk

        # 1. KEVi Webhook 待ち受け
        lf_srv = ttk.LabelFrame(parent, text="KEVi Webhook 待ち受け（ローカル HTTP サーバー）", padding=10)
        lf_srv.pack(fill=tk.X)
        lf_srv.columnconfigure(1, weight=1)

        row_hp = ttk.Frame(lf_srv)
        row_hp.grid(row=0, column=0, columnspan=3, sticky=tk.EW, pady=3)
        ttk.Label(row_hp, text="ホスト:").pack(side=tk.LEFT)
        ttk.Entry(row_hp, textvariable=self.var_srv_host, width=16).pack(side=tk.LEFT, padx=(4, 14))
        ttk.Label(row_hp, text="ポート:").pack(side=tk.LEFT)
        ttk.Entry(row_hp, textvariable=self.var_srv_port, width=8).pack(side=tk.LEFT, padx=(4, 14))
        ttk.Label(row_hp, text="パス:").pack(side=tk.LEFT)
        ttk.Entry(row_hp, textvariable=self.var_srv_path, width=18).pack(side=tk.LEFT, padx=(4, 0))

        ttk.Label(lf_srv, text="KEVi 貼り付け用 URL:").grid(row=1, column=0, sticky=tk.W, pady=(6, 2), padx=(0, 8))
        url_entry = ttk.Entry(lf_srv, textvariable=self.var_webhook_preview, state="readonly")
        url_entry.grid(row=1, column=1, sticky=tk.EW, pady=(6, 2))
        ttk.Button(lf_srv, text="URL をコピー", command=self._on_copy_webhook_url).grid(
            row=1, column=2, padx=(8, 0), pady=(6, 2)
        )
        ttk.Label(
            lf_srv,
            text=KEVI_WEBHOOK_NOTICE,
            foreground="#334e68",
            wraplength=610,
            justify=tk.LEFT,
        ).grid(row=2, column=0, columnspan=3, sticky=tk.W, pady=(5, 0))

        # 2. アラーム+ TCP 接続先
        lf_ap = ttk.LabelFrame(parent, text="緊急地震速報アラーム+（TCP ユニキャスト・クライアントモード）", padding=10)
        lf_ap.pack(fill=tk.X, pady=(8, 0))
        lf_ap.columnconfigure(1, weight=1)

        row_ap = ttk.Frame(lf_ap)
        row_ap.grid(row=0, column=0, columnspan=3, sticky=tk.EW, pady=2)
        ttk.Label(row_ap, text="接続先ホスト:").pack(side=tk.LEFT)
        ttk.Entry(row_ap, textvariable=self.var_alarm_host, width=16).pack(side=tk.LEFT, padx=(4, 14))
        ttk.Label(row_ap, text="ポート:").pack(side=tk.LEFT)
        ttk.Entry(row_ap, textvariable=self.var_alarm_port, width=8).pack(side=tk.LEFT, padx=(4, 0))

        intensity_labels = [label for _, label in INTENSITY_CHOICES]

        ttk.Label(lf_ap, text="転送する最小震度 (min_intensity):").grid(row=1, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        ttk.Combobox(
            lf_ap,
            textvariable=self.var_alarm_min_int,
            values=intensity_labels,
            state="readonly",
            width=18,
        ).grid(row=1, column=1, sticky=tk.W, pady=3)

        ttk.Label(lf_ap, text="警報時の最小震度 (warning_min_intensity):").grid(
            row=2, column=0, sticky=tk.W, pady=3, padx=(0, 8)
        )
        ttk.Combobox(
            lf_ap,
            textvariable=self.var_alarm_warn_min_int,
            values=intensity_labels,
            state="readonly",
            width=18,
        ).grid(row=2, column=1, sticky=tk.W, pady=3)

        ttk.Checkbutton(
            lf_ap,
            text="緊急地震速報（警報）フラグ時は警報時最小震度以上で常に転送 (always_forward_warning)",
            variable=self.var_alarm_always_warn,
        ).grid(row=3, column=0, columnspan=3, sticky=tk.W, pady=(3, 4))

        ttk.Label(lf_ap, text="epicenter.csv パス:").grid(row=4, column=0, sticky=tk.W, pady=3, padx=(0, 8))
        csv_row = ttk.Frame(lf_ap)
        csv_row.grid(row=4, column=1, columnspan=2, sticky=tk.EW, pady=3)
        ttk.Entry(csv_row, textvariable=self.var_alarm_csv_path).pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Button(csv_row, text="参照...", width=8, command=self._on_browse_epicenter_csv).pack(
            side=tk.LEFT, padx=(6, 0)
        )
        ttk.Button(
            csv_row,
            text="auto",
            width=6,
            command=lambda: self.var_alarm_csv_path.set("auto"),
        ).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Label(
            lf_ap,
            text=ALARM_PLUS_NOTICE,
            foreground="#334e68",
            wraplength=610,
            justify=tk.LEFT,
        ).grid(row=5, column=0, columnspan=3, sticky=tk.W, pady=(5, 0))

        # 3. 動作に必要な 3 ステップ注意枠
        lf_steps = ttk.LabelFrame(parent, text="動作に必要な 3 ステップ（重要）", padding=10)
        lf_steps.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(
            lf_steps,
            text=REQUIRED_THREE_STEPS_TEXT,
            foreground="#8b1e1e",
            wraplength=610,
            justify=tk.LEFT,
        ).pack(anchor=tk.W)
        ttk.Button(
            lf_steps,
            text="セットアップ手順書を開く（docs/setup_guide.md）",
            command=self._on_open_setup_guide,
        ).pack(anchor=tk.W, pady=(8, 0))

    def _build_tab_advanced(self, parent: Any) -> None:
        ttk = self.ttk
        tk = self.tk

        # 1. イベント・ログ設定
        lf_pol = ttk.LabelFrame(parent, text="イベント受信ポリシー・ログ出力", padding=10)
        lf_pol.pack(fill=tk.X)

        chk_row = ttk.Frame(lf_pol)
        chk_row.pack(fill=tk.X, pady=(0, 6))
        ttk.Checkbutton(chk_row, text="テスト報を許可 (allow_test)", variable=self.var_allow_test).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(chk_row, text="訓練報を許可 (allow_training)", variable=self.var_allow_training).pack(
            side=tk.LEFT, padx=(0, 14)
        )

        rep_row = ttk.Frame(lf_pol)
        rep_row.pack(fill=tk.X, pady=(0, 8))
        ttk.Checkbutton(rep_row, text="リプレイを許可 (allow_replay)", variable=self.var_allow_replay).pack(
            side=tk.LEFT, padx=(0, 14)
        )
        ttk.Checkbutton(
            rep_row,
            text="リプレイ時刻シフト (replay_time_shift)",
            variable=self.var_replay_shift,
        ).pack(side=tk.LEFT)

        log_row = ttk.Frame(lf_pol)
        log_row.pack(fill=tk.X)
        ttk.Label(log_row, text="ログレベル:").pack(side=tk.LEFT)
        ttk.Combobox(
            log_row,
            textvariable=self.var_log_level,
            values=LOG_LEVEL_CHOICES,
            state="readonly",
            width=12,
        ).pack(side=tk.LEFT, padx=(6, 18))
        ttk.Checkbutton(log_row, text="コンソールにもログ出力 (console)", variable=self.var_log_console).pack(
            side=tk.LEFT
        )

        # 2. ESP32 シリアル連携
        lf_esp = ttk.LabelFrame(parent, text="ESP32 USB シリアル連携（オプション・既定無効）", padding=10)
        lf_esp.pack(fill=tk.X, pady=(12, 0))
        lf_esp.columnconfigure(1, weight=1)

        ttk.Checkbutton(
            lf_esp,
            text="ESP32 連携を有効にする (esp32.enabled) ※無効時は安全にドライラン動作",
            variable=self.var_esp32_enabled,
        ).grid(row=0, column=0, columnspan=3, sticky=tk.W, pady=(0, 8))

        esp_row = ttk.Frame(lf_esp)
        esp_row.grid(row=1, column=0, columnspan=3, sticky=tk.EW, pady=4)
        ttk.Label(esp_row, text="COM ポート:").pack(side=tk.LEFT)
        ttk.Entry(esp_row, textvariable=self.var_esp32_port, width=10).pack(side=tk.LEFT, padx=(4, 14))
        ttk.Label(esp_row, text="ボーレート:").pack(side=tk.LEFT)
        ttk.Combobox(
            esp_row,
            textvariable=self.var_esp32_baud,
            values=BAUDRATE_CHOICES,
            width=10,
        ).pack(side=tk.LEFT, padx=(4, 14))

        intensity_labels = [label for _, label in INTENSITY_CHOICES]
        ttk.Label(esp_row, text="最小震度:").pack(side=tk.LEFT)
        ttk.Combobox(
            esp_row,
            textvariable=self.var_esp32_min_int,
            values=intensity_labels,
            state="readonly",
            width=16,
        ).pack(side=tk.LEFT, padx=(4, 0))

    def _toggle_fault_manual_entry(self) -> None:
        state = "disabled" if self.var_obs_fault_auto.get() else "normal"
        self.entry_fault_manual.configure(state=state)

    def _refresh_webhook_preview(self) -> None:
        url = build_webhook_url(self.var_srv_host.get(), self.var_srv_port.get(), self.var_srv_path.get())
        self.var_webhook_preview.set(url)

    def _apply_dict_to_form(self, data: dict[str, Any]) -> None:
        obs = data.get("observation_point") or {}
        srv = data.get("server") or {}
        ap = data.get("alarm_plus") or {}
        pol = data.get("event_policy") or {}
        esp = data.get("esp32") or {}
        log = data.get("logging") or {}

        self.var_obs_name.set(str(obs.get("name", "")))
        self.var_obs_lat.set("" if obs.get("latitude") is None else str(obs.get("latitude")))
        self.var_obs_lon.set("" if obs.get("longitude") is None else str(obs.get("longitude")))
        self.var_obs_arv.set(str(obs.get("site_amplification_arv", 1.4)))

        raw_d = obs.get("fault_type_correction_d", "auto")
        if isinstance(raw_d, str) and raw_d.strip().lower() == "auto":
            self.var_obs_fault_auto.set(True)
            self.var_obs_fault_manual.set("0.0")
        else:
            self.var_obs_fault_auto.set(False)
            self.var_obs_fault_manual.set(str(raw_d))
        self._toggle_fault_manual_entry()

        self.var_srv_host.set(str(srv.get("host", "127.0.0.1")))
        self.var_srv_port.set(str(srv.get("port", 8765)))
        self.var_srv_path.set(str(srv.get("webhook_path", "/kevi/eew")))

        self.var_alarm_host.set(str(ap.get("host", "127.0.0.1")))
        self.var_alarm_port.set(str(ap.get("port", 50001)))
        min_int = int(ap.get("min_intensity", 3))
        warn_int = int(ap.get("warning_min_intensity", 1))
        self.var_alarm_min_int.set(CODE_TO_COMBO_LABEL.get(min_int, CODE_TO_COMBO_LABEL[3]))
        self.var_alarm_warn_min_int.set(CODE_TO_COMBO_LABEL.get(warn_int, CODE_TO_COMBO_LABEL[1]))
        self.var_alarm_always_warn.set(bool(ap.get("always_forward_warning", True)))
        self.var_alarm_csv_path.set(str(ap.get("epicenter_csv_path", "auto")))

        self.var_allow_test.set(bool(pol.get("allow_test", True)))
        self.var_allow_training.set(bool(pol.get("allow_training", True)))
        self.var_allow_replay.set(bool(pol.get("allow_replay", False)))
        self.var_replay_shift.set(bool(pol.get("replay_time_shift", False)))

        level = str(log.get("level", "INFO")).upper()
        self.var_log_level.set(level if level in LOG_LEVEL_CHOICES else "INFO")
        self.var_log_console.set(bool(log.get("console", True)))

        self.var_esp32_enabled.set(bool(esp.get("enabled", False)))
        self.var_esp32_port.set(str(esp.get("port", "COM3")))
        self.var_esp32_baud.set(str(esp.get("baudrate", 9600)))
        esp_min = int(esp.get("min_intensity", 4))
        self.var_esp32_min_int.set(CODE_TO_COMBO_LABEL.get(esp_min, CODE_TO_COMBO_LABEL[4]))

    def _collect_form_values(self) -> dict[str, Any]:
        return {
            "obs_name": self.var_obs_name.get(),
            "obs_latitude": self.var_obs_lat.get(),
            "obs_longitude": self.var_obs_lon.get(),
            "obs_arv": self.var_obs_arv.get(),
            "obs_fault_d_auto": self.var_obs_fault_auto.get(),
            "obs_fault_d_manual": self.var_obs_fault_manual.get(),
            "server_host": self.var_srv_host.get(),
            "server_port": self.var_srv_port.get(),
            "server_webhook_path": self.var_srv_path.get(),
            "alarm_host": self.var_alarm_host.get(),
            "alarm_port": self.var_alarm_port.get(),
            "alarm_min_intensity": self.var_alarm_min_int.get(),
            "alarm_warning_min_intensity": self.var_alarm_warn_min_int.get(),
            "alarm_always_forward_warning": self.var_alarm_always_warn.get(),
            "alarm_epicenter_csv_path": self.var_alarm_csv_path.get(),
            "policy_allow_test": self.var_allow_test.get(),
            "policy_allow_training": self.var_allow_training.get(),
            "policy_allow_replay": self.var_allow_replay.get(),
            "policy_replay_time_shift": self.var_replay_shift.get(),
            "logging_level": self.var_log_level.get(),
            "logging_console": self.var_log_console.get(),
            "esp32_enabled": self.var_esp32_enabled.get(),
            "esp32_port": self.var_esp32_port.get(),
            "esp32_baudrate": self.var_esp32_baud.get(),
            "esp32_min_intensity": self.var_esp32_min_int.get(),
        }

    def _on_copy_webhook_url(self) -> None:
        url = self.var_webhook_preview.get()
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.root.update()
        self.var_status.set(f"クリップボードへコピーしました: {url}")

    def _on_browse_epicenter_csv(self) -> None:
        selected = self.filedialog.askopenfilename(
            title="epicenter.csv を選択",
            filetypes=[("CSV ファイル", "*.csv"), ("すべてのファイル", "*.*")],
        )
        if selected:
            self.var_alarm_csv_path.set(selected)

    def _on_open_setup_guide(self) -> None:
        guide_path = resolve_setup_guide_path(self.config_path.parent)
        if not guide_path.is_file():
            self.messagebox.showwarning(
                "手順書が見つかりません",
                f"セットアップ手順書が見つかりませんでした。\n対象パス: {guide_path}\n\n"
                "docs フォルダが config.exe と同じフォルダに配置されているか確認してください。",
            )
            return
        try:
            if hasattr(os, "startfile"):
                os.startfile(str(guide_path))  # type: ignore[attr-defined]
            else:
                webbrowser.open(guide_path.as_uri())
            self.var_status.set(f"手順書を開きました: {guide_path}")
        except Exception as exc:
            self.messagebox.showerror("ファイルを開けません", f"手順書を開けませんでした:\n{exc}")

    def _on_reset(self) -> None:
        ok = self.messagebox.askyesno(
            "初期値に戻す",
            "入力内容を初期値（config.example.json 相当）に戻しますか？\n"
            "※「保存」を押すまで config.json は上書きされません。",
        )
        if not ok:
            return
        template, source = load_template_defaults(self.config_path.parent)
        self._apply_dict_to_form(template)
        self.var_status.set(f"フォームを初期値（{source}）に戻しました（未保存）")

    def _on_save(self) -> None:
        # 外部編集された未管理キーを失わないよう、保存直前に既存 config.json があれば再読込してマージ元にする
        merge_base = self.existing_raw
        if self.config_path.is_file():
            try:
                merge_base = _read_json_dict(self.config_path)
            except Exception:
                pass

        try:
            merged = build_and_validate_config_dict(
                merge_base,
                self._collect_form_values(),
                base_dir=self.config_path.parent,
            )
            save_config_dict(self.config_path, merged)
        except ValueError as exc:
            self.messagebox.showerror("入力エラー", str(exc))
            return
        except Exception as exc:
            self.messagebox.showerror("保存エラー", f"config.json の保存に失敗しました:\n{exc}")
            return

        self.existing_raw = merged
        self.var_status.set(f"保存完了: {self.config_path}")
        self.messagebox.showinfo("保存完了", SAVE_SUCCESS_MESSAGE)


def main(argv: list[str] | None = None) -> None:
    app_dir = get_app_dir()
    parser = argparse.ArgumentParser(description="KEVi ⇔ アラーム+ ブリッジ GUI 設定ツール")
    parser.add_argument(
        "--config",
        default=str(app_dir / "config.json"),
        help="編集対象の config.json パス（既定: 実行ファイルと同ディレクトリの config.json）",
    )
    args = parser.parse_args(argv)

    _enable_windows_dpi_awareness()

    import tkinter as tk

    root = tk.Tk()
    ConfigEditorApp(root, Path(args.config))
    root.mainloop()


if __name__ == "__main__":
    main()
