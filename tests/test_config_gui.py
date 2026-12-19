"""config_gui.py の設定読み込み・非破壊マージ・バリデーション・保存処理の単体テスト。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from config_gui import (
    ALARM_PLUS_NOTICE,
    CODE_TO_COMBO_LABEL,
    KEVI_WEBHOOK_NOTICE,
    REQUIRED_THREE_STEPS_TEXT,
    SAVE_SUCCESS_MESSAGE,
    build_and_validate_config_dict,
    build_webhook_url,
    default_config_template,
    load_initial_config_dict,
    resolve_setup_guide_path,
    save_config_dict,
)
from core.config import load_config


def _valid_form(**overrides) -> dict:
    base = {
        "obs_name": "神奈川県横浜市中区（テスト）",
        "obs_latitude": "35.4437",
        "obs_longitude": "139.6380",
        "obs_arv": "1.5",
        "obs_fault_d_auto": True,
        "obs_fault_d_manual": "0.0",
        "server_host": "127.0.0.1",
        "server_port": "8765",
        "server_webhook_path": "/kevi/eew",
        "alarm_host": "127.0.0.1",
        "alarm_port": "50001",
        "alarm_min_intensity": CODE_TO_COMBO_LABEL[3],
        "alarm_warning_min_intensity": CODE_TO_COMBO_LABEL[1],
        "alarm_always_forward_warning": True,
        "alarm_epicenter_csv_path": "auto",
        "policy_allow_test": True,
        "policy_allow_training": True,
        "policy_allow_replay": False,
        "policy_replay_time_shift": False,
        "logging_level": "INFO",
        "logging_console": True,
        "esp32_enabled": False,
        "esp32_port": "COM3",
        "esp32_baudrate": "9600",
        "esp32_min_intensity": CODE_TO_COMBO_LABEL[4],
    }
    base.update(overrides)
    return base


class TestConfigGuiLogic(unittest.TestCase):
    def test_load_initial_priority_config_example_then_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "config.json"

            # 1. config.json も config.example.json も無い -> 組み込み東京サンプル既定値
            data0, _, src0, warn0 = load_initial_config_dict(cfg_path)
            self.assertIsNone(warn0)
            self.assertIn("組み込み既定値", src0)
            self.assertAlmostEqual(data0["observation_point"]["latitude"], 35.6812, places=4)

            # 2. config.example.json のみ存在 -> config.example.json を初期値として採用
            ex = default_config_template()
            ex["observation_point"]["name"] = "サンプル都市"
            ex["observation_point"]["latitude"] = 35.0
            ex["observation_point"]["longitude"] = 135.0
            (root / "config.example.json").write_text(json.dumps(ex, ensure_ascii=False), encoding="utf-8")

            data1, _, src1, warn1 = load_initial_config_dict(cfg_path)
            self.assertIsNone(warn1)
            self.assertIn("config.example.json", src1)
            self.assertEqual(data1["observation_point"]["name"], "サンプル都市")

            # 3. config.json が存在 -> 最優先で読み込み、未管理キーも保持
            existing = default_config_template()
            existing["observation_point"]["name"] = "既存地点"
            existing["travel_time"]["method"] = "simple"
            existing["travel_time"]["simple_vs_km_s"] = 3.8
            cfg_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")

            data2, raw2, src2, warn2 = load_initial_config_dict(cfg_path)
            self.assertIsNone(warn2)
            self.assertEqual(src2, "config.json")
            self.assertEqual(data2["observation_point"]["name"], "既存地点")
            self.assertEqual(raw2["travel_time"]["simple_vs_km_s"], 3.8)

    def test_merge_preserves_unmanaged_keys_and_saves_loadable_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            existing = {
                "server": {"host": "127.0.0.1", "port": 8765, "webhook_path": "/kevi/eew", "health_path": "/custom-health"},
                "observation_point": {"name": "旧地点", "latitude": 35.0, "longitude": 139.0},
                "travel_time": {
                    "method": "simple",
                    "table_path": "data/jma2001.json.gz",
                    "simple_vp_km_s": 6.2,
                    "simple_vs_km_s": 3.7,
                },
                "intensity_policy": {
                    "plum_fallback_radius_km": 220.0,
                    "default_depth_km_when_unknown": 20,
                },
                "alarm_plus": {
                    "announced_office": 5,
                    "timeout_seconds": 4.5,
                },
                "esp32": {
                    "command_on": "CUSTOM_ON",
                    "max_on_seconds": 240,
                },
                "logging": {
                    "file_path": "logs/custom.log",
                    "max_bytes": 10485760,
                    "backup_count": 7,
                },
                "custom_user_note": "keep-me",
            }

            merged = build_and_validate_config_dict(
                existing,
                _valid_form(obs_fault_d_auto=False, obs_fault_d_manual="0.12"),
                base_dir=cfg_path.parent,
            )
            save_config_dict(cfg_path, merged)

            raw_text = cfg_path.read_text(encoding="utf-8")
            # indent=2 & ensure_ascii=False（日本語がエスケープされずそのまま出力されること）
            self.assertIn("神奈川県横浜市中区（テスト）", raw_text)
            self.assertIn('\n  "observation_point": {\n', raw_text)

            saved = json.loads(raw_text)
            # GUI で編集した項目が反映されていること
            self.assertEqual(saved["observation_point"]["name"], "神奈川県横浜市中区（テスト）")
            self.assertAlmostEqual(saved["observation_point"]["latitude"], 35.4437, places=4)
            self.assertAlmostEqual(saved["observation_point"]["longitude"], 139.6380, places=4)
            self.assertAlmostEqual(saved["observation_point"]["site_amplification_arv"], 1.5, places=4)
            self.assertAlmostEqual(saved["observation_point"]["fault_type_correction_d"], 0.12, places=4)

            # GUI 非管理キーが一切消えていないこと
            self.assertEqual(saved["server"]["health_path"], "/custom-health")
            self.assertEqual(saved["travel_time"]["method"], "simple")
            self.assertEqual(saved["travel_time"]["simple_vs_km_s"], 3.7)
            self.assertEqual(saved["intensity_policy"]["plum_fallback_radius_km"], 220.0)
            self.assertEqual(saved["alarm_plus"]["announced_office"], 5)
            self.assertEqual(saved["esp32"]["command_on"], "CUSTOM_ON")
            self.assertEqual(saved["esp32"]["max_on_seconds"], 240)
            self.assertEqual(saved["logging"]["file_path"], "logs/custom.log")
            self.assertEqual(saved["logging"]["backup_count"], 7)
            self.assertEqual(saved["custom_user_note"], "keep-me")

            # bridge_server 側の core.config.load_config でエラーなく読み込めること
            loaded = load_config(cfg_path)
            self.assertEqual(loaded.observation_point.name, "神奈川県横浜市中区（テスト）")
            self.assertAlmostEqual(loaded.observation_point.fault_type_correction_d, 0.12, places=4)

    def test_validation_rejects_invalid_inputs(self) -> None:
        invalid_cases = [
            ("空の地点名", {"obs_name": "   "}),
            ("緯度上限超過", {"obs_latitude": "90.5"}),
            ("緯度下限超過", {"obs_latitude": "-91"}),
            ("緯度非数値", {"obs_latitude": "abc"}),
            ("経度上限超過", {"obs_longitude": "181"}),
            ("経度下限超過", {"obs_longitude": "-180.1"}),
            ("ARV 0以下", {"obs_arv": "0"}),
            ("ARV 負値", {"obs_arv": "-1.2"}),
            ("手動 d 非数値", {"obs_fault_d_auto": False, "obs_fault_d_manual": "bad"}),
            ("Webhook ポート 0", {"server_port": "0"}),
            ("Webhook ポート超過", {"server_port": "70000"}),
            ("Webhook パス先頭スラッシュ無し", {"server_webhook_path": "kevi/eew"}),
            ("アラーム+ ポート 0", {"alarm_port": "0"}),
            ("アラーム+ ポート超過", {"alarm_port": "65536"}),
            ("ログレベル不正", {"logging_level": "TRACE"}),
            ("ESP32 有効時に COM 空", {"esp32_enabled": True, "esp32_port": ""}),
            ("ESP32 ボーレート 0", {"esp32_baudrate": "0"}),
        ]
        for label, overrides in invalid_cases:
            with self.subTest(case=label):
                with self.assertRaises(ValueError):
                    build_and_validate_config_dict(None, _valid_form(**overrides))

    def test_build_webhook_url(self) -> None:
        self.assertEqual(build_webhook_url("127.0.0.1", "8765", "/kevi/eew"), "http://127.0.0.1:8765/kevi/eew")
        self.assertEqual(build_webhook_url("127.0.0.1", "9000", "hook"), "http://127.0.0.1:9000/hook")

    def test_notices_and_setup_guide_path(self) -> None:
        self.assertIn("KEVi", KEVI_WEBHOOK_NOTICE)
        self.assertIn("TCP 受信", ALARM_PLUS_NOTICE)
        self.assertIn("bridge_server.exe", REQUIRED_THREE_STEPS_TEXT)
        self.assertIn("指定したURLに内容をPOST", SAVE_SUCCESS_MESSAGE)
        self.assertIn("その他の設定（２）", SAVE_SUCCESS_MESSAGE)
        self.assertIn("bridge_server_bg.exe", SAVE_SUCCESS_MESSAGE)
        self.assertEqual(
            resolve_setup_guide_path(BRIDGE_DIR),
            BRIDGE_DIR / "docs" / "setup_guide.md",
        )
        self.assertTrue(resolve_setup_guide_path(BRIDGE_DIR).is_file())


if __name__ == "__main__":
    unittest.main()
