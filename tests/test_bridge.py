r"""KEVi ⇔ アラーム+ 常駐ブリッジ 自動単体・統合テストスイート。

実行方法:
  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import io
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
import xml.etree.ElementTree as ET
import gzip
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from bridge_server import BridgeRuntime, _show_startup_error_dialog, create_http_server, main as bridge_main, setup_logging
from core.alarm_client import build_alarm_tcp_frame, build_alarm_xml
from core.config import CONFIG_NOT_FOUND_MESSAGE, BridgeConfig, ObservationPointConfig, load_config
from core.epicenter import EpicenterMapper
from core.esp32_controller import Esp32Controller
from core.intensity import (
    estimate_pgv_and_intensity_si_midorikawa,
    estimate_site_intensity,
    resolve_fault_type_correction_d,
)
from core.models import JST, KeviEewEvent, parse_kevi_datetime
from core.paths import get_app_dir, get_bundle_dir, is_frozen
from core.state import BridgeProcessor
from core.travel_time import (
    Jma2001TravelTimeCalculator,
    SimpleVelocityTravelTimeCalculator,
    epicentral_distance_km,
)


def _sample_kevi_event(**overrides) -> dict:
    base = {
        "EventType": "Eew",
        "EventId": "a5142d28-8c81-4179-acf7-1b2116791a10",
        "IsTest": False,
        "EventSubType": "new",
        "OccurrenceAt": "2026-12-16T18:30:00",
        "EewId": "20261216183005",
        "EewSource": "強震モニタ",
        "SerialNo": 1,
        "IsTrueCancelled": False,
        "Intensity": "int5Upper",
        "IntensityLongName": "震度5強",
        "IsAtLeastInt5Lower": True,
        "IsIntensityOver": False,
        "EpicenterPlaceName": "千葉県東方沖",
        "EpicenterLocation": {"Latitude": 35.6, "Longitude": 140.8},
        "Magnitude": 6.8,
        "Depth": 30,
        "IsTemporaryEpicenter": False,
        "IsWarning": True,
        "WarningAreaCodes": None,
        "WarningAreaNames": None,
        "IsFinal": False,
        "IsCancelled": False,
        "IsReplay": False,
        "IsTraining": False,
    }
    base.update(overrides)
    return base


class TestModelsAndParsing(unittest.TestCase):
    def test_parse_kevi_datetime_formats(self) -> None:
        dt_naive = parse_kevi_datetime("2026-12-16T18:30:00")
        self.assertIsNotNone(dt_naive)
        assert dt_naive is not None
        self.assertEqual(dt_naive.tzinfo, JST)
        self.assertEqual(dt_naive.hour, 18)

        dt_dotnet_7frac = parse_kevi_datetime("2026-12-16T18:30:00.1234567+09:00")
        self.assertIsNotNone(dt_dotnet_7frac)
        assert dt_dotnet_7frac is not None
        self.assertEqual(dt_dotnet_7frac.microsecond, 123456)

        dt_utc = parse_kevi_datetime("2026-12-16T09:30:00Z")
        self.assertIsNotNone(dt_utc)
        assert dt_utc is not None
        self.assertEqual(dt_utc.hour, 18)

    def test_parse_kyoshin_monitor_json_and_missing_fields(self) -> None:
        ev = KeviEewEvent.from_json_dict(_sample_kevi_event())
        self.assertEqual(ev.eew_id, "20261216183005")
        self.assertEqual(ev.max_intensity_code, 6)  # int5Upper -> 6
        self.assertEqual(ev.depth_km, 30)

        ev_cancel = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EventSubType="cancel",
                IsCancelled=True,
                IsTrueCancelled=False,
                Intensity="unknown",
                EpicenterLocation=None,
                Magnitude=None,
                Depth=None,
            )
        )
        self.assertTrue(ev_cancel.is_cancelled)
        self.assertIsNone(ev_cancel.latitude)
        self.assertIsNone(ev_cancel.magnitude)

    def test_reject_non_eew_event(self) -> None:
        with self.assertRaises(ValueError):
            KeviEewEvent.from_json_dict({"EventType": "ShakeDetected", "EewId": "123"})


class TestTravelTime(unittest.TestCase):
    def setUp(self) -> None:
        self.simple = SimpleVelocityTravelTimeCalculator(vp_km_s=6.0, vs_km_s=3.5)
        self.jma = Jma2001TravelTimeCalculator(BRIDGE_DIR / "data" / "jma2001.json.gz", self.simple)

    def test_epicentral_distance_chiba(self) -> None:
        # 千葉県東方沖 (35.6, 140.8) <-> 東京駅 (35.6812, 139.7671) は約 93〜95 km
        dist = epicentral_distance_km(35.6, 140.8, 35.6812, 139.7671)
        self.assertTrue(90.0 <= dist <= 98.0, f"Unexpected distance: {dist}")

    def test_jma2001_interpolation_and_fallback(self) -> None:
        r0 = self.jma.calculate(0.0, 0.0)
        self.assertEqual(r0.method_used, "jma2001")
        self.assertAlmostEqual(r0.s_seconds, 0.0, places=3)

        r_chiba = self.jma.calculate(102.0, 30.0)
        self.assertEqual(r_chiba.method_used, "jma2001")
        self.assertTrue(25.0 <= r_chiba.s_seconds <= 34.0, f"Unexpected S-time: {r_chiba.s_seconds}")
        self.assertLess(r_chiba.p_seconds, r_chiba.s_seconds)

        # 中間深さ (25km) の双線形補間が 20km と 30km の間にあること
        r20 = self.jma.calculate(100.0, 20.0)
        r25 = self.jma.calculate(100.0, 25.0)
        r30 = self.jma.calculate(100.0, 30.0)
        self.assertAlmostEqual(r25.s_seconds, 0.5 * (r20.s_seconds + r30.s_seconds), places=3)

        # 2000km 超（ランダム座標等）は simple フォールバック
        r_far = self.jma.calculate(5000.0, 30.0)
        self.assertEqual(r_far.method_used, "simple")
        self.assertGreater(r_far.s_seconds, 1000.0)

    def test_jma2001_grid_midpoints_and_clamping_safety(self) -> None:
        with gzip.open(BRIDGE_DIR / "data" / "jma2001.json.gz", "rt", encoding="utf-8") as f:
            raw = json.load(f)

        for depth in (0, 10, 30, 60, 100, 300, 700):
            row = {int(e[0]): (int(e[1]) / 1000.0, int(e[2]) / 1000.0) for e in raw["table"][str(depth)]}
            prev_s = -1.0
            for dist in (0, 10, 50, 100, 200, 500, 1000, 2000):
                res = self.jma.calculate(float(dist), float(depth))
                self.assertEqual(res.method_used, "jma2001")
                self.assertAlmostEqual(res.p_seconds, row[dist][0], places=6)
                self.assertAlmostEqual(res.s_seconds, row[dist][1], places=6)
                self.assertLessEqual(res.p_seconds, res.s_seconds)
                self.assertGreaterEqual(res.s_seconds, prev_s)
                prev_s = res.s_seconds

        r_mid = self.jma.calculate(72.5, 45.0)
        self.assertEqual(r_mid.method_used, "jma2001")
        corners = [
            self.jma.calculate(70.0, 40.0).s_seconds,
            self.jma.calculate(75.0, 40.0).s_seconds,
            self.jma.calculate(70.0, 50.0).s_seconds,
            self.jma.calculate(75.0, 50.0).s_seconds,
        ]
        self.assertTrue(min(corners) <= r_mid.s_seconds <= max(corners))
        self.assertAlmostEqual(r_mid.s_seconds, sum(corners) / 4.0, places=6)

        for dist, depth, expected_method in [
            (-10.0, 30.0, "jma2001"),
            (50.0, -5.0, "jma2001"),
            (2001.0, 30.0, "simple"),
            (100.0, 701.0, "simple"),
            (float("nan"), 30.0, "jma2001"),
            (100.0, float("inf"), "jma2001"),
        ]:
            res = self.jma.calculate(dist, depth)
            self.assertEqual(res.method_used, expected_method)
            self.assertTrue(math.isfinite(res.p_seconds) and math.isfinite(res.s_seconds))
            self.assertGreaterEqual(res.p_seconds, 0.0)
            self.assertLessEqual(res.p_seconds, res.s_seconds)

    def test_xml_arrive_time_jst_and_rounding_within_half_second(self) -> None:
        from core.state import AlarmDispatchPayload

        for iso_str in (
            "2026-12-16T18:30:00",
            "2026-12-16T18:30:00+09:00",
            "2026-12-16T09:30:00Z",
            "2026-12-16T09:30:00.990000Z",
        ):
            obs = parse_kevi_datetime(iso_str)
            assert obs is not None
            for dist, depth in ((15.0, 10.0), (102.7, 30.0), (341.2, 80.0)):
                tt = self.jma.calculate(dist, depth)
                exact_arrive = obs + timedelta(seconds=tt.s_seconds)
                payload = AlarmDispatchPayload(
                    eew_id="20261216183000",
                    eq_id_uint64=20261216183000,
                    report_no=1,
                    obs_time=obs,
                    announced_time=obs + timedelta(seconds=5),
                    arrive_time=exact_arrive,
                    guess_intensity_code=4,
                    max_intensity_code=5,
                    center_code=473,
                    center_lat=35.6,
                    center_lon=140.8,
                    magnitude=6.5,
                    depth_km=int(depth),
                    home_name="テスト地点",
                    announced_office=3,
                    is_final=False,
                    is_cancel=False,
                    is_wni_training=False,
                    is_jma_training=False,
                )
                xml_str = build_alarm_xml(payload)
                root = ET.fromstring(xml_str.replace('encoding="Shift_JIS"', 'encoding="utf-8"'))
                parsed_arrive = datetime.strptime(root.findtext("arrive_time") or "", "%Y%m%d%H%M%S").replace(tzinfo=JST)
                self.assertLessEqual(abs((parsed_arrive - exact_arrive).total_seconds()), 0.500001)

        utc_obs = datetime(2026, 12, 16, 9, 30, 0, 600_000, tzinfo=timezone.utc)
        payload_utc = AlarmDispatchPayload(
            eew_id="20261216183000",
            eq_id_uint64=20261216183000,
            report_no=1,
            obs_time=utc_obs,
            announced_time=utc_obs + timedelta(seconds=5),
            arrive_time=utc_obs + timedelta(seconds=20.2),
            guess_intensity_code=4,
            max_intensity_code=5,
            center_code=473,
            center_lat=35.6,
            center_lon=140.8,
            magnitude=6.5,
            depth_km=30,
            home_name="テスト地点",
            announced_office=3,
            is_final=False,
            is_cancel=False,
            is_wni_training=False,
            is_jma_training=False,
        )
        root_utc = ET.fromstring(build_alarm_xml(payload_utc).replace('encoding="Shift_JIS"', 'encoding="utf-8"'))
        self.assertEqual(root_utc.findtext("obs_time"), "20261216183001")
        self.assertEqual(root_utc.findtext("arrive_time"), "20261216183021")


class TestIntensityAttenuation(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(BRIDGE_DIR / "config.example.json")

    def test_si_midorikawa_physical_trends(self) -> None:
        # 近地 M7.0 (千葉県南部, 距離15km, 深さ20km) -> 強震 (震度5強〜6強)
        _, instr_near = estimate_pgv_and_intensity_si_midorikawa(7.0, 15.0, 20.0, site_amplification_arv=1.4)
        self.assertGreaterEqual(instr_near, 5.2)

        # 遠地 M7.5 (北海道東方沖, 距離1030km, 深さ40km) -> 無感 (< 0.5)
        _, instr_far = estimate_pgv_and_intensity_si_midorikawa(7.5, 1030.0, 40.0, site_amplification_arv=1.4)
        self.assertLess(instr_far, 0.5)

        # ARV が高いほど計測震度が上昇すること
        _, instr_low_arv = estimate_pgv_and_intensity_si_midorikawa(6.5, 80.0, 30.0, site_amplification_arv=1.0)
        _, instr_high_arv = estimate_pgv_and_intensity_si_midorikawa(6.5, 80.0, 30.0, site_amplification_arv=2.0)
        self.assertGreater(instr_high_arv, instr_low_arv)

        # 深発地震 (深さ 500km) で深さ項が暴走しないこと
        _, instr_deep = estimate_pgv_and_intensity_si_midorikawa(6.5, 200.0, 500.0, site_amplification_arv=1.4)
        self.assertLess(instr_deep, 3.0)

    def test_plum_fallback_near_and_far(self) -> None:
        ev_plum = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                Magnitude=1.0,
                Depth=10,
                IsTemporaryEpicenter=True,
                Intensity="int5Lower",
            )
        )
        est_near = estimate_site_intensity(ev_plum, 50.0, 10.0, self.cfg.observation_point, self.cfg.intensity_policy)
        self.assertEqual(est_near.method, "plum_fallback_near")
        self.assertEqual(est_near.intensity_code, 5)

        est_far = estimate_site_intensity(ev_plum, 600.0, 10.0, self.cfg.observation_point, self.cfg.intensity_policy)
        self.assertEqual(est_far.method, "plum_fallback_far")
        self.assertEqual(est_far.intensity_code, 0)

    def test_fault_type_correction_d_auto_and_numeric_compat(self) -> None:
        self.assertAlmostEqual(resolve_fault_type_correction_d("auto", 59.9), 0.0, places=6)
        self.assertAlmostEqual(resolve_fault_type_correction_d("auto", 60.0), 0.12, places=6)
        self.assertAlmostEqual(resolve_fault_type_correction_d("AUTO", 120.0), 0.12, places=6)
        self.assertAlmostEqual(resolve_fault_type_correction_d(0.0, 120.0), 0.0, places=6)
        self.assertAlmostEqual(resolve_fault_type_correction_d(-0.02, 80.0), -0.02, places=6)
        with self.assertRaises(ValueError):
            resolve_fault_type_correction_d("invalid", 30.0)
        with self.assertRaises(ValueError):
            resolve_fault_type_correction_d(True, 30.0)  # type: ignore[arg-type]

        _, instr_shallow_zero = estimate_pgv_and_intensity_si_midorikawa(5.5, 50.0, 30.0, 1.4, 0.0)
        _, instr_shallow_auto = estimate_pgv_and_intensity_si_midorikawa(5.5, 50.0, 30.0, 1.4, "auto")
        self.assertAlmostEqual(instr_shallow_auto, instr_shallow_zero, places=6)

        _, instr_deep_zero = estimate_pgv_and_intensity_si_midorikawa(5.5, 50.0, 60.0, 1.4, 0.0)
        _, instr_deep_012 = estimate_pgv_and_intensity_si_midorikawa(5.5, 50.0, 60.0, 1.4, 0.12)
        _, instr_deep_auto = estimate_pgv_and_intensity_si_midorikawa(5.5, 50.0, 60.0, 1.4, "auto")
        self.assertAlmostEqual(instr_deep_auto, instr_deep_012, places=6)
        self.assertAlmostEqual(instr_deep_auto - instr_deep_zero, 1.72 * 0.12, places=4)

        ex_cfg = load_config(BRIDGE_DIR / "config.example.json")
        self.assertEqual(ex_cfg.observation_point.fault_type_correction_d, "auto")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            base_obs = {"name": "テスト地点", "latitude": 35.0, "longitude": 139.0}
            p.write_text(
                json.dumps({"observation_point": {**base_obs, "fault_type_correction_d": "AUTO"}}),
                encoding="utf-8",
            )
            self.assertEqual(load_config(p).observation_point.fault_type_correction_d, "auto")

            p.write_text(
                json.dumps({"observation_point": {**base_obs, "fault_type_correction_d": 0.0}}),
                encoding="utf-8",
            )
            self.assertEqual(load_config(p).observation_point.fault_type_correction_d, 0.0)

            p.write_text(
                json.dumps({"observation_point": {**base_obs, "fault_type_correction_d": "unknown"}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(p)

            p.write_text(
                json.dumps({"observation_point": {**base_obs, "fault_type_correction_d": True}}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_config(p)


class TestEpicenterAndState(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config(BRIDGE_DIR / "config.example.json")
        self.cfg.alarm_plus.min_intensity = 3
        self.cfg.esp32.min_intensity = 4
        simple = SimpleVelocityTravelTimeCalculator()
        self.tt = Jma2001TravelTimeCalculator(BRIDGE_DIR / "data" / "jma2001.json.gz", simple)
        self.mapper = EpicenterMapper({"千葉県東方沖": 473, "千葉県南部": 342, "北海道東方沖": 901})
        self.proc = BridgeProcessor(self.cfg, self.tt, self.mapper)
        self.base_now = datetime(2026, 12, 16, 18, 30, 5, tzinfo=JST)

    def test_epicenter_csv_shift_jis_loader(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "epicenter.csv"
            p.write_bytes("342,千葉県南部,ちばけんなんぶ\r\n473,千葉県東方沖,ちばけんとうほうおき\r\n".encode("cp932"))
            m = EpicenterMapper.from_csv(p)
            self.assertEqual(m.lookup("千葉県東方沖"), 473)
            self.assertEqual(m.lookup("千葉県　南部"), 342)
            self.assertIsNone(m.lookup("存在しない震央"))

    def test_duplicate_stale_update_cancel_and_concurrent(self) -> None:
        # 1. 初報（千葉県東方沖 M6.8 -> 推定震度4相当）: 転送 & ESP32 ON
        ev1 = KeviEewEvent.from_json_dict(_sample_kevi_event(SerialNo=1, Magnitude=6.8))
        d1 = self.proc.process_event(ev1, now=self.base_now)
        self.assertEqual(d1.action, "forward")
        self.assertIsNotNone(d1.alarm_payload)
        assert d1.alarm_payload is not None
        self.assertEqual(d1.alarm_payload.center_code, 473)
        self.assertEqual(d1.esp32_action, "on")

        # 2. 同一報の重複発火（KEVi の変更系トリガー重複を模擬） -> drop
        ev1_dup = KeviEewEvent.from_json_dict(_sample_kevi_event(SerialNo=1, EventSubType="warningLevelReached", Magnitude=6.8))
        d1_dup = self.proc.process_event(ev1_dup, now=self.base_now + timedelta(milliseconds=50))
        self.assertEqual(d1_dup.action, "drop")
        self.assertEqual(d1_dup.reason, "duplicate_report")

        # 3. 続報でマグニチュード低下し推定震度がしきい値未満になっても、既発報地震のため転送されること
        ev2 = KeviEewEvent.from_json_dict(_sample_kevi_event(SerialNo=2, EventSubType="updateNewSerial", Magnitude=4.2, IsWarning=False))
        d2 = self.proc.process_event(ev2, now=self.base_now + timedelta(seconds=3))
        self.assertEqual(d2.action, "forward")

        # 4. 報番号が巻き戻った古いイベント -> drop
        ev_stale = KeviEewEvent.from_json_dict(_sample_kevi_event(SerialNo=1, Magnitude=6.8))
        d_stale = self.proc.process_event(ev_stale, now=self.base_now + timedelta(seconds=4))
        self.assertEqual(d_stale.action, "drop")
        self.assertIn("stale_serial", d_stale.reason)

        # 5. 同時多発の別地震（千葉県南部 M6.5）も独立して処理されること
        ev_other = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20261216183020",
                SerialNo=1,
                EpicenterPlaceName="千葉県南部",
                EpicenterLocation={"Latitude": 35.1, "Longitude": 140.0},
                Magnitude=6.5,
                Depth=20,
            )
        )
        d_other = self.proc.process_event(ev_other, now=self.base_now + timedelta(seconds=5))
        self.assertEqual(d_other.action, "forward")
        self.assertEqual(self.proc.active_count(), 2)

        # 6. 最初の地震のキャンセル報 -> アラーム+へ転送 & ESP32 off 通知
        ev_cancel = KeviEewEvent.from_json_dict(
            _sample_kevi_event(SerialNo=3, EventSubType="cancel", IsCancelled=True, IsFinal=True)
        )
        d_cancel = self.proc.process_event(ev_cancel, now=self.base_now + timedelta(seconds=6))
        self.assertEqual(d_cancel.action, "forward")
        assert d_cancel.alarm_payload is not None
        self.assertTrue(d_cancel.alarm_payload.is_cancel)
        self.assertEqual(d_cancel.esp32_action, "off")

    def test_distant_quake_dropped_and_its_cancel_also_dropped(self) -> None:
        ev_far = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20261216190000",
                EpicenterPlaceName="北海道東方沖",
                EpicenterLocation={"Latitude": 43.0, "Longitude": 146.0},
                Magnitude=7.5,
                Depth=40,
                IsWarning=True,
            )
        )
        d1 = self.proc.process_event(ev_far, now=self.base_now)
        self.assertEqual(d1.action, "drop")

        ev_far_cancel = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20261216190000",
                SerialNo=2,
                EventSubType="cancel",
                IsCancelled=True,
            )
        )
        d2 = self.proc.process_event(ev_far_cancel, now=self.base_now + timedelta(seconds=5))
        self.assertEqual(d2.action, "drop")

    def test_replay_ignored_and_test_button_safe(self) -> None:
        ev_replay = KeviEewEvent.from_json_dict(_sample_kevi_event(IsReplay=True))
        d_rep = self.proc.process_event(ev_replay, now=self.base_now)
        self.assertEqual(d_rep.action, "drop")
        self.assertEqual(d_rep.reason, "replay_ignored")

        # KEVi テストボタン（南極など地球全域ランダム座標）でも訓練扱いで転送、ESP32 は絶対鳴らない
        ev_test = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20261216191000",
                IsTest=True,
                EewSource="ワークフローのテストボタン",
                EpicenterPlaceName="テスト",
                EpicenterLocation={"Latitude": -75.0, "Longitude": -40.0},
            )
        )
        d_test = self.proc.process_event(ev_test, now=self.base_now)
        self.assertEqual(d_test.action, "forward")
        self.assertEqual(d_test.esp32_action, "none")
        assert d_test.alarm_payload is not None
        self.assertTrue(d_test.alarm_payload.is_wni_training)

        # send_drill.py の遠方訓練（IsTest=True, EewSource="強震モニタ"）は距離減衰で適切に drop されること
        ev_drill_far = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20261216191500",
                IsTest=True,
                EewSource="強震モニタ",
                EpicenterPlaceName="北海道東方沖",
                EpicenterLocation={"Latitude": 43.0, "Longitude": 146.0},
                Magnitude=7.5,
                Depth=40,
            )
        )
        d_drill_far = self.proc.process_event(ev_drill_far, now=self.base_now)
        self.assertEqual(d_drill_far.action, "drop")

    def test_replay_time_shift_with_announced_at_and_origin_fallback(self) -> None:
        self.cfg.event_policy.allow_replay = True
        self.cfg.event_policy.replay_time_shift = False
        ev_noshift = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20240101161000",
                SerialNo=1,
                OccurrenceAt="2024-01-01T16:10:00",
                Magnitude=7.0,
                IsReplay=True,
            )
        )
        d_noshift = self.proc.process_event(ev_noshift, now=self.base_now)
        self.assertEqual(d_noshift.action, "forward")
        self.assertEqual(d_noshift.esp32_action, "none")
        assert d_noshift.alarm_payload is not None
        self.assertTrue(d_noshift.alarm_payload.is_wni_training)
        self.assertEqual(d_noshift.alarm_payload.obs_time.year, 2024)

        self.cfg.event_policy.replay_time_shift = True
        ev_r1 = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20240101161001",
                SerialNo=1,
                OccurrenceAt="2024-01-01T16:10:00",
                AnnouncedAt="2024-01-01T16:10:06",
                Magnitude=7.0,
                IsReplay=True,
            )
        )
        d_r1 = self.proc.process_event(ev_r1, now=self.base_now)
        self.assertEqual(d_r1.action, "forward")
        self.assertEqual(d_r1.esp32_action, "none")
        assert d_r1.alarm_payload is not None and d_r1.travel_time is not None
        expected_lead_r1 = d_r1.travel_time.s_seconds - 6.0
        self.assertAlmostEqual((d_r1.alarm_payload.obs_time - self.base_now).total_seconds(), -6.0, places=3)
        self.assertAlmostEqual(
            (d_r1.alarm_payload.arrive_time - self.base_now).total_seconds(),
            expected_lead_r1,
            places=3,
        )

        now_r2 = self.base_now + timedelta(seconds=5)
        ev_r2 = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20240101161001",
                SerialNo=2,
                EventSubType="updateNewSerial",
                OccurrenceAt="2024-01-01T16:10:00",
                AnnouncedAt="2024-01-01T16:10:11",
                Magnitude=7.1,
                IsReplay=True,
            )
        )
        d_r2 = self.proc.process_event(ev_r2, now=now_r2)
        self.assertEqual(d_r2.action, "forward")
        self.assertEqual(d_r2.esp32_action, "none")
        assert d_r2.alarm_payload is not None
        self.assertEqual(d_r2.alarm_payload.obs_time, d_r1.alarm_payload.obs_time)
        self.assertEqual(d_r2.alarm_payload.arrive_time, d_r1.alarm_payload.arrive_time)

        now_r3 = self.base_now + timedelta(seconds=8)
        ev_r3 = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20240101161001",
                SerialNo=3,
                EventSubType="cancel",
                IsCancelled=True,
                IsFinal=True,
                OccurrenceAt=None,
                EpicenterLocation=None,
                Magnitude=None,
                Depth=None,
                IsReplay=True,
            )
        )
        d_r3 = self.proc.process_event(ev_r3, now=now_r3)
        self.assertEqual(d_r3.action, "forward")
        self.assertEqual(d_r3.esp32_action, "none")
        assert d_r3.alarm_payload is not None
        self.assertTrue(d_r3.alarm_payload.is_cancel)
        self.assertEqual(d_r3.alarm_payload.obs_time, d_r1.alarm_payload.obs_time)
        self.assertEqual(d_r3.alarm_payload.arrive_time, d_r1.alarm_payload.arrive_time)

        ev_orig1 = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20240101161002",
                SerialNo=1,
                OccurrenceAt="2024-01-01T16:10:00",
                Magnitude=7.0,
                IsReplay=True,
            )
        )
        d_orig1 = self.proc.process_event(ev_orig1, now=self.base_now)
        self.assertEqual(d_orig1.action, "forward")
        self.assertEqual(d_orig1.esp32_action, "none")
        assert d_orig1.alarm_payload is not None and d_orig1.travel_time is not None
        self.assertEqual(d_orig1.alarm_payload.obs_time, self.base_now)
        self.assertAlmostEqual(
            (d_orig1.alarm_payload.arrive_time - self.base_now).total_seconds(),
            d_orig1.travel_time.s_seconds,
            places=3,
        )

        ev_live = KeviEewEvent.from_json_dict(
            _sample_kevi_event(
                EewId="20261216183099",
                SerialNo=1,
                OccurrenceAt="2026-12-16T18:30:00",
                Magnitude=6.8,
                IsReplay=False,
            )
        )
        d_live = self.proc.process_event(ev_live, now=self.base_now)
        self.assertEqual(d_live.action, "forward")
        assert d_live.alarm_payload is not None
        self.assertEqual(d_live.alarm_payload.obs_time, datetime(2026, 12, 16, 18, 30, 0, tzinfo=JST))
        self.assertEqual(d_live.esp32_action, "on")


class TestEsp32Controller(unittest.TestCase):
    def test_dry_run_concurrent_and_cancel(self) -> None:
        cfg = BridgeConfig().esp32
        cfg.enabled = False
        cfg.min_on_seconds = 10
        cfg.max_on_seconds = 60
        ctrl = Esp32Controller(cfg)
        try:
            now = datetime.now(JST)
            ctrl.activate("eq1", now + timedelta(seconds=15), now=now)
            self.assertTrue(ctrl.is_relay_on)
            ctrl.activate("eq2", now + timedelta(seconds=20), now=now)
            # eq1 キャンセルしても eq2 が残っているので ON 継続
            ctrl.cancel("eq1", now=now)
            self.assertTrue(ctrl.is_relay_on)
            # eq2 もキャンセルされると即座に OFF
            ctrl.cancel("eq2", now=now)
            self.assertFalse(ctrl.is_relay_on)
            cmds = [c for c, _ in ctrl._dry_run_history]
            self.assertEqual(cmds, ["EMG_ON", "EMG_OFF"])
        finally:
            ctrl.shutdown()

    def test_dtr_rts_false_before_open(self) -> None:
        order: list[str] = []

        class FakeSerial:
            def __init__(self) -> None:
                self.is_open = False
                self._dtr = True
                self._rts = True
                self.written: list[bytes] = []

            @property
            def dtr(self) -> bool:
                return self._dtr

            @dtr.setter
            def dtr(self, v: bool) -> None:
                self._dtr = v
                order.append(f"dtr={v}")

            @property
            def rts(self) -> bool:
                return self._rts

            @rts.setter
            def rts(self, v: bool) -> None:
                self._rts = v
                order.append(f"rts={v}")

            def open(self) -> None:
                order.append("open")
                self.is_open = True

            def write(self, data: bytes) -> int:
                self.written.append(data)
                return len(data)

            def flush(self) -> None:
                pass

            def close(self) -> None:
                self.is_open = False

        fake_mod = mock.MagicMock()
        fake_instance = FakeSerial()
        fake_mod.Serial.return_value = fake_instance

        cfg = BridgeConfig().esp32
        cfg.enabled = True
        cfg.port = "COM99"

        with mock.patch("core.esp32_controller.serial", fake_mod):
            ctrl = Esp32Controller(cfg)
            try:
                self.assertTrue(ctrl.is_connected)
                self.assertEqual(order, ["dtr=False", "rts=False", "open"])
                ctrl.send_manual_command(True, "test")
                self.assertEqual(fake_instance.written, [b"EMG_ON\n"])
            finally:
                ctrl.shutdown()
            self.assertEqual(fake_instance.written, [b"EMG_ON\n", b"EMG_OFF\n"])


class TestEndToEndHttpToMockAlarmPlus(unittest.TestCase):
    def test_webhook_to_alarm_plus_tcp_wire_format(self) -> None:
        received_frames: list[bytes] = []
        stop_mock = threading.Event()

        alarm_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        alarm_srv.bind(("127.0.0.1", 0))
        alarm_port = alarm_srv.getsockname()[1]
        alarm_srv.listen(5)
        alarm_srv.settimeout(0.2)

        def accept_loop() -> None:
            while not stop_mock.is_set():
                try:
                    conn, _ = alarm_srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    buf = bytearray()
                    while True:
                        chunk = conn.recv(10240)
                        if not chunk:
                            break
                        buf.extend(chunk)
                        if chunk[-1] == 0:
                            break
                    received_frames.append(bytes(buf))

        alarm_thread = threading.Thread(target=accept_loop, daemon=True)
        alarm_thread.start()

        cfg = load_config(BRIDGE_DIR / "config.example.json")
        cfg.server.port = 0  # OS 割当の空きポート
        cfg.alarm_plus.host = "127.0.0.1"
        cfg.alarm_plus.port = alarm_port
        cfg.esp32.enabled = False

        runtime = BridgeRuntime(cfg)
        httpd = create_http_server(runtime)
        http_port = httpd.server_address[1]
        http_thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        http_thread.start()

        try:
            # 1. GET /health
            with urllib.request.urlopen(f"http://127.0.0.1:{http_port}/health", timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "healthy")

            # 2. POST /kevi/eew (第1報)
            now = datetime.now(JST)
            payload = _sample_kevi_event(
                OccurrenceAt=(now - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%S"),
                EewId=now.strftime("%Y%m%d%H%M%S"),
            )
            req = urllib.request.Request(
                f"http://127.0.0.1:{http_port}/kevi/eew",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["action"], "forward")

            runtime.wait_dispatched(timeout=3.0)
            time.sleep(0.1)

            self.assertEqual(len(received_frames), 1)
            raw = received_frames[0]
            self.assertTrue(raw.endswith(b"\x00"))
            text = raw.decode("cp932")[:-1]
            start_tag = "\r\n<EEWASequence>\r\n"
            end_tag = "\r\n</EEWASequence>\r\n"
            inner = text[text.index(start_tag) + len(start_tag) : text.index(end_tag)]

            lines = inner.split("\n")
            headers = {}
            idx = 0
            while idx < len(lines):
                line = lines[idx].strip("\r\n \t")
                pos = line.find(": ")
                if pos == -1:
                    break
                headers[line[:pos]] = line[pos + 2 :]
                idx += 1
            xml_body = "\n".join(lines[idx:])

            self.assertEqual(headers["Content-Type"], "application/eewa")
            self.assertEqual(headers["X-EEWA-ID"], "xml")
            self.assertEqual(int(headers["X-EEWA-Header"]), 8)
            self.assertEqual(int(headers["X-EEWA-Length"]), len(inner.encode("cp932")))

            root = ET.fromstring(xml_body.replace('encoding="Shift_JIS"', 'encoding="utf-8"'))
            tags = {el.tag: (el.text or "") for el in root}
            self.assertEqual(tags["home_name"], "東京都千代田区（サンプル）")
            self.assertTrue(5 < len(tags["guess_quake"]) < 9)
            self.assertTrue(tags["center_lat"].startswith("+"))
            self.assertTrue(tags["center_lon"].startswith("+"))
            # インストール済みアラーム+ の epicenter.csv が自動検出できていれば 473 が入る
            if len(runtime.epicenter_mapper) > 0:
                self.assertEqual(tags["center_code"], "473")
        finally:
            httpd.shutdown()
            httpd.server_close()
            runtime.shutdown()
            stop_mock.set()
            alarm_srv.close()
            alarm_thread.join(timeout=2.0)


class TestFrozenPathsAndNoConsoleLogging(unittest.TestCase):
    def test_frozen_app_and_bundle_dir_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe_dir = root / "deploy"
            mei_dir = root / "_MEI12345"
            exe_dir.mkdir()
            (mei_dir / "data").mkdir(parents=True)

            fake_exe = exe_dir / "bridge_server.exe"
            fake_exe.write_bytes(b"")
            bundled_table = mei_dir / "data" / "jma2001.json.gz"
            bundled_table.write_bytes(b"dummy")
            local_csv = exe_dir / "epicenter.csv"
            local_csv.write_bytes("473,千葉県東方沖,ちばけんとうほうおき\r\n".encode("cp932"))
            cfg_file = exe_dir / "config.json"
            cfg_file.write_text(
                json.dumps({"observation_point": {"name": "テスト地点", "latitude": 35.0, "longitude": 139.0}}),
                encoding="utf-8",
            )

            with (
                mock.patch.object(sys, "frozen", True, create=True),
                mock.patch.object(sys, "_MEIPASS", str(mei_dir), create=True),
                mock.patch.object(sys, "executable", str(fake_exe)),
            ):
                self.assertTrue(is_frozen())
                self.assertEqual(get_app_dir(), exe_dir.resolve())
                self.assertEqual(get_bundle_dir(), mei_dir.resolve())

                cfg = load_config(cfg_file)
                # logs は EXE 基準 (sys.executable 側) に解決されること
                self.assertEqual(cfg.resolve_runtime_path("logs/bridge.log"), (exe_dir / "logs" / "bridge.log").resolve())
                # jma2001.json.gz は同梱リソース (sys._MEIPASS 側) から解決されること
                self.assertEqual(cfg.resolve_resource_path("data/jma2001.json.gz"), bundled_table.resolve())
                # ローカル epicenter.csv が EXE と同じディレクトリから最優先で読み込まれること
                mapper = EpicenterMapper.from_config(cfg)
                self.assertEqual(mapper.source_path, local_csv.resolve())
                self.assertEqual(mapper.lookup("千葉県東方沖"), 473)

    def test_setup_logging_safe_when_stdout_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "observation_point": {"name": "テスト地点", "latitude": 35.0, "longitude": 139.0},
                        "logging": {"console": True, "file_path": "logs/noconsole.log"},
                    }
                ),
                encoding="utf-8",
            )
            cfg = load_config(cfg_path)
            with mock.patch.object(sys, "stdout", None):
                setup_logging(cfg)
                import logging

                logging.getLogger("test_noconsole").info("noconsole test line")
                for h in list(logging.getLogger().handlers):
                    h.flush()
                    h.close()
                logging.getLogger().handlers.clear()
            log_file = Path(td) / "logs" / "noconsole.log"
            self.assertTrue(log_file.is_file())
            self.assertIn("noconsole test line", log_file.read_text(encoding="utf-8"))


class TestConfigRequirementAndValidation(unittest.TestCase):
    def test_default_observation_point_has_no_hardcoded_location(self) -> None:
        obs = ObservationPointConfig()
        self.assertEqual(obs.name, "")
        self.assertIsNone(obs.latitude)
        self.assertIsNone(obs.longitude)

    def test_missing_config_raises_and_exits_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "config.json"
            with self.assertRaises(FileNotFoundError) as ctx:
                load_config(missing)
            self.assertIn(CONFIG_NOT_FOUND_MESSAGE, str(ctx.exception))

            buf = io.StringIO()
            with (
                mock.patch.object(sys, "stderr", buf),
                mock.patch("bridge_server._show_startup_error_dialog") as mock_dlg,
            ):
                with self.assertRaises(SystemExit) as exit_ctx:
                    bridge_main(["--config", str(missing)])
            self.assertEqual(exit_ctx.exception.code, 1)
            self.assertIn(CONFIG_NOT_FOUND_MESSAGE, buf.getvalue())
            mock_dlg.assert_called_once()
            # ログにもエラーが記録されていること
            log_file = Path(td) / "logs" / "bridge.log"
            self.assertTrue(log_file.is_file())
            self.assertIn("config.json が見つかりません", log_file.read_text(encoding="utf-8"))

    def test_dialog_only_shown_when_frozen_and_headless(self) -> None:
        # CUI / 通常テスト実行ではダイアログを出さないこと
        self.assertFalse(_show_startup_error_dialog("title", "msg"))

        # frozen かつ sys.stderr is None（--noconsole EXE 実行時）のみ MessageBoxW を呼ぶこと
        fake_user32 = mock.MagicMock()
        fake_windll = mock.MagicMock()
        fake_windll.user32 = fake_user32
        fake_ctypes = mock.MagicMock()
        fake_ctypes.windll = fake_windll
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.object(sys, "frozen", True, create=True),
            mock.patch.object(sys, "stderr", None),
            mock.patch.dict(sys.modules, {"ctypes": fake_ctypes}),
        ):
            shown = _show_startup_error_dialog("起動エラー", CONFIG_NOT_FOUND_MESSAGE)
            self.assertTrue(shown)
            fake_user32.MessageBoxW.assert_called_once()
            args = fake_user32.MessageBoxW.call_args[0]
            self.assertIn("config.json が見つかりません", args[1])

    def test_missing_null_or_out_of_range_coords_rejected(self) -> None:
        bad_payloads = [
            {},
            {"observation_point": {"name": "欠落テスト"}},
            {"observation_point": {"name": "経度欠落", "latitude": 35.0}},
            {"observation_point": {"name": "緯度欠落", "longitude": 139.0}},
            {"observation_point": {"name": "緯度null", "latitude": None, "longitude": 139.0}},
            {"observation_point": {"name": "経度null", "latitude": 35.0, "longitude": None}},
            {"observation_point": {"name": "緯度上限超過", "latitude": 90.1, "longitude": 139.0}},
            {"observation_point": {"name": "緯度下限超過", "latitude": -90.1, "longitude": 139.0}},
            {"observation_point": {"name": "経度上限超過", "latitude": 35.0, "longitude": 180.1}},
            {"observation_point": {"name": "経度下限超過", "latitude": 35.0, "longitude": -180.1}},
            {"observation_point": {"name": "文字列緯度", "latitude": "35.0", "longitude": 139.0}},
            {"observation_point": {"name": "真偽値経度", "latitude": 35.0, "longitude": True}},
        ]
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            for payload in bad_payloads:
                p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"Should reject: {payload}"):
                    load_config(p)

            # main() 経由でも非ゼロ終了 (exit code 1) すること
            p.write_text(json.dumps({"observation_point": {"name": "欠落"}}, ensure_ascii=False), encoding="utf-8")
            buf = io.StringIO()
            with mock.patch.object(sys, "stderr", buf):
                with self.assertRaises(SystemExit) as exit_ctx:
                    bridge_main(["--config", str(p)])
            self.assertEqual(exit_ctx.exception.code, 1)
            self.assertIn("latitude", buf.getvalue())

    def test_valid_config_loads_exact_observation_point(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "config.json"
            p.write_text(
                json.dumps(
                    {
                        "observation_point": {
                            "name": "大阪府大阪市中央区（テスト）",
                            "latitude": 34.6863,
                            "longitude": 135.5200,
                            "site_amplification_arv": 1.6,
                            "fault_type_correction_d": "auto",
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            cfg = load_config(p)
            self.assertEqual(cfg.observation_point.name, "大阪府大阪市中央区（テスト）")
            self.assertAlmostEqual(cfg.observation_point.latitude, 34.6863, places=4)
            self.assertAlmostEqual(cfg.observation_point.longitude, 135.5200, places=4)
            self.assertAlmostEqual(cfg.observation_point.site_amplification_arv, 1.6, places=4)
            self.assertEqual(cfg.observation_point.fault_type_correction_d, "auto")


if __name__ == "__main__":
    unittest.main()
