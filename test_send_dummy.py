#!/usr/bin/env python3
"""緊急地震速報アラーム+（TCPユニキャスト・クライアントモード）向け ダミー速報送信ツール（Phase 2 PoC）

使用例:
  # 既定値で単発送信（千葉県東方沖 M6.1 / 推定震度5弱 / 到達猶予20秒）
  python test_send_dummy.py

  # 「訓練」フラグ付きで送信（アラーム+側で先頭に「訓練」を付加）
  python test_send_dummy.py --training

  # 震度・到達猶予を変更して送信
  python test_send_dummy.py --intensity 4 --seconds 15

  # 続報・最終報の連続送信テスト（第1報 震度4 -> 第2報 震度5弱 -> 第3報 最終報）
  python test_send_dummy.py --scenario update

  # 発報→キャンセル報テスト（第1報 震度5弱 -> 4秒後にキャンセル報）
  python test_send_dummy.py --scenario cancel

  # 送信せずに生成電文のみ確認
  python test_send_dummy.py --dry-run
"""

from __future__ import annotations

import argparse
import socket
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from xml.sax.saxutils import escape as xml_escape

# 震度コード (0..9) および全角震度表記マップ
INTENSITY_TABLE: dict[str, tuple[int, str]] = {
    "0": (0, "０"),
    "1-": (0, "１未満"),
    "1m": (0, "１未満"),
    "1": (1, "１"),
    "2": (2, "２"),
    "3": (3, "３"),
    "4": (4, "４"),
    "5-": (5, "５弱"),
    "5m": (5, "５弱"),
    "5+": (6, "５強"),
    "5p": (6, "５強"),
    "6-": (7, "６弱"),
    "6m": (7, "６弱"),
    "6+": (8, "６強"),
    "6p": (8, "６強"),
    "7": (9, "７"),
}

PROTOCOL_VERSION = "1.02"
ENCODING = "cp932"  # TCP 同時配信の文字コード (Shift-JIS)


@dataclass(frozen=True)
class DummyEewParams:
    eq_id: int
    report_no: int
    obs_time: datetime
    announced_time: datetime
    arrive_time: datetime
    guess_intensity_key: str
    max_intensity_key: str
    center_code: int = 473  # 473 = 千葉県東方沖 (epicenter.csv)
    center_lat: float = 35.6
    center_lon: float = 140.8
    magnitude: float = 6.1
    depth_km: int = 30
    home_name: str = "東京都千代田区（サンプル）"
    is_final: bool = False
    is_cancel: bool = False
    is_wni_training: bool = False
    is_jma_training: bool = False
    announced_office: int = 3  # 3 = 東京
    revise_time: float = 0.0
    tsunami_potential: int = 0


def _fmt_signed_coord(value: float) -> str:
    """先頭符号(+/-)付き座標文字列へ変換する。"""
    sign = "+" if value >= 0 else "-"
    return f"{sign}{abs(value):.1f}"


def _compute_total_length(base_len: int) -> int:
    """自身の桁数を含めた X-EEWA-Length 値を算出する。"""
    digits = len(str(base_len))
    while True:
        total = base_len + digits
        new_digits = len(str(total))
        if new_digits == digits:
            return total
        digits = new_digits


