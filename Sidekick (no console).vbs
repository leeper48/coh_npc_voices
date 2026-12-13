' Starts Sidekick without the black console window.
' Everything the console would have shown goes to sidekick.log in this folder
' (replaced on each start).  Use Sidekick.bat when you want to watch it live.
Option Explicit
Dim shell, fso, folder
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = folder
shell.Environment("Process")("PYTHONIOENCODING") = "utf-8"

' Sidekick doesn't always take its background worker with it when its window
' is closed.  A leftover worker keeps sidekick.log open, which stops the next
' start, so end any worker whose Sidekick is gone.
Dim wmi, proc, parents
Set wmi = GetObject("winmgmts:\\.\root\cimv2")
For Each proc In wmi.ExecQuery("SELECT * FROM Win32_Process WHERE Name='python.exe'")
    If Not IsNull(proc.CommandLine) Then
        If InStr(proc.CommandLine, "multiprocessing-fork") > 0 Then
            Set parents = wmi.ExecQuery("SELECT * FROM Win32_Process WHERE ProcessId=" & proc.ParentProcessId)
            If parents.Count = 0 Then proc.Terminate
        End If
    End If
Next
' 0 = hidden window, False = don't wait for it to finish
shell.Run "cmd /c venv\Scripts\python.exe cnv\sidekick.py > sidekick.log 2>&1", 0, False
