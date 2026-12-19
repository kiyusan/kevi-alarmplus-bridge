# セットアップ・運用ガイド

本ガイドでは、**GUI 設定ツール（`config.exe`）**・**KEVi（KyoshinEewViewer for ingen）**・**緊急地震速報アラーム+**・**常駐ブリッジ** の初期設定から、Windows 自動起動、配布 ZIP／単体 EXE 運用、ESP32 後付け連携までを解説します。

---

## 初回セットアップの最短手順（4 ステップ）

`config.exe` で設定を保存しただけでは連携は動作しません。以下の順で 4 ステップを実施してください：

1. **`config.exe` を開いて観測地点を設定・保存**（同フォルダに `config.json` を生成）
2. **KEVi のワークフローに Webhook URL を設定**（`config.exe` の「KEVi / アラーム+」タブからワンクリックコピー可能）
3. **緊急地震速報アラーム+ の『その他の設定（2）』で TCP 受信をオン**（ポートを一致させる）
4. **`bridge_server.exe`（または常駐版 `bridge_server_bg.exe`）を起動**（`GET http://127.0.0.1:8765/health` で疎通確認）

---

## 1. 設定ファイル（`config.json`）の作成・調整

本ツールは起動時に **`config.json`（および `observation_point.latitude` / `longitude` の有効な数値）が必須** です。`config.json` が存在しない、または緯度・経度が欠落・範囲外のまま `bridge_server.exe` / `bridge_server_bg.exe` を起動すると、設定作成の案内エラー（常駐版 `bridge_server_bg.exe` ではエラーダイアログも表示）を出して終了します。

### 1-0. GUI 設定ツール（`config.exe` / `config_gui.py`）で設定する【推奨】
JSON を直接編集せず、GUI から安全に `config.json` を作成・更新できます。

1. 単体 EXE 版では **`config.exe`** をダブルクリック（Python 環境では `python config_gui.py` を実行）します。
   - 同フォルダに `config.json` があれば読み込み、無ければ `config.example.json` の値を初期表示します。
2. 3 つのタブで項目を確認・編集します：
   - **「観測地点」タブ**: 地点名・緯度・経度・地盤増幅率（ARV）・断層タイプ補正（既定 `"auto"`）を設定します。枠内の「J-SHIS」「地理院地図」ボタンから公式ページをブラウザで開いて座標や ARV を調べられます。
   - **「KEVi / アラーム+」タブ**:
     - Webhook 待ち受け設定と、KEVi 貼り付け用 URL の **「URL をコピー」** ボタンを備えています。
     - アラーム+ 接続先・最小震度・警報時最小震度・`epicenter.csv` パスを設定できます。
     - 下部の **「動作に必要な 3 ステップ（重要）」** 枠に連携チェックリストと **「セットアップ手順書を開く（docs/setup_guide.md）」** ボタンを配置しています。
   - **「詳細・拡張」タブ**: テスト報・訓練報・リプレイ許可、リプレイ時刻シフト、ログレベル、ESP32 シリアル連携（任意）を設定します。
3. 下部の **「保存」** を押すと入力値をバリデーションしたうえで、GUI で扱わない詳細キー（`travel_time`・`intensity_policy` 等）を保持したまま UTF-8 で `config.json` を保存します。保存完了ダイアログに連携手順チェックリストが表示されます。
   - 設定を変更した場合は、`bridge_server.exe`（または `bridge_server_bg.exe`）を再起動して反映してください。
   - 入力内容を初期値へ戻したい場合は **「初期値に戻す」** ボタンを押してください（確認ダイアログ後、「保存」を押すまでファイルは上書きされません）。

> **手動で JSON を編集したい場合**: `config.example.json` を `config.json` にコピーし、テキストエディタで以下の項目を編集してください。