def build_l10s_xml(params: DummyEewParams) -> str:
    """アラーム+ TCP 受信（XML 形式）向けの緊急地震速報 XML ボディを生成する。"""
    _, guess_fw = INTENSITY_TABLE[params.guess_intensity_key]
    _, max_fw = INTENSITY_TABLE[params.max_intensity_key]

    # <guess_quake>/<max_quake> は「先頭5文字のラベル + 全角震度表記」（全長6〜8文字）
    guess_quake_str = f"推定震度：{guess_fw}"
    max_quake_str = f"最大震度：{max_fw}"

    lines = [
        '<?xml version="1.0" encoding="Shift_JIS"?>',
        "<rt_eq>",
        f"  <eq_id>{params.eq_id}</eq_id>",
        f"  <eq_no>{params.eq_id}</eq_no>",
        f"  <report_no>{params.report_no}</report_no>",
        f"  <report_count>{params.report_no}</report_count>",
        f"  <status>{1 if params.is_final else 0}</status>",
        f"  <cancel_flag>{1 if params.is_cancel else 0}</cancel_flag>",
        f"  <JMA_kunren>{1 if params.is_jma_training else 0}</JMA_kunren>",
        f"  <WNI_kunren>{1 if params.is_wni_training else 0}</WNI_kunren>",
        f"  <announced_office>{params.announced_office}</announced_office>",
        f"  <obs_time>{params.obs_time.strftime('%Y%m%d%H%M%S')}</obs_time>",
        f"  <announced_time>{params.announced_time.strftime('%Y%m%d%H%M%S')}</announced_time>",
        f"  <arrive_time>{params.arrive_time.strftime('%Y%m%d%H%M%S')}</arrive_time>",
        f"  <revise_time>{params.revise_time:g}</revise_time>",
        f"  <center_code>{params.center_code}</center_code>",
        f"  <center_lat>{_fmt_signed_coord(params.center_lat)}</center_lat>",
        f"  <center_lon>{_fmt_signed_coord(params.center_lon)}</center_lon>",
        f"  <magnitude>{params.magnitude:.1f}</magnitude>",
        f"  <depth>{params.depth_km}</depth>",
        f"  <max_quake>{xml_escape(max_quake_str)}</max_quake>",
        f"  <guess_quake>{xml_escape(guess_quake_str)}</guess_quake>",
        f"  <home_name>{xml_escape(params.home_name)}</home_name>",
        f"  <tsunami_potential>{params.tsunami_potential}</tsunami_potential>",
        "</rt_eq>",
    ]
    return "\r\n".join(lines)


def build_tcp_frame(params: DummyEewParams) -> tuple[str, bytes]:
    """アラーム+ TCP ユニキャスト同時配信形式の送信用フレームを生成する。"""
    gq_num = -1 if params.is_cancel else INTENSITY_TABLE[params.guess_intensity_key][0]
    cancel_int = 1 if params.is_cancel else 0
    xml_body = build_l10s_xml(params)

    # 下位ヘッダ4行 + XMLボディ（空行を挟まない）
    sub_payload = (
        f"X-EEWA-ID: xml\r\n"
        f"X-EEWA-GQ-NUM: {gq_num}\r\n"
        f"X-EEWA-CANCEL: {cancel_int}\r\n"
        f"X-EEWA-EQ-ID: {params.eq_id}\r\n"
        f"{xml_body}"
    )

    # 上位ヘッダ4行（合計8行）と X-EEWA-Length 計算
    header_prefix = (
        f"Content-Type: application/eewa\r\n"
        f"X-EEWA-Version: {PROTOCOL_VERSION}\r\n"
        f"X-EEWA-Header: 8\r\n"
        f"X-EEWA-Length: "
    )
    base_len = len((f"{header_prefix}\r\n{sub_payload}").encode(ENCODING))
    total_len = _compute_total_length(base_len)
    inner_message = f"{header_prefix}{total_len}\r\n{sub_payload}"

    # <EEWASequence> フレーミング + NUL 終端
    framed_text = f"\r\n<EEWASequence>\r\n{inner_message}\r\n</EEWASequence>\r\n\x00"
    framed_bytes = framed_text.encode(ENCODING)
    return framed_text, framed_bytes


def send_tcp_frame(
    payload: bytes,
    host: str,
    port: int,
    timeout: float = 5.0,
    bind_ip: str | None = None,
) -> None:
    """都度接続の TCP ソケットでアラーム+ へ電文を送信して切断する。"""
    source_address = (bind_ip, 0) if bind_ip else None
    with socket.create_connection((host, port), timeout=timeout, source_address=source_address) as sock:
        sock.sendall(payload)


