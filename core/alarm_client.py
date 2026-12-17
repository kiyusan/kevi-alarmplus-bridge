"""緊急地震速報アラーム+（TCP ユニキャスト・クライアントモード / L10S XML）送信クライアント。"""

from __future__ import annotations

import logging
import socket
from datetime import datetime, timedelta
from xml.sax.saxutils import escape as xml_escape

from .config import AlarmPlusConfig
from .models import CODE_TO_FULLWIDTH, JST
from .state import AlarmDispatchPayload

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "1.02"
ENCODING = "cp932"  # TCP 同時配信プロトコルの文字コード (Shift-JIS)


def _fmt_signed_coord(value: float) -> str:
    sign = "+" if value >= 0 else "-"
    return f"{sign}{abs(value):.1f}"


def _compute_total_length(base_len: int) -> int:
    digits = len(str(base_len))
    while True:
        total = base_len + digits
        new_digits = len(str(total))
        if new_digits == digits:
            return total
        digits = new_digits


def _fmt_jst_ymdhms(dt: datetime, *, round_nearest: bool = False) -> str:
    """日時を JST 壁時計の yyyyMMddHHmmss 形式へ変換する。

    round_nearest=True のときは最近接秒へ四捨五入し、strftime 切り捨てによる
    最大 -1 秒の丸め偏り（平均 -0.5 秒）を防ぐ。
    """
    jst_dt = dt.replace(tzinfo=JST) if dt.tzinfo is None else dt.astimezone(JST)
    if round_nearest:
        jst_dt = jst_dt + timedelta(microseconds=500_000)
    return jst_dt.strftime("%Y%m%d%H%M%S")


def build_alarm_xml(payload: AlarmDispatchPayload) -> str:
    """アラーム+ TCP 受信（XML 形式）向けの緊急地震速報 XML 本文を生成する。"""
    lines = [
        '<?xml version="1.0" encoding="Shift_JIS"?>',
        "<rt_eq>",
        f"  <eq_id>{payload.eq_id_uint64}</eq_id>",
        f"  <eq_no>{payload.eq_id_uint64}</eq_no>",
        f"  <report_no>{payload.report_no}</report_no>",
        f"  <report_count>{payload.report_no}</report_count>",
        f"  <status>{1 if payload.is_final else 0}</status>",
        f"  <cancel_flag>{1 if payload.is_cancel else 0}</cancel_flag>",
        f"  <JMA_kunren>{1 if payload.is_jma_training else 0}</JMA_kunren>",
        f"  <WNI_kunren>{1 if payload.is_wni_training else 0}</WNI_kunren>",
        f"  <announced_office>{payload.announced_office}</announced_office>",
        f"  <obs_time>{_fmt_jst_ymdhms(payload.obs_time, round_nearest=True)}</obs_time>",
        f"  <announced_time>{_fmt_jst_ymdhms(payload.announced_time, round_nearest=True)}</announced_time>",
        f"  <arrive_time>{_fmt_jst_ymdhms(payload.arrive_time, round_nearest=True)}</arrive_time>",
        "  <revise_time>0</revise_time>",
    ]

    if payload.center_code is not None:
        lines.append(f"  <center_code>{payload.center_code}</center_code>")
    if payload.center_lat is not None:
        lines.append(f"  <center_lat>{_fmt_signed_coord(payload.center_lat)}</center_lat>")
    if payload.center_lon is not None:
        lines.append(f"  <center_lon>{_fmt_signed_coord(payload.center_lon)}</center_lon>")

    # 有効範囲外のマグニチュード・深さは不明扱いとなるため範囲内のみ出力
    if payload.magnitude is not None and 0.0 < payload.magnitude < 10.0:
        lines.append(f"  <magnitude>{payload.magnitude:.1f}</magnitude>")
    if payload.depth_km is not None and 0 < payload.depth_km <= 700:
        lines.append(f"  <depth>{payload.depth_km}</depth>")

    # 震度タグは「先頭5文字のラベル + 全角震度表記」（全長6〜8文字）の形式で出力
    if payload.max_intensity_code in CODE_TO_FULLWIDTH:
        max_fw = CODE_TO_FULLWIDTH[payload.max_intensity_code]
        lines.append(f"  <max_quake>{xml_escape('最大震度：' + max_fw)}</max_quake>")
    if not payload.is_cancel and payload.guess_intensity_code in CODE_TO_FULLWIDTH:
        guess_fw = CODE_TO_FULLWIDTH[payload.guess_intensity_code]
        lines.append(f"  <guess_quake>{xml_escape('推定震度：' + guess_fw)}</guess_quake>")

    lines.append(f"  <home_name>{xml_escape(payload.home_name)}</home_name>")
    lines.append("  <tsunami_potential>0</tsunami_potential>")
    lines.append("</rt_eq>")
    return "\r\n".join(lines)


def build_alarm_tcp_frame(payload: AlarmDispatchPayload) -> bytes:
    """アラーム+ TCP ユニキャスト同時配信形式の Shift-JIS バイト列（末尾 NUL 終端）を生成する。"""
    gq_num = -1 if payload.is_cancel else payload.guess_intensity_code
    cancel_int = 1 if payload.is_cancel else 0
    xml_body = build_alarm_xml(payload)

    sub_payload = (
        f"X-EEWA-ID: xml\r\n"
        f"X-EEWA-GQ-NUM: {gq_num}\r\n"
        f"X-EEWA-CANCEL: {cancel_int}\r\n"
        f"X-EEWA-EQ-ID: {payload.eq_id_uint64}\r\n"
        f"{xml_body}"
    )

    header_prefix = (
        f"Content-Type: application/eewa\r\n"
        f"X-EEWA-Version: {PROTOCOL_VERSION}\r\n"
        f"X-EEWA-Header: 8\r\n"
        f"X-EEWA-Length: "
    )
    base_len = len((f"{header_prefix}\r\n{sub_payload}").encode(ENCODING, errors="replace"))
    total_len = _compute_total_length(base_len)
    inner_message = f"{header_prefix}{total_len}\r\n{sub_payload}"

    framed_text = f"\r\n<EEWASequence>\r\n{inner_message}\r\n</EEWASequence>\r\n\x00"
    return framed_text.encode(ENCODING, errors="replace")


class AlarmPlusClient:
    """アラーム+ へ都度接続 TCP で電文を送出するクライアント。"""

    def __init__(self, cfg: AlarmPlusConfig) -> None:
        self.cfg = cfg

    def send(self, payload: AlarmDispatchPayload) -> bool:
        frame = build_alarm_tcp_frame(payload)
        source_address = (self.cfg.bind_ip, 0) if self.cfg.bind_ip else None
        try:
            with socket.create_connection(
                (self.cfg.host, self.cfg.port),
                timeout=self.cfg.timeout_seconds,
                source_address=source_address,
            ) as sock:
                sock.sendall(frame)
            logger.info(
                "アラーム+ 送信完了: EqID=%s 第%d報 (cancel=%s, final=%s, guess=%d, arrive=%s, %d bytes) -> %s:%d",
                payload.eew_id,
                payload.report_no,
                payload.is_cancel,
                payload.is_final,
                payload.guess_intensity_code,
                payload.arrive_time.strftime("%H:%M:%S"),
                len(frame),
                self.cfg.host,
                self.cfg.port,
            )
            return True
        except OSError as exc:
            logger.error(
                "アラーム+ 送信失敗 (%s:%d): EqID=%s 第%d報: %s",
                self.cfg.host,
                self.cfg.port,
                payload.eew_id,
                payload.report_no,
                exc,
            )
            return False
