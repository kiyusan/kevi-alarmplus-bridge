#!/usr/bin/env python3
"""P2P地震情報 API v2 実測データを用いた推定震度 (core/intensity.py) ベンチマークツール。

特徴:
- P2P地震情報 JSON API v2 (GET https://api.p2pquake.net/v2/jma/quake, quake_type=DetailScale) から
  過去の地震と観測点別実測震度を取得し、core/intensity.py の推定震度と比較・集計する。
- 公式レート制限 (10リクエスト/分) を遵守するため、API ページング時に必ず 7 秒以上待機する。
- 取得した生 JSON は logs/cache/ (.gitignore 対象) に保存し、2回目以降はキャッシュを再利用する。
- 観測地点・座標はコードにハードコードせず、--config または CLI 引数で汎用指定する。

使用例:
  # config.json の設定を読み込んでベンチマーク（都道府県・観測点名は --pref / --addr で指定）
  python tools/benchmark_intensity.py --config config.json --pref 千葉県 --addr <観測点/市区町村>

  # CLI 引数のみで指定（例: 東京駅・千代田区大手町）
  python tools/benchmark_intensity.py --pref 東京都 --addr 千代田区 --lat 35.6812 --lon 139.7671 --arv 1.4
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BRIDGE_DIR = Path(__file__).resolve().parent.parent
if str(BRIDGE_DIR) not in sys.path:
    sys.path.insert(0, str(BRIDGE_DIR))

from core.config import load_config
from core.intensity import estimate_pgv_and_intensity_si_midorikawa
from core.models import CODE_TO_SHORT_NAME, intensity_code_from_instrumental
from core.travel_time import epicentral_distance_km

API_URL = "https://api.p2pquake.net/v2/jma/quake"
MIN_RATE_LIMIT_SLEEP_SEC = 7.0  # P2P地震情報 API v2 公式制限: 1分10回以下

# P2P地震情報 scale -> (ブリッジ震度コード 1..9, 計測震度階級中央値)
P2P_SCALE_MAP: dict[int, tuple[int, float]] = {
    10: (1, 1.00),  # 震度1 [0.5, 1.5)
    20: (2, 2.00),  # 震度2 [1.5, 2.5)
    30: (3, 3.00),  # 震度3 [2.5, 3.5)
    40: (4, 4.00),  # 震度4 [3.5, 4.5)
    45: (5, 4.75),  # 震度5弱 [4.5, 5.0)
    50: (6, 5.25),  # 震度5強 [5.0, 5.5)
    55: (7, 5.75),  # 震度6弱 [5.5, 6.0)
    60: (8, 6.25),  # 震度6強 [6.0, 6.5)
    70: (9, 6.75),  # 震度7 [6.5, ∞)
}

_PREF_RE = re.compile(r"^(北海道|東京都|(?:京都|大阪)府|.{2,3}県)(.*)$")
_MUNI_RE = re.compile(r"^(.+?[市区町村])")


@dataclass(frozen=True)
class ObservedSample:
    time_str: str
    hypo_name: str
    lat: float
    lon: float
    depth_km: float
    magnitude: float
    epicentral_dist_km: float
    obs_scale: int
    obs_code: int
    obs_instr_mid: float
    matched_addrs: tuple[str, ...]


@dataclass(frozen=True)
class EvaluatedSample:
    sample: ObservedSample
    est_pgv: float
    est_instr: float
    est_code: int

    @property
    def rank_diff(self) -> int:
        return self.est_code - self.sample.obs_code

    @property
    def instr_diff(self) -> float:
        return self.est_instr - self.sample.obs_instr_mid


def _infer_pref_and_addr(place_name: str) -> tuple[str | None, str | None]:
    """観測地点名（例: '東京都千代田区...'）から都道府県・市区町村を推定する。"""
    cleaned = place_name.strip()
    m = _PREF_RE.match(cleaned)
    if not m:
        return None, None
    pref, rest = m.group(1), m.group(2)
    m2 = _MUNI_RE.match(rest)
    addr = m2.group(1) if m2 else (rest[:4] if rest else None)
    return pref, addr


def _cache_file_path(cache_dir: Path, pref: str | None, min_scale: int, limit: int, offset: int) -> Path:
    key = f"DetailScale|pref={pref or 'ALL'}|min={min_scale}|limit={limit}|offset={offset}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
    return cache_dir / f"p2pquake_{digest}_off{offset}.json"


def _fetch_page(
    *,
    cache_dir: Path,
    pref: str | None,
    min_scale: int,
    limit: int,
    offset: int,
    refresh: bool,
    sleep_sec: float,
    last_http_ts: list[float],
) -> list[dict[str, Any]]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = _cache_file_path(cache_dir, pref, min_scale, limit, offset)

    if not refresh and cache_path.is_file():
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return data

    # 公式レート制限遵守（前回 HTTP リクエストから必ず sleep_sec 以上待機）
    if last_http_ts[0] > 0.0:
        elapsed = time.monotonic() - last_http_ts[0]
        wait = sleep_sec - elapsed
        if wait > 0:
            print(f"  [RateLimit] API 待機中 ({wait:.1f}秒)...", flush=True)
            time.sleep(wait)

    params: list[tuple[str, str]] = [
        ("quake_type", "DetailScale"),
        ("limit", str(limit)),
        ("offset", str(offset)),
    ]
    if pref:
        params.append(("prefectures[]", f"{pref},{min_scale}"))
    else:
        params.append(("min_scale", str(min_scale)))

    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "kevi-alarm-bridge-benchmark/1.0",
        },
        method="GET",
    )

    for attempt in range(3):
        last_http_ts[0] = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                raw_text = resp.read().decode("utf-8")
            parsed = json.loads(raw_text)
            if not isinstance(parsed, list):
                raise RuntimeError(f"予期しない API 応答形式です: {type(parsed).__name__}")
            cache_path.write_text(raw_text, encoding="utf-8")
            print(f"  [API] offset={offset} 取得完了: {len(parsed)} 件 -> キャッシュ保存", flush=True)
            return parsed
        except urllib.error.HTTPError as exc:
            if exc.code == 429 and attempt < 2:
                backoff = max(15.0, sleep_sec * 2.0)
                print(f"  [API] HTTP 429 レート制限検出。{backoff:.0f}秒待機して再試行します...", flush=True)
                time.sleep(backoff)
                continue
            raise RuntimeError(f"P2P地震情報 API エラー (HTTP {exc.code}): {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"P2P地震情報 API 接続エラー: {exc}") from exc

    return []


def collect_samples(
    *,
    pref: str,
    addr_query: str,
    site_lat: float,
    site_lon: float,
    cache_dir: Path,
    target_count: int,
    max_pages: int,
    min_scale: int,
    agg: str,
    refresh: bool,
    sleep_sec: float,
) -> tuple[list[ObservedSample], Counter[str], int]:
    """API（またはキャッシュ）から対象観測点の実測サンプルを重複排除して抽出する。"""
    dedup: dict[tuple[str, str], ObservedSample] = {}
    station_counter: Counter[str] = Counter()
    total_raw_records = 0
    last_http_ts = [0.0]
    limit = 100

    for page_idx in range(max_pages):
        offset = page_idx * limit
        records = _fetch_page(
            cache_dir=cache_dir,
            pref=pref,
            min_scale=min_scale,
            limit=limit,
            offset=offset,
            refresh=refresh,
            sleep_sec=sleep_sec,
            last_http_ts=last_http_ts,
        )
        if not records:
            break
        total_raw_records += len(records)

        for rec in records:
            eq = rec.get("earthquake") or {}
            hypo = eq.get("hypocenter") or {}
            lat = hypo.get("latitude")
            lon = hypo.get("longitude")
            depth = hypo.get("depth")
            mag = hypo.get("magnitude")
            time_str = str(eq.get("time") or "").strip()
            hypo_name = str(hypo.get("name") or "不明").strip()

            # 震源情報欠損レコードを除外（P2P API では不明値が -200 / -1 になる）
            if lat is None or lon is None or depth is None or mag is None:
                continue
            if lat < -90 or lat > 90 or lon < -180 or lon > 180:
                continue
            if depth < 0 or mag <= 0:
                continue

            points = rec.get("points") or []
            matched_scales: list[int] = []
            matched_addrs: list[str] = []
            for pt in points:
                if str(pt.get("pref") or "") != pref:
                    continue
                addr = str(pt.get("addr") or "")
                if addr_query and addr_query not in addr:
                    continue
                scale = pt.get("scale")
                if isinstance(scale, int) and scale in P2P_SCALE_MAP and scale >= min_scale:
                    matched_scales.append(scale)
                    matched_addrs.append(addr)

            if not matched_scales:
                continue

            if agg == "median":
                obs_scale = int(statistics.median_high(matched_scales))
            elif agg == "first":
                obs_scale = matched_scales[0]
            else:  # "max"
                obs_scale = max(matched_scales)

            obs_code, obs_instr_mid = P2P_SCALE_MAP[obs_scale]
            dist_km = epicentral_distance_km(float(lat), float(lon), site_lat, site_lon)

            key = (time_str, hypo_name)
            # 同一地震に複数電文がある場合、最新の先頭取得レコード（DetailScale 新着順）を優先
            if key not in dedup:
                dedup[key] = ObservedSample(
                    time_str=time_str,
                    hypo_name=hypo_name,
                    lat=float(lat),
                    lon=float(lon),
                    depth_km=float(depth),
                    magnitude=float(mag),
                    epicentral_dist_km=dist_km,
                    obs_scale=obs_scale,
                    obs_code=obs_code,
                    obs_instr_mid=obs_instr_mid,
                    matched_addrs=tuple(sorted(set(matched_addrs))),
                )
                for a in set(matched_addrs):
                    station_counter[a] += 1

        if len(dedup) >= target_count:
            break
        if len(records) < limit:
            break

    samples = sorted(dedup.values(), key=lambda s: s.time_str, reverse=True)
    return samples, station_counter, total_raw_records


def evaluate_samples(
    samples: list[ObservedSample],
    *,
    arv: float,
    fault_d: float | str,
) -> list[EvaluatedSample]:
    results: list[EvaluatedSample] = []
    for s in samples:
        pgv, instr = estimate_pgv_and_intensity_si_midorikawa(
            magnitude_jma=s.magnitude,
            epicentral_dist_km=s.epicentral_dist_km,
            depth_km=s.depth_km,
            site_amplification_arv=arv,
            fault_type_correction_d=fault_d,
        )
        code = intensity_code_from_instrumental(instr)
        results.append(EvaluatedSample(sample=s, est_pgv=pgv, est_instr=instr, est_code=code))
    return results


def summarize(evaluated: list[EvaluatedSample]) -> dict[str, Any]:
    n = len(evaluated)
    if n == 0:
        return {"count": 0}
    exact = sum(1 for e in evaluated if e.rank_diff == 0)
    within1 = sum(1 for e in evaluated if abs(e.rank_diff) <= 1)
    rank_diffs = [e.rank_diff for e in evaluated]
    instr_diffs = [e.instr_diff for e in evaluated]

    def _binary(thresh: int) -> dict[str, int]:
        tp = sum(1 for e in evaluated if e.sample.obs_code >= thresh and e.est_code >= thresh)
        fn = sum(1 for e in evaluated if e.sample.obs_code >= thresh and e.est_code < thresh)
        fp = sum(1 for e in evaluated if e.sample.obs_code < thresh and e.est_code >= thresh)
        tn = sum(1 for e in evaluated if e.sample.obs_code < thresh and e.est_code < thresh)
        return {"tp": tp, "fn": fn, "fp": fp, "tn": tn, "obs_pos": tp + fn}

    return {
        "count": n,
        "exact_rate": exact / n,
        "exact_count": exact,
        "within1_rate": within1 / n,
        "within1_count": within1,
        "mean_rank_err": sum(rank_diffs) / n,
        "mae_rank": sum(abs(d) for d in rank_diffs) / n,
        "rmse_rank": math.sqrt(sum(d * d for d in rank_diffs) / n),
        "mean_instr_err": sum(instr_diffs) / n,
        "mae_instr": sum(abs(d) for d in instr_diffs) / n,
        "rmse_instr": math.sqrt(sum(d * d for d in instr_diffs) / n),
        "ge3": _binary(3),
        "ge4": _binary(4),
    }


def print_report(
    *,
    label: str,
    pref: str,
    addr_query: str,
    site_lat: float,
    site_lon: float,
    arv: float,
    fault_d: float | str,
    samples: list[ObservedSample],
    station_counter: Counter[str],
    total_raw_records: int,
) -> None:
    d_disp = "auto (D>=60km:+0.12)" if isinstance(fault_d, str) else f"{fault_d:.2f}"
    print("=" * 84)
    print(f"推定震度ベンチマーク結果: {label}")
    print("=" * 84)
    print(f"  検索条件   : pref={pref} / addr部分一致='{addr_query}' (取得生レコード={total_raw_records}件)")
    print(f"  計算座標   : lat={site_lat:.4f}, lon={site_lon:.4f} | 基準 ARV={arv:.2f}, d={d_disp}")
    if samples:
        print(f"  対象期間   : {samples[-1].time_str} 〜 {samples[0].time_str} (重複排除後 {len(samples)} 件)")
    top_stations = ", ".join(f"{name}({cnt})" for name, cnt in station_counter.most_common(6))
    print(f"  一致観測点 : {top_stations or '(なし)'}")

    if not samples:
        print("\n[警告] 条件に一致する地震サンプルが 0 件でした。--pref / --addr / --max-pages を見直してください。")
        return

    evaluated = evaluate_samples(samples, arv=arv, fault_d=fault_d)
    st = summarize(evaluated)

    # (a) 全体指標
    bias_desc = (
        "過大評価傾向（実測より高く推定）"
        if st["mean_instr_err"] > 0.15
        else ("過小評価傾向（実測より低く推定）" if st["mean_instr_err"] < -0.15 else "ほぼ中立（偏り小）")
    )
    print("\n[a] 全体精度指標")
    print(f"  対象件数             : {st['count']} 件")
    print(f"  完全一致率           : {st['exact_rate']*100:5.1f}% ({st['exact_count']}/{st['count']})")
    print(f"  ±1階級以内一致率     : {st['within1_rate']*100:5.1f}% ({st['within1_count']}/{st['count']})")
    print(f"  平均階級誤差         : {st['mean_rank_err']:+.2f} 階級 (MAE={st['mae_rank']:.2f}, RMSE={st['rmse_rank']:.2f})")
    print(f"  平均計測震度誤差     : {st['mean_instr_err']:+.2f} (MAE={st['mae_instr']:.2f}, RMSE={st['rmse_instr']:.2f}) -> {bias_desc}")

    # (b) しきい値別 FN / FP
    print("\n[b] しきい値別 見逃し(FN) / 過検知(FP)")
    for name, key in [("震度 3 以上", "ge3"), ("震度 4 以上", "ge4")]:
        b = st[key]
        rec_str = f"{b['tp']/b['obs_pos']*100:.1f}%" if b["obs_pos"] > 0 else "N/A"
        pred_pos = b["tp"] + b["fp"]
        prec_str = f"{b['tp']/pred_pos*100:.1f}%" if pred_pos > 0 else "N/A"
        print(
            f"  {name}: 実測該当={b['obs_pos']:3d}件 | TP={b['tp']:3d}, 見逃し(FN)={b['fn']:3d}, "
            f"過検知(FP)={b['fp']:3d} | 再現率={rec_str}, 適合率={prec_str}"
        )

    # (c) 2階級以上外れた地震一覧
    outliers = [e for e in evaluated if abs(e.rank_diff) >= 2]
    outliers.sort(key=lambda e: abs(e.instr_diff), reverse=True)
    print(f"\n[c] 2階級以上外れた地震一覧 ({len(outliers)} 件)")
    if not outliers:
        print("  (該当なし)")
    else:
        print(
            f"  {'発生日時':19s}  {'震源名':16s} {'深さ':>5s} {'M':>4s} {'距離':>6s} "
            f"{'実測':>4s} {'推定':>4s} {'差':>3s} {'計測差':>7s}"
        )
        print("  " + "-" * 80)
        for e in outliers[:40]:
            s = e.sample
            obs_lbl = CODE_TO_SHORT_NAME[s.obs_code]
            est_lbl = CODE_TO_SHORT_NAME[e.est_code]
            hypo_short = s.hypo_name[:14]
            print(
                f"  {s.time_str:19s}  {hypo_short:16s} {s.depth_km:4.0f}k {s.magnitude:4.1f} "
                f"{s.epicentral_dist_km:5.0f}k {obs_lbl:>4s} {est_lbl:>4s} {e.rank_diff:+3d} {e.instr_diff:+7.2f}"
            )
        if len(outliers) > 40:
            print(f"  ... 他 {len(outliers) - 40} 件省略")

    # (d) 深さ帯別誤差傾向
    print("\n[d] 深さ帯別の誤差傾向")
    bands = [
        ("浅い (<30km)     ", [e for e in evaluated if e.sample.depth_km < 30.0]),
        ("中間 (30-100km)  ", [e for e in evaluated if 30.0 <= e.sample.depth_km < 100.0]),
        ("深い (>=100km)   ", [e for e in evaluated if e.sample.depth_km >= 100.0]),
    ]
    print(f"  {'深さ帯':18s} {'件数':>5s} {'完全一致':>8s} {'±1階級':>8s} {'平均階級差':>10s} {'平均計測差':>10s} {'計測RMSE':>9s}")
    print("  " + "-" * 76)
    for bname, items in bands:
        if not items:
            print(f"  {bname:18s} {0:5d} {'-':>8s} {'-':>8s} {'-':>10s} {'-':>10s} {'-':>9s}")
            continue
        bs = summarize(items)
        print(
            f"  {bname:18s} {bs['count']:5d} {bs['exact_rate']*100:7.1f}% {bs['within1_rate']*100:7.1f}% "
            f"{bs['mean_rank_err']:+10.2f} {bs['mean_instr_err']:+10.2f} {bs['rmse_instr']:9.2f}"
        )

    # (e) ARV 最適化スイープ (0.8 .. 2.4, 0.1刻み)
    print("\n[e] 地盤増幅率 ARV スイープ (0.8 〜 2.4 / 0.1刻み)")
    print(
        f"  {'ARV':>4s} {'完全一致':>8s} {'±1階級':>8s} {'平均階級差':>10s} {'平均計測差':>10s} "
        f"{'計測RMSE':>8s} {'3+FN/FP':>9s} {'4+FN/FP':>9s}"
    )
    print("  " + "-" * 78)
    sweep_rows: list[tuple[float, dict[str, Any]]] = []
    for step in range(8, 25):
        cand_arv = step / 10.0
        cand_eval = evaluate_samples(samples, arv=cand_arv, fault_d=fault_d)
        cs = summarize(cand_eval)
        sweep_rows.append((cand_arv, cs))

    best_rmse_arv, best_rmse_st = min(sweep_rows, key=lambda x: x[1]["rmse_instr"])
    best_exact_arv, best_exact_st = max(sweep_rows, key=lambda x: (x[1]["exact_rate"], -x[1]["rmse_instr"]))

    for cand_arv, cs in sweep_rows:
        mark = ""
        if cand_arv == best_rmse_arv:
            mark += " ★RMSE最小"
        if cand_arv == best_exact_arv and cand_arv != best_rmse_arv:
            mark += " ☆完全一致最大"
        g3 = cs["ge3"]
        g4 = cs["ge4"]
        print(
            f"  {cand_arv:4.1f} {cs['exact_rate']*100:7.1f}% {cs['within1_rate']*100:7.1f}% "
            f"{cs['mean_rank_err']:+10.2f} {cs['mean_instr_err']:+10.2f} {cs['rmse_instr']:8.2f} "
            f"{g3['fn']:4d}/{g3['fp']:<4d} {g4['fn']:4d}/{g4['fp']:<4d}{mark}"
        )

    print(
        f"\n  => 最適 ARV (計測震度 RMSE 最小): {best_rmse_arv:.1f} "
        f"(RMSE={best_rmse_st['rmse_instr']:.2f}, 完全一致={best_rmse_st['exact_rate']*100:.1f}%, "
        f"±1階級={best_rmse_st['within1_rate']*100:.1f}%, 平均計測差={best_rmse_st['mean_instr_err']:+.2f})"
    )
    if best_exact_arv != best_rmse_arv:
        print(
            f"  => 最適 ARV (完全一致率最大)    : {best_exact_arv:.1f} "
            f"(完全一致={best_exact_st['exact_rate']*100:.1f}%, RMSE={best_exact_st['rmse_instr']:.2f})"
        )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="P2P地震情報 API v2 の実測データで core/intensity.py の推定震度精度を検証します。"
    )
    parser.add_argument("--config", default=None, help="観測地点・ARV を読み込む config.json のパス")
    parser.add_argument("--label", default=None, help="レポート表示用ラベル（省略時は観測地点名または pref+addr）")
    parser.add_argument("--pref", default=None, help="対象都道府県（例: 千葉県, 東京都）")
    parser.add_argument("--addr", default=None, help="観測点名・市区町村の部分一致（例: 千代田区）")
    parser.add_argument("--lat", type=float, default=None, help="計算用の観測地点緯度")
    parser.add_argument("--lon", type=float, default=None, help="計算用の観測地点経度")
    parser.add_argument("--arv", type=float, default=None, help="基準の地盤増幅率 ARV")
    parser.add_argument(
        "--fault-d",
        type=str,
        default=None,
        help="断層タイプ補正項 d（数値または 'auto'。未指定時は --config の値または 'auto'）",
    )
    parser.add_argument("--target-count", type=int, default=150, help="目標サンプル件数（既定: 150）")
    parser.add_argument("--max-pages", type=int, default=10, help="最大取得ページ数（1ページ=100件、既定: 10）")
    parser.add_argument("--min-scale", type=int, default=10, help="最小実測震度 scale（10=震度1、既定: 10）")
    parser.add_argument(
        "--agg",
        default="max",
        choices=["max", "median", "first"],
        help="同一地震で複数観測点が一致した場合の集約方法（既定: max）",
    )
    parser.add_argument("--cache-dir", default=str(BRIDGE_DIR / "logs" / "cache"), help="API キャッシュ保存先")
    parser.add_argument("--refresh", action="store_true", help="キャッシュを無視して API から再取得する")
    parser.add_argument(
        "--sleep",
        type=float,
        default=7.5,
        help="API リクエスト間隔秒数（公式制限 10req/min 遵守のため 7.0 秒以上必須、既定: 7.5）",
    )
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    if args.sleep < MIN_RATE_LIMIT_SLEEP_SEC:
        print(
            f"[エラー] --sleep は公式レート制限遵守のため {MIN_RATE_LIMIT_SLEEP_SEC:.1f} 秒以上を指定してください。",
            file=sys.stderr,
        )
        raise SystemExit(2)

    lat = args.lat
    lon = args.lon
    arv = args.arv
    fault_d: float | str | None = None
    if args.fault_d is not None:
        raw_fd = args.fault_d.strip().lower()
        if raw_fd == "auto":
            fault_d = "auto"
        else:
            try:
                fault_d = float(raw_fd)
            except ValueError:
                print(
                    f"[エラー] --fault-d は数値または 'auto' を指定してください: {args.fault_d!r}",
                    file=sys.stderr,
                )
                raise SystemExit(2)
    pref = args.pref
    addr = args.addr
    label = args.label

    if args.config:
        cfg = load_config(args.config)
        obs = cfg.observation_point
        if lat is None:
            lat = obs.latitude
        if lon is None:
            lon = obs.longitude
        if arv is None:
            arv = obs.site_amplification_arv
        if fault_d is None:
            fault_d = obs.fault_type_correction_d
        inferred_pref, inferred_addr = _infer_pref_and_addr(obs.name)
        if pref is None:
            pref = inferred_pref
        if addr is None:
            addr = inferred_addr
        if label is None:
            label = obs.name

    if lat is None or lon is None:
        print("[エラー] --config または --lat / --lon を指定してください。", file=sys.stderr)
        raise SystemExit(2)
    if not pref:
        print("[エラー] --pref（都道府県名、例: 東京都）を指定してください。", file=sys.stderr)
        raise SystemExit(2)
    if arv is None:
        arv = 1.4
    if fault_d is None:
        fault_d = "auto"
    if addr is None:
        addr = ""
    if not label:
        label = f"{pref}{addr}" if addr else pref

    samples, station_counter, total_raw = collect_samples(
        pref=pref,
        addr_query=addr,
        site_lat=lat,
        site_lon=lon,
        cache_dir=Path(args.cache_dir),
        target_count=args.target_count,
        max_pages=args.max_pages,
        min_scale=args.min_scale,
        agg=args.agg,
        refresh=args.refresh,
        sleep_sec=args.sleep,
    )
    print_report(
        label=label,
        pref=pref,
        addr_query=addr,
        site_lat=lat,
        site_lon=lon,
        arv=arv,
        fault_d=fault_d,
        samples=samples,
        station_counter=station_counter,
        total_raw_records=total_raw,
    )


if __name__ == "__main__":
    main()