### 1-1. 観測地点と地盤増幅率（`observation_point`）
```json
"observation_point": {
  "name": "東京都千代田区（サンプル）",
  "latitude": 35.6812,
  "longitude": 139.7671,
  "site_amplification_arv": 1.4,
  "fault_type_correction_d": "auto"
}
```
- `latitude` / `longitude`: 観測したい地点の緯度（`-90〜90`）・経度（`-180〜180`）を設定します（必須）。
- `site_amplification_arv`: 表層地盤の速度増幅率（ARV、工学的基盤 $V_{s30}=400\text{m/s}$ 基準）。防災科研 **J-SHIS（地震ハザードステーション）** の「表層地盤」で対象地点の ARV 値を確認して設定すると、より実測に近い推定震度になります（既定値 `1.4` は一般的な中間値）。
- `fault_type_correction_d`: 司・翠川（1999）距離減衰式の断層タイプ補正項 $d$。既定の `"auto"` では深さ 60km 以上でスラブ内地震補正（`+0.12`）、60km 未満で `0.0` を自動適用します（任意の固定数値指定も可能）。

### 1-2. 走時計算モデル（`travel_time`）
- `"method": "jma2001"`（既定・推奨）: `data/jma2001.json.gz`（JMA2001 標準走時表）を双線形補間して走時を算出します（表範囲外は自動で単純近似へフォールバック）。
- `"method": "simple"`: `simple_vs_km_s`（既定 `3.5 km/s`）による単純近似へ切り替えられます。

### 1-3. 発報しきい値と震央コード表（`alarm_plus` / `esp32`）
震度コード対応：`0`=1未満、`1`=震度1、`2`=震度2、`3`=震度3、`4`=震度4、`5`=震度5弱、`6`=震度5強、`7`=震度6弱、`8`=震度6強、`9`=震度7

- `alarm_plus.min_intensity`（既定 `3`）: 観測地点の推定震度が震度 3 以上のときアラーム+ へ転送します。
- `alarm_plus.always_forward_warning`（既定 `true`）＋ `warning_min_intensity`（既定 `1`）: KEVi が警報（`IsWarning=true`）を受信した場合、観測地点の推定震度が震度 1 以上なら転送します。
- `alarm_plus.epicenter_csv_path`（既定 `"auto"`）: EXE/設定ファイルと同階層の `epicenter.csv`（配置した場合）を最優先し、無ければインストール済みアラーム+ フォルダ（`C:\Program Files (x86)\緊急地震速報アラーム+\epicenter.csv` 等）を自動検出します。
- `esp32.min_intensity`（既定 `4`）: 観測地点の推定震度が震度 4 以上のとき ESP32 へ `EMG_ON` を送出します。

---

## 2. KEVi 側の `WebhookAction` 設定

1. KEVi で **強震モニタタブ** が表示されていること、および EEW Client by DMDATA.JP 連携を使用していないことを確認します（1 点検知の初報も含めて最速で受けたい場合は「詳細な情報を表示する」を ON）。
2. KEVi の **「設定画面を開く」→「ワークフロー」** を開き、**「新しいワークフローを作成」**（`+`）して有効チェックを ON にします。
3. **トリガー** に **`(強震モニタ)緊急地震速報`** を選択します：
   - 条件(震度/M): 最大震度 **`震度不明`** ＋ **`以上を含む` ON**、マグニチュード **`M0.0` 以上**
   - 条件(発表･更新): **`新規発表`・`続報発表`・`より精度の高い情報ソースからの情報`・`最終報`・`キャンセル報`** をすべて **ON**
   - 条件(変更等): 重複発火防止のため **すべて OFF 推奨**
4. **アクション** の `+` を押して **`指定したURLに内容をPOST`** を追加し、URL に以下を指定します（`config.exe` の「KEVi / アラーム+」タブの **「URL をコピー」** ボタンからコピーできます）：
   ```text
   http://127.0.0.1:8765/kevi/eew
   ```
5. **画面左上の保存アイコン（フロッピーマーク）を押して保存します**（自動保存されないため必須）。
6. アラーム+ 設定とブリッジ起動後に、トリガー右側の **▶（テスト実行）** ボタンを押し、HTTP 200 の JSON 応答とアラーム+ の `[訓練]` 音声発報を確認します。

> **予備方式（`ExecuteFileAction` を使う場合）**: `kevi_trigger.bat` を指定し、「プロセス終了を待機する」OFF・「コンソールのウィンドウを表示する」OFF に設定してください。

---

## 3. 緊急地震速報アラーム+ 側の設定

