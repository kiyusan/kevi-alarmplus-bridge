"""実行形態（通常 Python 実行 vs PyInstaller --onefile EXE）に応じた基準パス解決。"""

from __future__ import annotations

import sys
from pathlib import Path


def is_frozen() -> bool:
    """PyInstaller 等でフリーズされた EXE として実行中なら True を返す。"""
    return bool(getattr(sys, "frozen", False))


def get_app_dir() -> Path:
    """外部ファイル（config.json / logs / ローカル epicenter.csv）の基準ディレクトリを返す。

    - EXE 実行時 (`sys.frozen == True`): EXE 本体と同じディレクトリ (`sys.executable` 基準)
    - 通常実行時: `bridge/` ディレクトリ
    """
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_bundle_dir() -> Path:
    """同梱リソース（data/jma2001.json.gz 等）の基準ディレクトリを返す。

    - EXE 実行時 (`sys.frozen == True` かつ `sys._MEIPASS` あり): 展開先一時ディレクトリ (`sys._MEIPASS`)
    - 通常実行時: `bridge/` ディレクトリ
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if is_frozen() and meipass:
        return Path(meipass).resolve()
    return Path(__file__).resolve().parent.parent
