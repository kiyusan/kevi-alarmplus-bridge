#!/usr/bin/env python3
"""KEVi ⇔ 緊急地震速報アラーム+（＋ESP32）本番常駐ブリッジサーバー。

主な機能:
- ローカル HTTP サーバー（既定 http://127.0.0.1:8765/kevi/eew）で KEVi WebhookAction から JSON を受信
- 設定した観測地点への到達予想時刻（JMA2001 走時表）と推定震度（司・翠川 1999）を算出
- 地震 ID・報番号を状態管理し、続報・最終報・キャンセル報・同時多発地震を安全に処理
- 順序保証付きバックグラウンドキュー経由でアラーム+（TCP 127.0.0.1:50001 Shift-JIS XML）へ低遅延送出
- 拡張フック: ESP32 USB シリアルへ EMG_ON / EMG_OFF を送出（未接続・無効時は安全にドライラン）
"""

from __future__ import annotations

import argparse
import json
import logging
import queue
import signal
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# スクリプト単体実行時でも bridge/ 配下の core パッケージを確実に解決する
if not getattr(sys, "frozen", False):
    _SCRIPT_DIR = Path(__file__).resolve().parent
    if str(_SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPT_DIR))

from core.alarm_client import AlarmPlusClient
from core.config import BridgeConfig, load_config
from core.epicenter import EpicenterMapper
from core.esp32_controller import Esp32Controller
from core.models import CODE_TO_SHORT_NAME, JST, KeviEewEvent
from core.paths import get_app_dir, get_bundle_dir, is_frozen
from core.state import AlarmDispatchPayload, BridgeProcessor, ProcessingDecision
from core.travel_time import create_travel_time_calculator

BRIDGE_DIR = get_app_dir()

logger = logging.getLogger("kevi_alarm_bridge")

MAX_BODY_BYTES = 1024 * 1024  # 1 MiB


@dataclass(frozen=True)
class _DispatchJob:
    alarm_payload: AlarmDispatchPayload | None
    esp32_action: str
    eew_id: str
    arrive_time: datetime | None


