"""震央地名 → アラーム+ <center_code> 逆引きマッパー（epicenter.csv 読込）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .config import BridgeConfig
from .paths import get_app_dir

logger = logging.getLogger(__name__)


def _normalize_name(name: str) -> str:
    return name.strip().replace("　", "").replace(" ", "")


def _candidate_csv_paths(cfg: BridgeConfig) -> list[Path]:
    raw = (cfg.alarm_plus.epicenter_csv_path or "auto").strip()
    if raw.lower() != "auto":
        return [cfg.resolve_runtime_path(raw)]

    candidates: list[Path] = []
    # 1. ローカル配置（config.json / EXE と同じディレクトリおよび配下 data/）を最優先
    candidates.append(cfg.base_dir / "epicenter.csv")
    candidates.append(cfg.base_dir / "data" / "epicenter.csv")
    app_dir = get_app_dir()
    if app_dir != cfg.base_dir:
        candidates.append(app_dir / "epicenter.csv")
        candidates.append(app_dir / "data" / "epicenter.csv")

    # 2. インストール済みアラーム+ フォルダの自動検出
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf64 = os.environ.get("ProgramFiles", r"C:\Program Files")
    local_app = os.environ.get("LOCALAPPDATA", "")

    candidates.append(Path(pf86) / "緊急地震速報アラーム+" / "epicenter.csv")
    candidates.append(Path(pf64) / "緊急地震速報アラーム+" / "epicenter.csv")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "緊急地震速報アラーム+" / "epicenter.csv")
    candidates.append(cfg.base_dir.parent / "epicenter.csv")

    # 順序を保って重複除去
    unique: list[Path] = []
    seen: set[Path] = set()
    for p in candidates:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


class EpicenterMapper:
    """アラーム+ の epicenter.csv (Shift-JIS: code,漢字名,読み) を読み込み震央コードを逆引きする。"""

    def __init__(self, name_to_code: dict[str, int] | None = None, source_path: Path | None = None) -> None:
        self._exact: dict[str, int] = {}
        self._normalized: dict[str, int] = {}
        self.source_path = source_path
        if name_to_code:
            for name, code in name_to_code.items():
                self._exact[name] = code
                self._normalized[_normalize_name(name)] = code

    @classmethod
    def from_config(cls, cfg: BridgeConfig) -> "EpicenterMapper":
        for path in _candidate_csv_paths(cfg):
            if path.is_file():
                try:
                    return cls.from_csv(path)
                except Exception as exc:
                    logger.warning("epicenter.csv の読み込みに失敗しました (%s): %s", path, exc)
        logger.warning(
            "epicenter.csv が見つかりませんでした。震央地名読み上げは「震央地名不明」になります。"
            "config.json の alarm_plus.epicenter_csv_path を確認してください。"
        )
        return cls()

    @classmethod
    def from_csv(cls, path: Path) -> "EpicenterMapper":
        raw_bytes = path.read_bytes()
        # アラーム+ 同梱は Shift-JIS (cp932)。UTF-8 ファイルにも対応。
        try:
            text = raw_bytes.decode("cp932")
        except UnicodeDecodeError:
            text = raw_bytes.decode("utf-8-sig", errors="replace")

        mapping: dict[str, int] = {}
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(",")
            if len(parts) < 2:
                continue
            try:
                code = int(parts[0].strip())
            except ValueError:
                continue
            name = parts[1].strip()
            if name:
                mapping[name] = code

        logger.info("epicenter.csv をロードしました: %s (%d 件)", path, len(mapping))
        return cls(name_to_code=mapping, source_path=path)

    def lookup(self, place_name: str | None) -> int | None:
        if not place_name:
            return None
        code = self._exact.get(place_name)
        if code is not None:
            return code
        norm = _normalize_name(place_name)
        code = self._normalized.get(norm)
        if code is not None:
            return code
        return None

    def __len__(self) -> int:
        return len(self._exact)
