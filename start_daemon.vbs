' A-Share T Assistant - silent background launcher (no console window).
' Starts Web UI (http://127.0.0.1:8766) + intraday monitor + WeChat push.
' Logs: data\logs\daemon.log    Stop: double-click stop_daemon.bat
Option Explicit
Dim fso, sh, baseDir, pyExe, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = baseDir

pyExe = ""
If fso.FileExists(baseDir & "\.venv\Scripts\pythonw.exe") Then
    pyExe = baseDir & "\.venv\Scripts\pythonw.exe"
ElseIf fso.FileExists(baseDir & "\..\market-radar\market-radar\.venv\Scripts\pythonw.exe") Then
    pyExe = baseDir & "\..\market-radar\market-radar\.venv\Scripts\pythonw.exe"
End If

If pyExe = "" Then
    MsgBox "Python environment not found." & vbCrLf & vbCrLf & _
           "Please double-click start_web.bat once to auto-install, then run start_daemon.vbs again.", _
           vbExclamation, "A-Share T Assistant"
    WScript.Quit 1
End If

cmd = Chr(34) & pyExe & Chr(34) & " " & Chr(34) & baseDir & "\run.py" & Chr(34) & " --no-browser"
sh.Run cmd, 0, False