class BridgeRuntime:
    """常駐ブリッジの全コンポーネントとバックグラウンド送出キューを統括する。"""

    def __init__(self, cfg: BridgeConfig) -> None:
        self.cfg = cfg
        self.started_at = datetime.now(JST)
        self.travel_time_calc = create_travel_time_calculator(cfg)
        self.epicenter_mapper = EpicenterMapper.from_config(cfg)
        self.processor = BridgeProcessor(cfg, self.travel_time_calc, self.epicenter_mapper)
        self.alarm_client = AlarmPlusClient(cfg.alarm_plus)
        self.esp32 = Esp32Controller(cfg.esp32)

        self._queue: queue.Queue[_DispatchJob | None] = queue.Queue(maxsize=256)
        self._stop_event = threading.Event()
        self._worker = threading.Thread(target=self._dispatch_loop, name="dispatch-worker", daemon=True)
        self._worker.start()

        self._cleanup_thread = threading.Thread(target=self._cleanup_loop, name="state-cleanup", daemon=True)
        self._cleanup_thread.start()

        self._stats_lock = threading.Lock()
        self._received_count = 0
        self._forwarded_count = 0
        self._dropped_count = 0
        self._error_count = 0

    def handle_kevi_payload(self, data: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        event = KeviEewEvent.from_json_dict(data)
        decision: ProcessingDecision = self.processor.process_event(event, now=now)

        with self._stats_lock:
            self._received_count += 1
            if decision.action == "forward":
                self._forwarded_count += 1
            else:
                self._dropped_count += 1

        dist_str = f"{decision.epicentral_dist_km:.1f}km" if decision.epicentral_dist_km is not None else "不明"
        instr_str = f"{decision.instrumental_intensity:.2f}" if decision.instrumental_intensity is not None else "-"
        tt_str = f"{decision.travel_time.s_seconds:.1f}s({decision.travel_time.method_used})" if decision.travel_time else "-"
        arr_str = decision.arrive_time.strftime("%H:%M:%S") if decision.arrive_time else "-"
        guess_label = CODE_TO_SHORT_NAME.get(decision.estimated_intensity_code, str(decision.estimated_intensity_code))

        logger.info(
            "KEVi受信: EqID=%s 第%d報 sub=%s src=%s 震央=%s M=%s 深さ=%skm 最大=%s | "
            "距離=%s S波走時=%s 到達=%s 推定震度=%s(計測=%s) -> %s (%s, esp32=%s)",
            event.eew_id,
            event.serial_no,
            event.event_sub_type,
            event.eew_source,
            event.epicenter_place_name or "不明",
            f"{event.magnitude:.1f}" if event.magnitude is not None else "-",
            event.depth_km if event.depth_km is not None else "-",
            CODE_TO_SHORT_NAME.get(event.max_intensity_code, "?"),
            dist_str,
            tt_str,
            arr_str,
            guess_label,
            instr_str,
            decision.action.upper(),
            decision.reason,
            decision.esp32_action,
        )

        if decision.action == "forward":
            job = _DispatchJob(
                alarm_payload=decision.alarm_payload,
                esp32_action=decision.esp32_action,
                eew_id=decision.eew_id,
                arrive_time=decision.arrive_time,
            )
            try:
                self._queue.put_nowait(job)
            except queue.Full:
                logger.error("送出キューが満杯のためイベントを破棄しました: EqID=%s", decision.eew_id)
                with self._stats_lock:
                    self._error_count += 1

        return {
            "status": "ok",
            "action": decision.action,
            "reason": decision.reason,
            "eew_id": decision.eew_id,
            "serial_no": decision.serial_no,
            "estimated_intensity_code": decision.estimated_intensity_code,
            "estimated_intensity": guess_label,
            "instrumental_intensity": (
                round(decision.instrumental_intensity, 2) if decision.instrumental_intensity is not None else None
            ),
            "epicentral_distance_km": (
                round(decision.epicentral_dist_km, 1) if decision.epicentral_dist_km is not None else None
            ),
            "arrive_time": decision.arrive_time.isoformat() if decision.arrive_time else None,
            "esp32_action": decision.esp32_action,
        }

    def _dispatch_loop(self) -> None:
        while True:
            job = self._queue.get()
            try:
                if job is None:
                    return
                # アンプ接点 ON を最速で先行実行（またはキャンセル時はアラーム+ と並列的に処理）
                if job.esp32_action == "on" and job.arrive_time is not None:
                    self.esp32.activate(job.eew_id, job.arrive_time)
                elif job.esp32_action == "off":
                    self.esp32.cancel(job.eew_id)

                if job.alarm_payload is not None:
                    ok = self.alarm_client.send(job.alarm_payload)
                    if not ok:
                        with self._stats_lock:
                            self._error_count += 1
            except Exception:
                logger.exception("ディスパッチ処理中に予期しない例外が発生しました")
                with self._stats_lock:
                    self._error_count += 1
            finally:
                self._queue.task_done()

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(60.0):
            try:
                pruned = self.processor.prune_expired()
                if pruned > 0:
                    logger.debug("期限切れの地震レコードを %d 件クリーンアップしました", pruned)
            except Exception:
                logger.exception("定期クリーンアップ中にエラーが発生しました")

    def wait_dispatched(self, timeout: float = 5.0) -> None:
        """テスト・終了処理用: キュー内ジョブの完了を待機する。"""
        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

    def health_status(self) -> dict[str, Any]:
        with self._stats_lock:
            stats = {
                "received": self._received_count,
                "forwarded": self._forwarded_count,
                "dropped": self._dropped_count,
                "errors": self._error_count,
            }
        table_path = getattr(self.travel_time_calc, "table_path", None)
        return {
            "status": "healthy",
            "frozen": is_frozen(),
            "app_dir": str(self.cfg.base_dir),
            "started_at": self.started_at.isoformat(),
            "uptime_seconds": int((datetime.now(JST) - self.started_at).total_seconds()),
            "observation_point": {
                "name": self.cfg.observation_point.name,
                "latitude": self.cfg.observation_point.latitude,
                "longitude": self.cfg.observation_point.longitude,
                "site_amplification_arv": self.cfg.observation_point.site_amplification_arv,
            },
            "travel_time_method": self.cfg.travel_time.method,
            "travel_time_table_path": str(table_path) if table_path is not None else None,
            "epicenter_entries": len(self.epicenter_mapper),
            "epicenter_source": str(self.epicenter_mapper.source_path) if self.epicenter_mapper.source_path else None,
            "log_path": str(self.cfg.resolve_runtime_path(self.cfg.logging.file_path)),
            "alarm_plus": {
                "host": self.cfg.alarm_plus.host,
                "port": self.cfg.alarm_plus.port,
                "min_intensity": self.cfg.alarm_plus.min_intensity,
            },
            "active_earthquakes": self.processor.active_count(),
            "queue_size": self._queue.qsize(),
            "stats": stats,
            "esp32": self.esp32.status(),
        }

    def shutdown(self) -> None:
        self._stop_event.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=3.0)
        self.esp32.shutdown()


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def create_http_server(runtime: BridgeRuntime) -> ReusableThreadingHTTPServer:
    webhook_path = runtime.cfg.server.webhook_path
    health_path = runtime.cfg.server.health_path

    class BridgeRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # 標準の stderr アクセスログを抑制し、ロガー経由で記録する
            logger.debug("HTTP %s - " + format, self.address_string(), *args)

        def _send_json(self, status: HTTPStatus, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            if path == health_path:
                self._send_json(HTTPStatus.OK, runtime.health_status())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"status": "error", "message": "not found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            if path != webhook_path:
                self._send_json(HTTPStatus.NOT_FOUND, {"status": "error", "message": "not found"})
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "error", "message": "invalid Content-Length"})
                return

            if content_length <= 0 or content_length > MAX_BODY_BYTES:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "message": f"invalid body length: {content_length}"},
                )
                return

            raw_body = self.rfile.read(content_length)
            try:
                data = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                logger.warning("不正な JSON リクエストを受信しました: %s", exc)
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "error", "message": f"invalid json: {exc}"})
                return

            try:
                result = runtime.handle_kevi_payload(data)
            except ValueError as exc:
                logger.warning("KEVi JSON バリデーションエラー: %s", exc)
                self._send_json(HTTPStatus.BAD_REQUEST, {"status": "error", "message": str(exc)})
                return
            except Exception as exc:
                logger.exception("KEVi イベント処理中に例外が発生しました")
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"status": "error", "message": str(exc)})
                return

            self._send_json(HTTPStatus.OK, result)

    return ReusableThreadingHTTPServer((runtime.cfg.server.host, runtime.cfg.server.port), BridgeRequestHandler)