※ The Last 10-Second（L10S）や SignalNow Professional（SNP）の導入は不要です。

タスクバーの `^` を開き、緊急地震速報アラーム+ のトレイアイコンを右クリック → **「各種設定」** を開いて以下を設定し、「OK」で保存します。

### 3-1. 『その他の設定（2）』タブ → `同時配信設定(TCPユニキャスト)`【必須】
| 設定項目 | 推奨設定 | 備考 |
| :--- | :--- | :--- |
| **`同時配信機能(TCP)オン`** | **ON** | TCP 待ち受けを有効化 |
| **`動作`** | **`クライアント`** | クライアントモードで TCP 待ち受け開始 |
| **`サーバーのアドレス`** | **`127.0.0.1`** | 接続元 IP フィルタと一致させるため必須 |
| **`ポート`** | **`50001`** | `config.json` の `alarm_plus.port` と一致させる |
| **`受信震度`** | **`1未満` 以上**（または **`不明` 以上**） | しきい値はブリッジ側で制御するため広めに受理 |
| **`時刻補正通信`** | **`1440` 分毎** | 同一 PC 上で時刻差 0 秒のため最小頻度を推奨 |
| **`ログインごとにポートを占有する`** | **OFF（必須）** | ON のままだと画面ロック時にポートが閉じられます |

### 3-2. 24 時間稼働向けの推奨設定
- **『その他の設定（1）』タブ**:
  - `同時配信機能(UDP)オン`: **OFF**
  - `The Last 10-Second 監視設定`: すべて **OFF**
  - 画面通知を使う場合は `ウィンドウ自動クローズ設定(音声通知終了後)` の `アラームの通知画面` を **ON**、音声専用運用なら `通知画面オン` を **OFF**（通知ごとのメモリ増加防止）。
- **『その他の設定（3）』タブ**:
  - `SignalNow Professional 監視設定`: すべて **OFF**
  - `時刻補正機能オン`（SNP 連携用）: **OFF**
  - `アナウンス2でマグニチュードが1.0のとき読まない`: **ON 推奨**（PLUM 法仮定震源対策）
- **「サウンド設定」タブ**:
  - DirectSound を使用する場合は `サウンドをプリロードする` を **ON** 推奨。

設定保存後、メインウィンドウログに `TCP` — `初期化に成功しました。` が表示されることを確認します。単体疎通テストは `python test_send_dummy.py` で実施できます。

---

## 4. ブリッジの起動・Windows 自動起動設定（タスクスケジューラ推奨）

### 4-1. 手動起動とヘルス確認
- **単体 EXE 版**: `config.json` と同じフォルダで `bridge_server.exe`（コンソールあり）または `bridge_server_bg.exe`（常駐版・コンソール非表示）を起動します。
- **Python スクリプト版**: `python bridge_server.py --config config.json`
- 稼働確認（PowerShell）:
  ```powershell
  Invoke-RestMethod http://127.0.0.1:8765/health
  ```

### 4-2. Windows ログオン時の自動起動登録
スタートメニューから **「タスク スケジューラ」** → **「タスクの作成」** で以下 2 つを登録します（`<設置フォルダ>` は実際の配置先パスに読み替えてください）。

#### タスク 1：緊急地震速報アラーム+
- **全般**: 「ユーザーがログオンしているときのみ実行する」
- **トリガー**: `ログオン時`
- **操作**: プログラム `C:\Program Files (x86)\緊急地震速報アラーム+\alarm.exe`、開始オプション `C:\Program Files (x86)\緊急地震速報アラーム+`
- **条件**: 「AC 電源で使用している場合のみ〜」を **OFF**
- **設定**: **「タスクを停止するまでの時間」を OFF**、失敗時 1 分後再起動 ON、複数インスタンスは「新しいインスタンスを開始しない」

#### タスク 2：常駐ブリッジ
- **全般**: 「ユーザーがログオンしているときのみ実行する」
- **トリガー**: `ログオン時`
- **操作**:
  - **単体 EXE 版（推奨）**: プログラム `<設置フォルダ>\bridge_server_bg.exe`、引数なし、開始オプション `<設置フォルダ>`
  - **Python スクリプト版**: プログラム `where.exe pythonw` で確認した `pythonw.exe` のフルパス（例: `C:\Users\<ユーザー名>\AppData\Local\Programs\Python\Python312\pythonw.exe`）、引数 `<設置フォルダ>\bridge_server.py --config <設置フォルダ>\config.json`、開始オプション `<設置フォルダ>`
