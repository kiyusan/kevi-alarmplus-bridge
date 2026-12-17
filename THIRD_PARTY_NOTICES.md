# Third-Party Notices & Data Attribution

本リポジトリに含まれるデータおよび計算モデルでは、以下の第三者オープンソース成果物・公的データ・学術関係式を利用しています。

---

## 1. `data/jma2001.json.gz`（JMA2001 標準走時表データ）

### 原典（公的データ・論文）
- **気象庁（Japan Meteorological Agency）**: [JMA2001 走時表](https://www.data.jma.go.jp/svd/eqev/data/bulletin/catalog/appendix/trtime/trt_j.html)
- 上野寛・畠山信一・明田川保・舟崎淳・浜田信生 (2002): 「気象庁の震源決定方法の改善―浅部速度構造と重み関数の改良―」, 験震時報, 第65巻, pp.123-134.

### 変換元ファイル（MIT License）
`data/jma2001.json.gz` は、**KyoshinEewViewer for ingen**（`https://github.com/ingen084/KyoshinEewViewerIngen`）に同梱されている `src/KyoshinEewViewer/Assets/tjma2001.mpk.lz4` を gzip 圧縮 JSON 形式へ変換したものです。

```text
MIT License

Copyright (c) 2019 ingen084

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 2. 震度推定に用いている公開学術式（`core/intensity.py`）
- 司宏俊・翠川三郎 (1999): 「断層タイプ及び地盤条件を考慮した最大加速度・最大速度の距離減衰式」, 日本建築学会構造系論文集, 第523号, pp.63-70.
- 翠川三郎・藤本一雄・村松郁栄 (1999): 「計測震度と旧気象庁震度および地震動強さの指標との関係」, 地域安全学会論文集, Vol.1, pp.51-56.
- 気象庁 緊急地震速報における震度予測の距離減衰式・断層長近似モデル（公開技術資料）。

---

## 3. オプション依存ライブラリ（本リポジトリには未同梱）
- **pySerial**（`requirements-esp32.txt` 記載、ESP32 シリアル連携有効時のみ別途インストール）: BSD-3-Clause License (`https://github.com/pyserial/pyserial`)
- **PyInstaller**（単体 EXE ビルド時のみ開発環境で使用）: GPLv2 with Bootloader Exception (`https://pyinstaller.org/`)