def _send_one(params: DummyEewParams, args: argparse.Namespace) -> None:
    framed_text, framed_bytes = build_tcp_frame(params)
    _, guess_fw = INTENSITY_TABLE[params.guess_intensity_key]
    _, max_fw = INTENSITY_TABLE[params.max_intensity_key]
    flags = []
    if params.is_final:
        flags.append("最終報")
    if params.is_cancel:
        flags.append("キャンセル報")
    if params.is_wni_training:
        flags.append("訓練")
    flag_str = f" [{' / '.join(flags)}]" if flags else ""
    lead_sec = int(round((params.arrive_time - params.announced_time).total_seconds()))

    print(
        f"送信電文: EqID={params.eq_id} 第{params.report_no}報{flag_str} | "
        f"推定震度={guess_fw} (最大={max_fw}) | 到達予定={params.arrive_time.strftime('%H:%M:%S')} (猶予約{lead_sec}秒) | "
        f"{len(framed_bytes)} bytes (Shift-JIS)"
    )

    if args.dry_run:
        print("--- DRY RUN: 生成フレーム（末尾 NUL は <NUL> 表示）---")
        print(framed_text.replace("\x00", "<NUL>"))
        print("--- END DRY RUN ---")
        return

    try:
        send_tcp_frame(
            framed_bytes,
            host=args.host,
            port=args.port,
            timeout=args.timeout,
            bind_ip=args.bind,
        )
    except ConnectionRefusedError:
        print(
            f"[エラー] {args.host}:{args.port} への接続が拒否されました。\n"
            "  確認事項:\n"
            "  1. 緊急地震速報アラーム+ が起動しているか\n"
            "  2. 各種設定 > その他の設定(2) > 同時配信設定(TCPユニキャスト) で\n"
            "     「同時配信機能(TCP)オン」= ON、「動作」= クライアント、ポート = 50001 になっているか\n"
            "  3. Windows 画面ロック中の場合「ログインごとにポートを占有する」が OFF になっているか",
            file=sys.stderr,
        )
        raise SystemExit(1)
    except OSError as exc:
        print(f"[エラー] TCP 送信に失敗しました ({args.host}:{args.port}): {exc}", file=sys.stderr)
        raise SystemExit(1)

    print(f"[OK] {args.host}:{args.port} へ送信完了しました。")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="緊急地震速報アラーム+（TCP クライアントモード）へダミー速報を送信します。"
    )
    parser.add_argument("--host", default="127.0.0.1", help="送信先ホスト（既定: 127.0.0.1）")
    parser.add_argument("--port", type=int, default=50001, help="送信先 TCP ポート（既定: 50001）")
    parser.add_argument("--bind", default=None, help="送信元 IP を明示指定する場合に設定（例: 127.0.0.2）")
    parser.add_argument("--timeout", type=float, default=5.0, help="TCP 接続タイムアウト秒（既定: 5.0）")
    parser.add_argument(
        "--intensity",
        default="5-",
        choices=list(INTENSITY_TABLE.keys()),
        help="観測地点の推定震度（既定: 5-）",
    )
    parser.add_argument(
        "--max-intensity",
        default="5+",
        choices=list(INTENSITY_TABLE.keys()),
        help="地震全体の最大震度（既定: 5+）",
    )
    parser.add_argument("--seconds", type=int, default=20, help="到達猶予秒数（既定: 20）")
    parser.add_argument("--eq-id", type=int, default=None, help="地震ID（省略時は現在時刻 YYYYMMDDHHMMSS）")
    parser.add_argument("--report-no", type=int, default=1, help="報番号（既定: 1）")
    parser.add_argument("--center-code", type=int, default=473, help="震央コード（既定: 473 = 千葉県東方沖）")
    parser.add_argument("--magnitude", type=float, default=6.1, help="マグニチュード（既定: 6.1）")
    parser.add_argument("--depth", type=int, default=30, help="深さ km（既定: 30）")
    parser.add_argument("--home-name", default="東京都千代田区（サンプル）", help="観測地点名")
    parser.add_argument("--final", action="store_true", help="最終報フラグ (<status>1</status>) を立てる")
    parser.add_argument("--cancel", action="store_true", help="キャンセル報として送信する")
    parser.add_argument("--training", action="store_true", help="訓練フラグ (<WNI_kunren>1</WNI_kunren>) を立てる")
    parser.add_argument(
        "--scenario",
        default="single",
        choices=["single", "update", "cancel"],
        help="実行シナリオ: single=単発, update=続報・最終報テスト, cancel=発報後キャンセルテスト",
    )
    parser.add_argument("--dry-run", action="store_true", help="送信せず生成電文を表示して終了")
    return parser.parse_args()