- **条件**: 「AC 電源で使用している場合のみ〜」を **OFF**
- **設定**: **「タスクを停止するまでの時間」を必ず OFF**、失敗時 1 分後再起動 ON、複数インスタンスは「新しいインスタンスを開始しない」

### 4-3. バックグラウンド EXE の手動停止方法
PyInstaller `--onefile` 形式は親子プロセス構成になるため、コマンドラインから停止する際は `/T` を指定します：
```powershell
taskkill /IM bridge_server_bg.exe /F /T
```

---

## 5. 配布 ZIP の構成と単体 EXE ビルド方法

### 5-1. Releases 配布 ZIP の収録ファイル（8 ファイル）
1. `bridge_server.exe`（常駐ブリッジ通常版・コンソール表示あり）
2. `bridge_server_bg.exe`（常駐ブリッジ常駐版・`--noconsole`）
3. `config.exe`（GUI 設定ツール・`--noconsole`）
4. `config.example.json`（設定テンプレート）
5. `README.md`
6. `LICENSE`
7. `THIRD_PARTY_NOTICES.md`
8. `docs/setup_guide.md`（本ドキュメント）

※ `config.json` は同梱されていません。ZIP 展開後に `config.exe` を起動して `config.json` を作成してから `bridge_server.exe`（または `bridge_server_bg.exe`）を起動してください（`jma2001.json.gz` は `bridge_server*.exe` に同梱済み、`logs\` は EXE 同階層に自動生成されます）。

### 5-2. ソースコードからの単体 EXE ビルド（任意）
```powershell
pip install pyinstaller
.\build_exe.bat
```
- `dist\bridge_server.exe`（通常版・コンソール表示あり）
- `dist\bridge_server_bg.exe`（常駐版・`--noconsole`）
- `dist\config.exe`（GUI 設定ツール・`--noconsole`）

---

## 6. ESP32 シリアル連携の有効化手順（任意・後付け拡張）

既定では `esp32.enabled: false`（ドライラン）のため、ESP32 未接続・`pyserial` 未導入でもエラー落ちせず動作します。

1. `pyserial` をインストールします：
   ```powershell
   pip install -r requirements-esp32.txt
   ```
2. ESP32 を USB 接続し、デバイスマネージャーまたは以下で COM ポート番号を確認します：
   ```powershell
   Get-CimInstance Win32_SerialPort | Select-Object DeviceID, Description
   ```
3. `config.json` の `esp32` セクションを編集してブリッジを再起動します：
   ```json
   "esp32": {
     "enabled": true,
     "port": "COM3",
     "baudrate": 9600,
     "command_on": "EMG_ON",
     "command_off": "EMG_OFF",
     "line_ending": "\n",
     "min_intensity": 4,
     "hold_after_arrival_seconds": 30,
     "min_on_seconds": 20,
     "max_on_seconds": 180,
     "allow_test": false,
     "allow_training": false
   }
   ```
   - ポートオープン前に `dtr=False, rts=False` を設定して ESP32 の自動リセットを防止しています。
   - ESP32 側は `9600bps / 8N1` で改行区切りの `EMG_ON` / `EMG_OFF` を受信してリレーを制御するスケッチを用意してください。
4. **単体パルス試験**（ブリッジ停止状態で実行）：
   ```powershell
   python -m core.esp32_controller --config config.json --pulse 3
   ```
5. **統合試験**（`--real` を付けた場合のみ ESP32 トリガー対象になります）：
   ```powershell
   python send_drill.py --preset chiba-east --real
   ```

---

## 7. ログ確認・自動テスト

- ログファイル: `logs\bridge.log`（UTF-8、5MB × 5 世代ローテーション）
  ```powershell
  Get-Content .\logs\bridge.log -Wait -Tail 30 -Encoding UTF8
  ```
- 単体・統合テスト:
  ```powershell
  python -m unittest discover -s tests -v
  ```
