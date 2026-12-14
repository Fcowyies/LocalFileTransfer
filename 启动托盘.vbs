' Launch the tray service with no console window.
' NOTE: keep this file ASCII-only. WSH parses .vbs as ANSI(GBK) on zh-CN Windows,
' and a trailing byte of a UTF-8 Chinese comment can swallow the next code line.
'
' Uses python.exe (not pythonw.exe) on purpose: Windows Firewall usually has an
' allow rule for python.exe only, so a different executable name may be silently
' blocked and the phone cannot connect.

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

base = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = base

py = "C:\Windows\py.exe"
tray = base & "\tray.py"

If fso.FileExists(py) Then
    sh.Run """" & py & """ -3 """ & tray & """", 0, False
Else
    sh.Run "python.exe """ & tray & """", 0, False
End If
