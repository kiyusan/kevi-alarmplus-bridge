' KEVi ⇔ アラーム+ 常駐ブリッジをコンソール画面なしでバックグラウンド起動するラッパー
' Windows スタートアップ／タスクスケジューラからの自動起動用
Option Explicit

Dim shell, fso, scriptDir, cmd
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
cmd = "pythonw """ & scriptDir & "\bridge_server.py"" --config """ & scriptDir & "\config.json"""

' 第2引数 0 = 非表示ウィンドウ, 第3引数 False = 終了待機しない
shell.Run cmd, 0, False
