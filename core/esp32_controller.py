"""ESP32 シリアル連携コントローラ（外部リレー／業務用アンプ等の緊急一斉接点制御用）。

特徴:
- pyserial 未導入または COM ポート未接続時でもエラー落ちせずドライラン動作する。
- COM ポートは常時オープンし、open() 前に dtr=False, rts=False を設定して ESP32 自動リセットを防止する。
- 複数地震の同時発生を考慮し、全発報の解除時刻またはキャンセル完了で EMG_OFF を自動送出する。
"""

from __future__ import annotations

import argparse
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any

from .config import Esp32Config, load_config
from .models import JST

logger = logging.getLogger(__name__)

try:
    import serial  # type: ignore[import-not-found]
except ImportError:
    serial = None  # pyserial 未導入環境でも正常起動する


class Esp32Controller:
    """ESP32 への EMG_ON / EMG_OFF シリアル送出および自動解除タイマーを管理する。"""

    def __init__(self, cfg: Esp32Config) -> None:
        self.cfg = cfg
        self._lock = threading.Lock()
        self._serial: Any = None
        self._relay_on: bool = False
        self._active_deadlines: dict[str, datetime] = {}
        self._off_timer: threading.Timer | None = None
        self._last_open_attempt: float = 0.0
        self._closed: bool = False
        self._dry_run_history: list[tuple[str, str]] = []  # テスト検証用

        if self.cfg.enabled:
            self._ensure_open_locked(force=True)
        else:
            logger.info(
                "ESP32 シリアル連携は無効（ドライランモード）です (port=%s, baud=%d)。",
                self.cfg.port,
                self.cfg.baudrate,
            )

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return bool(self._serial is not None and getattr(self._serial, "is_open", False))

    @property
    def is_relay_on(self) -> bool:
        with self._lock:
            return self._relay_on

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.cfg.enabled,
                "pyserial_installed": serial is not None,
                "port": self.cfg.port,
                "baudrate": self.cfg.baudrate,
                "connected": bool(self._serial is not None and getattr(self._serial, "is_open", False)),
                "relay_on": self._relay_on,
                "active_earthquakes": list(self._active_deadlines.keys()),
            }

    def _ensure_open_locked(self, force: bool = False) -> bool:
        if not self.cfg.enabled or self._closed:
            return False
        if self._serial is not None and getattr(self._serial, "is_open", False):
            return True
        if serial is None:
            if force:
                logger.warning(
                    "esp32.enabled=true ですが pyserial が未インストールです。"
                    "`pip install pyserial` を実行してください（ドライラン動作を継続します）。"
                )
            return False

        now_m = time.monotonic()
        if not force and (now_m - self._last_open_attempt) < self.cfg.reconnect_interval_seconds:
            return False
        self._last_open_attempt = now_m

        try:
            ser = serial.Serial()
            ser.port = self.cfg.port
            ser.baudrate = self.cfg.baudrate
            ser.timeout = self.cfg.timeout_seconds
            ser.write_timeout = self.cfg.write_timeout_seconds
            # 自動リセット防止のため open() より前に DTR/RTS を False に固定
            ser.dtr = False
            ser.rts = False
            ser.open()
            self._serial = ser
            logger.info(
                "ESP32 シリアルポートを常時オープンしました: %s (%d bps, dtr=False, rts=False)",
                self.cfg.port,
                self.cfg.baudrate,
            )
            return True
        except Exception as exc:
            self._serial = None
            logger.warning(
                "ESP32 シリアルポート (%s) を開けませんでした（未接続のためドライラン継続）: %s",
                self.cfg.port,
                exc,
            )
            return False

    def _write_command_locked(self, command: str, reason: str) -> None:
        self._dry_run_history.append((command, reason))
        if len(self._dry_run_history) > 100:
            self._dry_run_history = self._dry_run_history[-100:]

        if not self.cfg.enabled:
            logger.info("[ESP32][DRY-RUN] コマンド送出模擬: %s (%s)", command, reason)
            return

        if not self._ensure_open_locked(force=False):
            logger.warning("[ESP32][DRY-RUN/未接続] コマンド未送信: %s (%s)", command, reason)
            return

        payload = (command + self.cfg.line_ending).encode("ascii", errors="replace")
        try:
            self._serial.write(payload)
            self._serial.flush()
            logger.info("[ESP32] シリアル送信完了: %r (%s) -> %s", command, reason, self.cfg.port)
        except Exception as exc:
            logger.error("[ESP32] シリアル送信失敗 (%s): %s -> ポートをクローズします", self.cfg.port, exc)
            try:
                self._serial.close()
            except Exception:
                pass
            self._serial = None

    def _reschedule_timer_locked(self, now: datetime) -> None:
        if self._off_timer is not None:
            self._off_timer.cancel()
            self._off_timer = None

        if not self._active_deadlines or self._closed:
            return

        latest_deadline = max(self._active_deadlines.values())
        delay = max(0.1, (latest_deadline - now).total_seconds())
        timer = threading.Timer(delay, self._on_timer_expired)
        timer.daemon = True
        timer.start()
        self._off_timer = timer

    def _on_timer_expired(self) -> None:
        with self._lock:
            if self._closed:
                return
            now = datetime.now(JST)
            expired = [eid for eid, dl in self._active_deadlines.items() if dl <= now]
            for eid in expired:
                del self._active_deadlines[eid]

            if self._active_deadlines:
                self._reschedule_timer_locked(now)
            elif self._relay_on:
                self._relay_on = False
                self._write_command_locked(self.cfg.command_off, "到達後ホールド時間経過による自動解除")

    def activate(self, eew_id: str, arrive_time: datetime, now: datetime | None = None) -> None:
        """発報に伴い緊急一斉接点を ON にし、到達後の自動 OFF タイマーを設定/延長する。"""
        now_jst = datetime.now(JST) if now is None else now.astimezone(JST)
        min_dl = now_jst + timedelta(seconds=self.cfg.min_on_seconds)
        max_dl = now_jst + timedelta(seconds=self.cfg.max_on_seconds)
        target_dl = arrive_time.astimezone(JST) + timedelta(seconds=self.cfg.hold_after_arrival_seconds)
        deadline = min(max_dl, max(min_dl, target_dl))

        with self._lock:
            if self._closed:
                return
            self._active_deadlines[eew_id] = deadline
            if not self._relay_on:
                self._relay_on = True
                self._write_command_locked(
                    self.cfg.command_on,
                    f"EqID={eew_id}, 自動解除予定={deadline.strftime('%H:%M:%S')}",
                )
            else:
                logger.info(
                    "[ESP32] 既に ON 状態のため自動解除時刻を更新: EqID=%s -> %s",
                    eew_id,
                    deadline.strftime("%H:%M:%S"),
                )
            self._reschedule_timer_locked(now_jst)

    def cancel(self, eew_id: str, now: datetime | None = None) -> None:
        """キャンセル報を受信した地震を解除し、他に有効な地震がなければ即座に EMG_OFF を送出する。"""
        now_jst = datetime.now(JST) if now is None else now.astimezone(JST)
        with self._lock:
            if self._closed:
                return
            self._active_deadlines.pop(eew_id, None)
            if not self._active_deadlines:
                if self._off_timer is not None:
                    self._off_timer.cancel()
                    self._off_timer = None
                if self._relay_on:
                    self._relay_on = False
                    self._write_command_locked(self.cfg.command_off, f"EqID={eew_id} キャンセルによる即時解除")
            else:
                self._reschedule_timer_locked(now_jst)

    def send_manual_command(self, on: bool, reason: str = "手動テスト") -> None:
        """ハードウェア単体テスト用に EMG_ON / EMG_OFF を直接送出する。"""
        with self._lock:
            self._relay_on = on
            cmd = self.cfg.command_on if on else self.cfg.command_off
            self._write_command_locked(cmd, reason)

    def shutdown(self) -> None:
        with self._lock:
            if self._off_timer is not None:
                self._off_timer.cancel()
                self._off_timer = None
            if self._relay_on and self.cfg.send_off_on_shutdown:
                self._relay_on = False
                self._write_command_locked(self.cfg.command_off, "ブリッジ終了時の安全解除")
            self._closed = True
            self._active_deadlines.clear()
            if self._serial is not None:
                try:
                    self._serial.close()
                    logger.info("ESP32 シリアルポートをクローズしました: %s", self.cfg.port)
                except Exception:
                    pass
                self._serial = None


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="ESP32 リレー単体疎通テスト（EMG_ON → 指定秒後に EMG_OFF）")
    parser.add_argument("--config", default="config.json", help="config.json のパス")
    parser.add_argument("--pulse", type=float, default=3.0, help="EMG_ON を維持する秒数（既定: 3.0）")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    cfg = load_config(args.config)
    ctrl = Esp32Controller(cfg.esp32)
    try:
        ctrl.send_manual_command(True, "単体テスト ON")
        time.sleep(max(0.5, args.pulse))
        ctrl.send_manual_command(False, "単体テスト OFF")
    finally:
        ctrl.shutdown()


if __name__ == "__main__":
    _cli_main()
