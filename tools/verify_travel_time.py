#!/usr/bin/env python3
"""JMA2001 走時計算 (core/travel_time.py) と XML 時刻変換 (core/alarm_client.py) の精度検証ツール。

検証項目:
  (a) data/jma2001.json.gz の格子点 (深さ 0/10/30/60/100/300/700km × 距離 0/10/50/100/200/500/1000/2000km)
      および中間点の双線形補間精度（3x3 二次ラグランジュ補間との最大差分含む）、単調性、範囲外入力時の安全な挙動
  (b) OriginTime + S波走時 -> アラーム+ 向け XML (<obs_time>, <arrive_time>) 変換における
      JST タイムゾーン変換・丸め誤差の検証（1秒以上のズレが発生しないことを確認）
  (c) （任意）--kevi-table で KEVi の tjma2001.mpk.lz4 を指定した場合、全格子点の差分（最大誤差秒）を照合

使用例:
  python tools/verify_travel_time.py
  python tools/verify_travel_time.py --kevi-table /path/to/tjma2001.mpk.lz4
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import json
import math
import struct
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from core.alarm_client import build_alarm_xml
from core.models import JST, parse_kevi_datetime
from core.state import AlarmDispatchPayload
from core.travel_time import Jma2001TravelTimeCalculator, SimpleVelocityTravelTimeCalculator

CHECK_DEPTHS = [0, 10, 30, 60, 100, 300, 700]
CHECK_DISTS = [0, 10, 50, 100, 200, 500, 1000, 2000]
MID_DEPTHS = [1, 5, 15, 25, 45, 82.5, 155, 250, 450, 650]
MID_DISTS = [1, 5, 15, 37.5, 72.5, 147.5, 255, 505, 1005, 1995]


def _lagrange3(x: float, xs: list[float], ys: list[float]) -> float:
    """3点ラグランジュ二次補間。"""
    x0, x1, x2 = xs
    y0, y1, y2 = ys
    l0 = ((x - x1) * (x - x2)) / ((x0 - x1) * (x0 - x2))
    l1 = ((x - x0) * (x - x2)) / ((x1 - x0) * (x1 - x2))
    l2 = ((x - x0) * (x - x1)) / ((x2 - x0) * (x2 - x1))
    return y0 * l0 + y1 * l1 + y2 * l2


def _pick_3_indices(grid: list[int], val: float) -> tuple[int, int, int]:
    idx = bisect.bisect_left(grid, val)
    if idx <= 1:
        return (0, 1, 2)
    if idx >= len(grid) - 1:
        n = len(grid)
        return (n - 3, n - 2, n - 1)
    # 左右近い方を中央にする
    if abs(val - grid[idx - 1]) <= abs(grid[idx] - val):
        c = idx - 1
    else:
        c = idx
    c = max(1, min(len(grid) - 2, c))
    return (c - 1, c, c + 1)


def _quadratic_interp_jma2001(calc: Jma2001TravelTimeCalculator, dist_km: float, depth_km: float) -> tuple[float, float]:
    """JMA 推奨の 3×3 二次補間による参照値（P波秒, S波秒）。"""
    z_idxs = _pick_3_indices(calc._depths, depth_km)
    zs = [float(calc._depths[i]) for i in z_idxs]
    p_at_z: list[float] = []
    s_at_z: list[float] = []
    for zi in z_idxs:
        z = calc._depths[zi]
        dists, p_ms, s_ms = calc._rows[z]
        d_idxs = _pick_3_indices(dists, dist_km)
        xs = [float(dists[j]) for j in d_idxs]
        ps = [p_ms[j] / 1000.0 for j in d_idxs]
        ss = [s_ms[j] / 1000.0 for j in d_idxs]
        p_at_z.append(_lagrange3(dist_km, xs, ps))
        s_at_z.append(_lagrange3(dist_km, xs, ss))
    return _lagrange3(depth_km, zs, p_at_z), _lagrange3(depth_km, zs, s_at_z)


def _decode_kevi_mpk_lz4(path: Path) -> dict[tuple[int, int], tuple[int, int]]:
    """KEVi の Assets/tjma2001.mpk.lz4 (MessagePack Lz4BlockArray) を stdlib のみでデコードする。"""
    raw = path.read_bytes()

    def lz4_decompress_block(src: bytes, expected_len: int) -> bytes:
        out = bytearray()
        i = 0
        n = len(src)
        while i < n:
            token = src[i]
            i += 1
            lit_len = token >> 4
            if lit_len == 15:
                while True:
                    b = src[i]
                    i += 1
                    lit_len += b
                    if b != 255:
                        break
            out.extend(src[i : i + lit_len])
            i += lit_len
            if i >= n:
                break
            offset = src[i] | (src[i + 1] << 8)
            i += 2
            match_len = (token & 0x0F) + 4
            if (token & 0x0F) == 15:
                while True:
                    b = src[i]
                    i += 1
                    match_len += b
                    if b != 255:
                        break
            start = len(out) - offset
            for k in range(match_len):
                out.append(out[start + k])
        if len(out) != expected_len:
            raise ValueError(f"LZ4展開長不一致: expected={expected_len}, got={len(out)}")
        return bytes(out)

    class MpReader:
        def __init__(self, data: bytes) -> None:
            self.d = data
            self.pos = 0

        def read(self):
            b = self.d[self.pos]
            self.pos += 1
            if b <= 0x7F:
                return b
            if b >= 0xE0:
                return b - 256
            if 0x90 <= b <= 0x9F:
                return [self.read() for _ in range(b & 0x0F)]
            if b == 0xDC:
                n = struct.unpack_from(">H", self.d, self.pos)[0]
                self.pos += 2
                return [self.read() for _ in range(n)]
            if b == 0xDD:
                n = struct.unpack_from(">I", self.d, self.pos)[0]
                self.pos += 4
                return [self.read() for _ in range(n)]
            if b == 0xC4:
                n = self.d[self.pos]
                self.pos += 1
                v = self.d[self.pos : self.pos + n]
                self.pos += n
                return v
            if b == 0xC5:
                n = struct.unpack_from(">H", self.d, self.pos)[0]
                self.pos += 2
                v = self.d[self.pos : self.pos + n]
                self.pos += n
                return v
            if b == 0xC6:
                n = struct.unpack_from(">I", self.d, self.pos)[0]
                self.pos += 4
                v = self.d[self.pos : self.pos + n]
                self.pos += n
                return v
            if b == 0xC7:
                n = self.d[self.pos]
                ext_type = struct.unpack_from(">b", self.d, self.pos + 1)[0]
                self.pos += 2
                v = self.d[self.pos : self.pos + n]
                self.pos += n
                return ("ext", ext_type, v)
            if b == 0xC8:
                n = struct.unpack_from(">H", self.d, self.pos)[0]
                ext_type = struct.unpack_from(">b", self.d, self.pos + 2)[0]
                self.pos += 3
                v = self.d[self.pos : self.pos + n]
                self.pos += n
                return ("ext", ext_type, v)
            if b == 0xC9:
                n = struct.unpack_from(">I", self.d, self.pos)[0]
                ext_type = struct.unpack_from(">b", self.d, self.pos + 4)[0]
                self.pos += 5
                v = self.d[self.pos : self.pos + n]
                self.pos += n
                return ("ext", ext_type, v)
            if b == 0xCC:
                v = self.d[self.pos]
                self.pos += 1
                return v
            if b == 0xCD:
                v = struct.unpack_from(">H", self.d, self.pos)[0]
                self.pos += 2
                return v
            if b == 0xCE:
                v = struct.unpack_from(">I", self.d, self.pos)[0]
                self.pos += 4
                return v
            if b == 0xD0:
                v = struct.unpack_from(">b", self.d, self.pos)[0]
                self.pos += 1
                return v
            if b == 0xD1:
                v = struct.unpack_from(">h", self.d, self.pos)[0]
                self.pos += 2
                return v
            if b == 0xD2:
                v = struct.unpack_from(">i", self.d, self.pos)[0]
                self.pos += 4
                return v
            raise ValueError(f"Unsupported msgpack byte 0x{b:02x}")

    outer = MpReader(raw).read()
    len_reader = MpReader(outer[0][2])
    lengths = []
    while len_reader.pos < len(outer[0][2]):
        lengths.append(len_reader.read())
    uncompressed = bytearray()
    for exp_len, comp_block in zip(lengths, outer[1:]):
        uncompressed.extend(lz4_decompress_block(comp_block, exp_len))
    items = MpReader(bytes(uncompressed)).read()
    return {(int(depth), int(dist)): (int(p_ms), int(s_ms)) for p_ms, s_ms, depth, dist in items}


def verify_grid_and_interpolation(table_path: Path) -> bool:
    print("=" * 84)
    print("[a] JMA2001 格子点・中間点 双線形補間精度 & 範囲外入力クランプ検証")
    print("=" * 84)

    simple = SimpleVelocityTravelTimeCalculator(vp_km_s=6.0, vs_km_s=3.5)
    calc = Jma2001TravelTimeCalculator(table_path, simple)

    with gzip.open(table_path, "rt", encoding="utf-8") as f:
        raw = json.load(f)

    total_points = sum(len(v) for v in raw["table"].values())
    print(f"  テーブル構造: 深さ {len(calc._depths)} 層 ({calc._depths[0]}..{calc._depths[-1]} km), "
          f"最大距離 {calc._max_dist_km:.0f} km, 総格子点数={total_points}")

    # 1. 指定格子点の完全一致確認
    max_grid_err = 0.0
    print("\n  [指定格子点 S波走時 (秒) / P波走時 (秒)]")
    header = "  深さ\\距離 | " + " ".join(f"{d:>7d}k" for d in CHECK_DISTS)
    print(header)
    print("  " + "-" * (len(header) - 2))
    for depth in CHECK_DEPTHS:
        row_map = {int(e[0]): (int(e[1]) / 1000.0, int(e[2]) / 1000.0) for e in raw["table"][str(depth)]}
        vals = []
        for dist in CHECK_DISTS:
            res = calc.calculate(float(dist), float(depth))
            ref_p, ref_s = row_map[dist]
            err = max(abs(res.p_seconds - ref_p), abs(res.s_seconds - ref_s))
            max_grid_err = max(max_grid_err, err)
            assert res.method_used == "jma2001"
            assert res.p_seconds <= res.s_seconds + 1e-9
            vals.append(f"{res.s_seconds:7.2f}s")
        print(f"  {depth:>6d} km | " + " ".join(vals))
    print(f"  => 指定格子点 ({len(CHECK_DEPTHS) * len(CHECK_DISTS)} 点) の元表との最大誤差: {max_grid_err:.6f} 秒")

    # 2. 全格子点の単調性検証（同一深さで距離増加に対し P/S 走時が非減少 & P <= S）
    mono_violations = 0
    for z in calc._depths:
        dists, p_ms, s_ms = calc._rows[z]
        for i in range(len(dists)):
            if p_ms[i] > s_ms[i]:
                mono_violations += 1
            if i > 0 and (p_ms[i] < p_ms[i - 1] or s_ms[i] < s_ms[i - 1]):
                mono_violations += 1
    print(f"  => 全 {total_points} 格子点の物理単調性チェック (P<=S, 距離非減少): 違反={mono_violations} 件")

    # 3. 中間点での双線形補間 vs 3x3 二次補間（JMA推奨）比較
    max_s_diff = 0.0
    max_p_diff = 0.0
    worst_case = (0.0, 0.0, 0.0, 0.0)
    for depth in MID_DEPTHS:
        for dist in MID_DISTS:
            res = calc.calculate(dist, depth)
            qp, qs = _quadratic_interp_jma2001(calc, dist, depth)
            dp = abs(res.p_seconds - qp)
            ds = abs(res.s_seconds - qs)
            max_p_diff = max(max_p_diff, dp)
            if ds > max_s_diff:
                max_s_diff = ds
                worst_case = (depth, dist, res.s_seconds, qs)
            assert res.method_used == "jma2001"
            assert res.p_seconds < res.s_seconds

    print(f"  => 中間点 ({len(MID_DEPTHS) * len(MID_DISTS)} 点) 双線形補間 vs 3×3二次補間 差分:")
    print(f"     P波最大差: {max_p_diff:.4f} 秒 | S波最大差: {max_s_diff:.4f} 秒 "
          f"(最大箇所: 深さ={worst_case[0]}km, 距離={worst_case[1]}km, 双線形={worst_case[2]:.3f}s, 二次={worst_case[3]:.3f}s)")

    # 4. 範囲外・異常入力の安全なクランプ／フォールバック検証
    edge_cases = [
        ("負の距離 (-10km, D=30km)", -10.0, 30.0, "jma2001"),
        ("負の深さ (50km, D=-5km)", 50.0, -5.0, "jma2001"),
        ("両方負 (-5km, D=-5km)", -5.0, -5.0, "jma2001"),
        ("境界最大 (2000km, D=700km)", 2000.0, 700.0, "jma2001"),
        ("距離超過 (2001km, D=30km)", 2001.0, 30.0, "simple"),
        ("深さ超過 (100km, D=701km)", 100.0, 701.0, "simple"),
        ("NaN 入力 (NaN, D=30km)", float("nan"), 30.0, "jma2001"),
        ("Inf 入力 (100km, D=inf)", 100.0, float("inf"), "jma2001"),
    ]
    print("\n  [範囲外・異常入力の安全性チェック]")
    all_ok = (max_grid_err == 0.0 and mono_violations == 0)
    for label, dist, depth, expected_method in edge_cases:
        res = calc.calculate(dist, depth)
        finite = math.isfinite(res.p_seconds) and math.isfinite(res.s_seconds)
        ok = finite and res.method_used == expected_method and 0.0 <= res.p_seconds <= res.s_seconds + 1e-9
        all_ok = all_ok and ok
        print(f"    {label:28s} -> method={res.method_used:7s} P={res.p_seconds:7.2f}s S={res.s_seconds:7.2f}s [{'PASS' if ok else 'FAIL'}]")

    return all_ok


def verify_xml_time_conversion(table_path: Path) -> bool:
    print("\n" + "=" * 84)
    print("[b] OriginTime + S波走時 -> アラーム+ XML (<obs_time>/<arrive_time>) 時刻変換検証")
    print("=" * 84)

    simple = SimpleVelocityTravelTimeCalculator()
    calc = Jma2001TravelTimeCalculator(table_path, simple)

    # タイムゾーン表現バリエーション（すべて同一の JST 2026-12-16 18:30:00.xxx を指す）
    tz_cases = [
        ("JST naive (KEVi標準)", "2026-12-16T18:30:00", 0.0),
        ("JST +09:00", "2026-12-16T18:30:00+09:00", 0.0),
        ("UTC Z", "2026-12-16T09:30:00Z", 0.0),
        ("JST .490 (+09:00)", "2026-12-16T18:30:00.490000+09:00", 0.49),
        ("JST .510 (+09:00)", "2026-12-16T18:30:00.510000+09:00", 0.51),
        ("UTC .999Z", "2026-12-16T09:30:00.999000Z", 0.999),
    ]
    sample_geoms = [
        (15.0, 10.0),
        (52.3, 30.0),
        (102.7, 30.0),
        (185.4, 60.0),
        (341.2, 80.0),
        (612.8, 350.0),
    ]

    max_err_new = 0.0
    max_err_old_trunc = 0.0
    sum_err_new = 0.0
    sum_err_old = 0.0
    count = 0
    ge_1s_new = 0

    for label, iso_str, _ in tz_cases:
        obs_dt = parse_kevi_datetime(iso_str)
        assert obs_dt is not None
        for dist, depth in sample_geoms:
            tt = calc.calculate(dist, depth)
            exact_arrive = obs_dt + timedelta(seconds=tt.s_seconds)
            payload = AlarmDispatchPayload(
                eew_id="20261216183000",
                eq_id_uint64=20261216183000,
                report_no=1,
                is_final=False,
                is_cancel=False,
                is_jma_training=False,
                is_wni_training=False,
                announced_office=3,
                obs_time=obs_dt,
                announced_time=obs_dt + timedelta(seconds=5),
                arrive_time=exact_arrive,
                center_code=473,
                center_lat=35.6,
                center_lon=140.8,
                magnitude=6.0,
                depth_km=int(depth),
                max_intensity_code=5,
                guess_intensity_code=4,
                home_name="テスト地点",
            )
            xml_str = build_alarm_xml(payload)
            root = ET.fromstring(xml_str.replace('encoding="Shift_JIS"', 'encoding="utf-8"'))
            arrive_tag = root.findtext("arrive_time") or ""
            obs_tag = root.findtext("obs_time") or ""
            parsed_arrive = datetime.strptime(arrive_tag, "%Y%m%d%H%M%S").replace(tzinfo=JST)
            parsed_obs = datetime.strptime(obs_tag, "%Y%m%d%H%M%S").replace(tzinfo=JST)

            # 修正後（最近接秒丸め + 明示 JST 変換）の誤差
            err_new = (parsed_arrive - exact_arrive).total_seconds()
            obs_err = (parsed_obs - obs_dt).total_seconds()
            assert abs(obs_err) <= 0.500001, f"obs_time 誤差超過: {obs_err}"

            # 参考: 旧実装（単純 strftime 切り捨て）だった場合の誤差
            old_trunc = datetime.strptime(exact_arrive.astimezone(JST).strftime("%Y%m%d%H%M%S"), "%Y%m%d%H%M%S").replace(tzinfo=JST)
            err_old = (old_trunc - exact_arrive).total_seconds()

            max_err_new = max(max_err_new, abs(err_new))
            max_err_old_trunc = max(max_err_old_trunc, abs(err_old))
            sum_err_new += err_new
            sum_err_old += err_old
            if abs(err_new) >= 1.0:
                ge_1s_new += 1
            count += 1

    # 非 JST tzinfo のまま直接 AlarmDispatchPayload に渡されたケースも確認
    utc_dt = datetime(2026, 12, 16, 9, 30, 0, 600_000, tzinfo=timezone.utc)
    payload_utc = AlarmDispatchPayload(
        eew_id="20261216183000",
        eq_id_uint64=20261216183000,
        report_no=1,
        is_final=False,
        is_cancel=False,
        is_jma_training=False,
        is_wni_training=False,
        announced_office=3,
        obs_time=utc_dt,
        announced_time=utc_dt + timedelta(seconds=5),
        arrive_time=utc_dt + timedelta(seconds=20.2),
        center_code=473,
        center_lat=35.6,
        center_lon=140.8,
        magnitude=6.0,
        depth_km=30,
        max_intensity_code=5,
        guess_intensity_code=4,
        home_name="テスト地点",
    )
    root_utc = ET.fromstring(build_alarm_xml(payload_utc).replace('encoding="Shift_JIS"', 'encoding="utf-8"'))
    utc_ok = (
        root_utc.findtext("obs_time") == "20261216183001"
        and root_utc.findtext("arrive_time") == "20261216183021"
    )

    print(f"  テストケース数                  : {count} 件 (TZ種別={len(tz_cases)} × 震源幾何={len(sample_geoms)}) + UTC直渡し検証")
    print(f"  現行実装 (JST明示+四捨五入)     : 最大絶対誤差={max_err_new:.4f} 秒, 平均誤差={sum_err_new/count:+.4f} 秒, 1秒以上ズレ={ge_1s_new} 件")
    print(f"  参考: 旧実装 (単純strftime切捨) : 最大絶対誤差={max_err_old_trunc:.4f} 秒, 平均誤差={sum_err_old/count:+.4f} 秒 (常に遅れ方向へ偏り)")
    print(f"  UTC timezone 直渡し -> JST変換  : {'PASS' if utc_ok else 'FAIL'} (arrive_time={root_utc.findtext('arrive_time')})")

    return (max_err_new <= 0.500001 and ge_1s_new == 0 and utc_ok)


def verify_against_kevi_table(table_path: Path, kevi_path: Path) -> bool:
    print("\n" + "=" * 84)
    print("[c] KEVi 元走時表 (tjma2001.mpk.lz4) 全格子点照合")
    print("=" * 84)

    with gzip.open(table_path, "rt", encoding="utf-8") as f:
        raw = json.load(f)
    bridge_map: dict[tuple[int, int], tuple[int, int]] = {}
    for z_str, entries in raw["table"].items():
        z = int(z_str)
        for dist, p_ms, s_ms in entries:
            bridge_map[(z, int(dist))] = (int(p_ms), int(s_ms))

    kevi_map = _decode_kevi_mpk_lz4(kevi_path)
    missing_in_bridge = set(kevi_map.keys()) - set(bridge_map.keys())
    extra_in_bridge = set(bridge_map.keys()) - set(kevi_map.keys())
    max_p_ms_diff = 0
    max_s_ms_diff = 0
    for k in kevi_map.keys() & bridge_map.keys():
        kp, ks = kevi_map[k]
        bp, bs = bridge_map[k]
        max_p_ms_diff = max(max_p_ms_diff, abs(kp - bp))
        max_s_ms_diff = max(max_s_ms_diff, abs(ks - bs))

    print(f"  KEVi 元格子点数 : {len(kevi_map)} 点")
    print(f"  Bridge 格子点数 : {len(bridge_map)} 点")
    print(f"  欠損 / 余剰     : {len(missing_in_bridge)} / {len(extra_in_bridge)} 点")
    print(f"  最大誤差        : P波={max_p_ms_diff / 1000.0:.6f} 秒, S波={max_s_ms_diff / 1000.0:.6f} 秒")
    return not missing_in_bridge and not extra_in_bridge and max_p_ms_diff == 0 and max_s_ms_diff == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="JMA2001 走時計算・XML時刻変換の精度検証ツール")
    parser.add_argument(
        "--table",
        type=Path,
        default=BRIDGE_DIR / "data" / "jma2001.json.gz",
        help="検証対象の jma2001.json.gz パス",
    )
    parser.add_argument(
        "--kevi-table",
        type=Path,
        default=None,
        help="照合用 KEVi tjma2001.mpk.lz4 のパス（任意）",
    )
    args = parser.parse_args()

    ok_a = verify_grid_and_interpolation(args.table)
    ok_b = verify_xml_time_conversion(args.table)
    ok_c = True
    if args.kevi_table is not None:
        ok_c = verify_against_kevi_table(args.table, args.kevi_table)

    overall = ok_a and ok_b and ok_c
    print("\n" + "=" * 84)
    print(f"総合判定: {'ALL PASS' if overall else 'FAILED'}")
    print("=" * 84)
    return 0 if overall else 1


if __name__ == "__main__":
    raise SystemExit(main())