def main() -> None:
    args = _parse_args()
    now = datetime.now()
    eq_id = args.eq_id if args.eq_id is not None else int(now.strftime("%Y%m%d%H%M%S"))
    obs_time = now - timedelta(seconds=5)
    arrive_time = now + timedelta(seconds=args.seconds)

    if args.scenario == "single":
        # 最大震度が推定震度より小さければ推定震度に合わせる
        max_key = args.max_intensity
        if INTENSITY_TABLE[max_key][0] < INTENSITY_TABLE[args.intensity][0]:
            max_key = args.intensity
        params = DummyEewParams(
            eq_id=eq_id,
            report_no=args.report_no,
            obs_time=obs_time,
            announced_time=now,
            arrive_time=arrive_time,
            guess_intensity_key=args.intensity,
            max_intensity_key=max_key,
            center_code=args.center_code,
            magnitude=args.magnitude,
            depth_km=args.depth,
            home_name=args.home_name,
            is_final=args.final,
            is_cancel=args.cancel,
            is_wni_training=args.training,
        )
        _send_one(params, args)
        return

    if args.scenario == "update":
        print("=== シナリオ: 続報更新・最終報テスト（第1報 震度4 -> 3秒後 第2報 震度5弱 -> 4秒後 第3報 最終報）===")
        steps = [
            (1, "4", "4", 5.6, False, 0),
            (2, "5-", "5+", 6.1, False, 3),
            (3, "5-", "5+", 6.2, True, 4),
        ]
        for rep_no, g_key, m_key, mag, is_final, wait_s in steps:
            if wait_s > 0:
                if not args.dry_run:
                    time.sleep(wait_s)
                else:
                    print(f"... ({wait_s}秒待機をスキップ) ...")
            cur = datetime.now()
            params = DummyEewParams(
                eq_id=eq_id,
                report_no=rep_no,
                obs_time=obs_time,
                announced_time=cur,
                arrive_time=arrive_time,
                guess_intensity_key=g_key,
                max_intensity_key=m_key,
                center_code=args.center_code,
                magnitude=mag,
                depth_km=args.depth,
                home_name=args.home_name,
                is_final=is_final,
                is_cancel=False,
                is_wni_training=args.training,
            )
            _send_one(params, args)
        return

    if args.scenario == "cancel":
        print("=== シナリオ: 発報後キャンセルテスト（第1報 震度5弱 -> 4秒後 第2報 キャンセル報）===")
        p1 = DummyEewParams(
            eq_id=eq_id,
            report_no=1,
            obs_time=obs_time,
            announced_time=now,
            arrive_time=arrive_time,
            guess_intensity_key=args.intensity,
            max_intensity_key=args.max_intensity,
            center_code=args.center_code,
            magnitude=args.magnitude,
            depth_km=args.depth,
            home_name=args.home_name,
            is_final=False,
            is_cancel=False,
            is_wni_training=args.training,
        )
        _send_one(p1, args)
        if not args.dry_run:
            time.sleep(4)
        else:
            print("... (4秒待機をスキップ) ...")
        p2 = DummyEewParams(
            eq_id=eq_id,
            report_no=2,
            obs_time=obs_time,
            announced_time=datetime.now(),
            arrive_time=arrive_time,
            guess_intensity_key="0",
            max_intensity_key="0",
            center_code=args.center_code,
            magnitude=args.magnitude,
            depth_km=args.depth,
            home_name=args.home_name,
            is_final=True,
            is_cancel=True,
            is_wni_training=args.training,
        )
        _send_one(p2, args)


if __name__ == "__main__":
    main()