def setup_logging(cfg: BridgeConfig) -> None:
    log_path = cfg.resolve_runtime_path(cfg.logging.file_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    level = getattr(logging, cfg.logging.level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=cfg.logging.max_bytes,
        backupCount=cfg.logging.backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # --noconsole EXE では sys.stdout が None のため必ず存在確認してから登録する
    if cfg.logging.console and sys.stdout is not None:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(fmt)
        root.addHandler(stream_handler)


def _is_headless_frozen_windows() -> bool:
    """PyInstaller --noconsole (frozen かつコンソール/stderr 無し) の Windows 実行かを判定する。"""
    return sys.platform == "win32" and is_frozen() and sys.stderr is None


def _show_startup_error_dialog(title: str, message: str) -> bool:
    """コンソール非表示 EXE 実行時のみ Windows メッセージボックスで起動エラーを通知する。"""
    if not _is_headless_frozen_windows():
        return False
    try:
        import ctypes

        mb_ok_iconerror = 0x00000010  # MB_OK | MB_ICONERROR
        ctypes.windll.user32.MessageBoxW(None, message, title, mb_ok_iconerror)
        return True
    except Exception:
        return False


def main(argv: list[str] | None = None) -> None:
    app_dir = get_app_dir()
    parser = argparse.ArgumentParser(description="KEVi ⇔ 緊急地震速報アラーム+ 常駐連携ブリッジ")
    parser.add_argument(
        "--config",
        default=str(app_dir / "config.json"),
        help="設定ファイル config.json のパス（既定: 実行ファイルと同ディレクトリの config.json）",
    )
    args = parser.parse_args(argv)

    try:
        cfg = load_config(args.config)
    except Exception as exc:
        cfg_abs = Path(args.config).resolve()
        if isinstance(exc, FileNotFoundError):
            error_msg = f"{exc}\n対象パス: {cfg_abs}"
        else:
            error_msg = f"設定ファイル読み込みに失敗しました ({cfg_abs}):\n{exc}"

        fallback_log = cfg_abs.parent / "logs" / "bridge.log"
        try:
            fallback_log.parent.mkdir(parents=True, exist_ok=True)
            with fallback_log.open("a", encoding="utf-8") as f:
                f.write(
                    f"{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')} [ERROR] "
                    f"{error_msg.replace(chr(10), ' | ')}\n"
                )
        except Exception:
            pass
        if sys.stderr is not None:
            print(f"[エラー] {error_msg}", file=sys.stderr)
        _show_startup_error_dialog("KEVi ⇔ アラーム+ ブリッジ 起動エラー", error_msg)
        raise SystemExit(1)

    setup_logging(cfg)

    logger.info("============================================================")
    logger.info("KEVi ⇔ 緊急地震速報アラーム+ 常駐ブリッジを起動します")
    logger.info("  実行モード   : %s", "EXE (frozen)" if is_frozen() else "Python script")
    logger.info("  基準フォルダ : %s", cfg.base_dir)
    if is_frozen():
        logger.info("  同梱展開先   : %s", get_bundle_dir())
    logger.info("  設定ファイル : %s", Path(args.config).resolve())
    logger.info(
        "  観測地点     : %s (%.4f, %.4f, ARV=%.2f)",
        cfg.observation_point.name,
        cfg.observation_point.latitude,
        cfg.observation_point.longitude,
        cfg.observation_point.site_amplification_arv,
    )
    logger.info("  Webhook 受付 : http://%s:%d%s", cfg.server.host, cfg.server.port, cfg.server.webhook_path)
    logger.info("  ヘルス確認   : http://%s:%d%s", cfg.server.host, cfg.server.port, cfg.server.health_path)
    logger.info(
        "  アラーム+先  : %s:%d (しきい値=震度%s以上)",
        cfg.alarm_plus.host,
        cfg.alarm_plus.port,
        CODE_TO_SHORT_NAME.get(cfg.alarm_plus.min_intensity, str(cfg.alarm_plus.min_intensity)),
    )
    logger.info("============================================================")

    runtime = BridgeRuntime(cfg)
    httpd = create_http_server(runtime)

    def _request_shutdown(signum: int, _frame: Any) -> None:
        logger.info("終了シグナル (%s) を受信しました。シャットダウンします...", signum)
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _request_shutdown)
    signal.signal(signal.SIGTERM, _request_shutdown)

    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        httpd.server_close()
        runtime.shutdown()
        logger.info("ブリッジを正常終了しました。")


if __name__ == "__main__":
    main()
