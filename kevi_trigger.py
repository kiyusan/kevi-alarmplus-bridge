#!/usr/bin/env python3
"""予備（ExecuteFileAction 用）軽量ランチャー: 環境変数 KEVI_EVENT_DATA を常駐ブリッジへ転送して即終了する。

※主方式は KEVi の WebhookAction (http://127.0.0.1:8765/kevi/eew) を推奨します。
  ExecuteFileAction で連携したい場合のみ、kevi_trigger.bat または本スクリプトを指定してください。
"""

from __future__ import annotations

import os
import sys
import urllib.request

DEFAULT_URL = "http://127.0.0.1:8765/kevi/eew"


def main() -> int:
    raw = os.environ.get("KEVI_EVENT_DATA")
    if not raw:
        return 0
    url = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_URL
    req = urllib.request.Request(
        url,
        data=raw.encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=2.0):
            return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
