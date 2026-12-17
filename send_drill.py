#!/usr/bin/env python3
"""常駐ブリッジ (POST /kevi/eew) 向け 手動訓練・ダミー KEVi JSON 送信ツール。

KEVi が強震モニタから送出するのと同一形式の EewEvent JSON をローカル常駐ブリッジへ送信し、
走時計算・司・翠川(1999)震度推定・アラーム+ 音声カウントダウン・ESP32 連携を一気通貫で確認できます。

使用例:
  # 千葉県東方沖 M6.8（既定は訓練扱い IsTest=True → アラーム+ で[訓練]発報、ESP32 は誤動作防止で OFF）
  python send_drill.py

  # プリセット選択（chiba-east / tokyo-bay / chiba-south / hokkaido-far / plum-near / update / cancel）
  python send_drill.py --preset tokyo-bay
  python send_drill.py --preset hokkaido-far
  python send_drill.py --preset update
  python send_drill.py --preset cancel

  # 本番相当イベントとして送信（IsTest=False：ESP32 連携動作も含めて確認する場合）
  python send_drill.py --preset chiba-east --real
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

JST = timezone(timedelta(hours=9))


def _make_eew_json(
    *,
    eew_id: str,
    serial_no: int,
    sub_type: str,
    occurrence_at: datetime,
    place: str,
    lat: float,
    lon: float,
    magnitude: float,
    depth: int,
    intensity: str,
    intensity_long: str,
    is_warning: bool,
    is_final: bool = False,
    is_cancelled: bool = False,
    is_temporary: bool = False,
    is_test: bool = True,
) -> dict[str, Any]:
    return {
        "EventType": "Eew",
        "EventId": str(uuid.uuid4()),
        "IsTest": is_test,
        "EventSubType": sub_type,
        "OccurrenceAt": occurrence_at.strftime("%Y-%m-%dT%H:%M:%S"),
        "EewId": eew_id,
        "EewSource": "強震モニタ",
        "SerialNo": serial_no,
        "IsTrueCancelled": False,
        "Intensity": intensity,
        "IntensityLongName": intensity_long,
        "IsAtLeastInt5Lower": intensity in ("int5Lower", "int5Upper", "int6Lower", "int6Upper", "int7"),
        "IsIntensityOver": False,
        "EpicenterPlaceName": place,
        "EpicenterLocation": {"Latitude": lat, "Longitude": lon},
        "Magnitude": magnitude,
        "Depth": depth,
        "IsTemporaryEpicenter": is_temporary,
        "IsWarning": is_warning,
        "WarningAreaCodes": None,
        "WarningAreaNames": None,
        "IsFinal": is_final,
        "IsCancelled": is_cancelled,
        "IsReplay": False,
        "IsTraining": False,
    }


def _post_json(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return json.loads(body)
    except urllib.error.URLError as exc:
        print(
            f"[エラー] ブリッジ ({url}) へ接続できませんでした: {exc}\n"
            "  bridge_server.py が起動しているか確認してください。",
            file=sys.stderr,
        )
        raise SystemExit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="常駐ブリッジへ訓練用 KEVi EewEvent JSON を送信します。")
    parser.add_argument("--url", default="http://127.0.0.1:8765/kevi/eew", help="ブリッジの Webhook URL")
    parser.add_argument(
        "--preset",
        default="chiba-east",
        choices=["chiba-east", "tokyo-bay", "chiba-south", "hokkaido-far", "plum-near", "update", "cancel"],
        help="送信シナリオ（既定: chiba-east）",
    )
    parser.add_argument(
        "--real",
        action="store_true",
        help="IsTest=False として送信する（ESP32 本番トリガー確認時のみ指定）",
    )
    parser.add_argument("--timeout", type=float, default=5.0, help="HTTP タイムアウト秒")
    args = parser.parse_args()

    now = datetime.now(JST)
    occ = now - timedelta(seconds=5)
    eew_id = now.strftime("%Y%m%d%H%M%S")
    is_test = not args.real

    if args.preset == "chiba-east":
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="千葉県東方沖",
                    lat=35.6,
                    lon=140.8,
                    magnitude=6.8,
                    depth=30,
                    intensity="int5Upper",
                    intensity_long="震度5強",
                    is_warning=True,
                    is_test=is_test,
                ),
            )
        ]
    elif args.preset == "tokyo-bay":
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="東京湾",
                    lat=35.5,
                    lon=139.8,
                    magnitude=7.0,
                    depth=30,
                    intensity="int6Lower",
                    intensity_long="震度6弱",
                    is_warning=True,
                    is_test=is_test,
                ),
            )
        ]
    elif args.preset == "chiba-south":
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="千葉県南部",
                    lat=35.1,
                    lon=140.0,
                    magnitude=6.4,
                    depth=20,
                    intensity="int6Lower",
                    intensity_long="震度6弱",
                    is_warning=True,
                    is_test=is_test,
                ),
            )
        ]
    elif args.preset == "hokkaido-far":
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="北海道東方沖",
                    lat=43.0,
                    lon=146.0,
                    magnitude=7.5,
                    depth=40,
                    intensity="int6Lower",
                    intensity_long="震度6弱",
                    is_warning=True,
                    is_test=is_test,
                ),
            )
        ]
    elif args.preset == "plum-near":
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="千葉県北西部",
                    lat=35.6,
                    lon=140.1,
                    magnitude=1.0,
                    depth=10,
                    intensity="int5Lower",
                    intensity_long="震度5弱",
                    is_warning=True,
                    is_temporary=True,
                    is_test=is_test,
                ),
            )
        ]
    elif args.preset == "update":
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="千葉県東方沖",
                    lat=35.6,
                    lon=140.8,
                    magnitude=6.2,
                    depth=30,
                    intensity="int4",
                    intensity_long="震度4",
                    is_warning=False,
                    is_test=is_test,
                ),
            ),
            (
                3,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=2,
                    sub_type="updateNewSerial",
                    occurrence_at=occ,
                    place="千葉県東方沖",
                    lat=35.6,
                    lon=140.8,
                    magnitude=7.0,
                    depth=30,
                    intensity="int5Upper",
                    intensity_long="震度5強",
                    is_warning=True,
                    is_test=is_test,
                ),
            ),
            (
                4,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=3,
                    sub_type="final",
                    occurrence_at=occ,
                    place="千葉県東方沖",
                    lat=35.6,
                    lon=140.8,
                    magnitude=7.1,
                    depth=30,
                    intensity="int5Upper",
                    intensity_long="震度5強",
                    is_warning=True,
                    is_final=True,
                    is_test=is_test,
                ),
            ),
        ]
    else:  # cancel
        events = [
            (
                0,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=1,
                    sub_type="new",
                    occurrence_at=occ,
                    place="千葉県東方沖",
                    lat=35.6,
                    lon=140.8,
                    magnitude=6.8,
                    depth=30,
                    intensity="int5Upper",
                    intensity_long="震度5強",
                    is_warning=True,
                    is_test=is_test,
                ),
            ),
            (
                4,
                _make_eew_json(
                    eew_id=eew_id,
                    serial_no=2,
                    sub_type="cancel",
                    occurrence_at=occ,
                    place="千葉県東方沖",
                    lat=35.6,
                    lon=140.8,
                    magnitude=6.8,
                    depth=30,
                    intensity="unknown",
                    intensity_long="震度不明",
                    is_warning=False,
                    is_final=True,
                    is_cancelled=True,
                    is_test=is_test,
                ),
            ),
        ]

    mode_label = "訓練モード (IsTest=True)" if is_test else "本番相当 (IsTest=False)"
    print(f"プリセット={args.preset} | {mode_label} | 送信先={args.url}")
    for wait_s, payload in events:
        if wait_s > 0:
            time.sleep(wait_s)
        res = _post_json(args.url, payload, args.timeout)
        print(
            f"  第{payload['SerialNo']}報 ({payload['EventSubType']}) -> "
            f"action={res.get('action')} reason={res.get('reason')} "
            f"推定震度={res.get('estimated_intensity')} (計測={res.get('instrumental_intensity')}) "
            f"距離={res.get('epicentral_distance_km')}km 到達={res.get('arrive_time')} esp32={res.get('esp32_action')}"
        )


if __name__ == "__main__":
    main()
