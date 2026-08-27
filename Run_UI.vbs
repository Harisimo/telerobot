Option Explicit

Dim shell, fileSystem, projectRoot, batchPath, runtimeDir, logPath, command, result
Set shell = CreateObject("WScript.Shell")
Set fileSystem = CreateObject("Scripting.FileSystemObject")

projectRoot = fileSystem.GetParentFolderName(WScript.ScriptFullName)
batchPath = fileSystem.BuildPath(projectRoot, "Run_UI.bat")
runtimeDir = fileSystem.BuildPath(projectRoot, "_runtime")
logPath = fileSystem.BuildPath(runtimeDir, "run_ui_last_error.log")

If Not fileSystem.FileExists(batchPath) Then
    MsgBox "Run_UI.bat was not found next to this launcher." & vbCrLf & batchPath, vbCritical, "TeLeRobot"
    WScript.Quit 1
End If

If Not fileSystem.FolderExists(runtimeDir) Then
    fileSystem.CreateFolder(runtimeDir)
End If

shell.CurrentDirectory = projectRoot
shell.Environment("Process")("TELEROBOT_UI_HIDDEN") = "1"
command = "cmd.exe /d /c call " & QuoteCommandArgument(batchPath) & _
    " > " & QuoteCommandArgument(logPath) & " 2>&1"
result = shell.Run(command, 0, True)

If result <> 0 Then
    MsgBox "TeLeRobot could not start. Run Run_UI.bat directly for the visible diagnostic console." & _
        vbCrLf & vbCrLf & ReadDiagnostic(logPath), vbCritical, "TeLeRobot"
    WScript.Quit result
End If

If fileSystem.FileExists(logPath) Then
    fileSystem.DeleteFile logPath, True
End If

Function QuoteCommandArgument(value)
    QuoteCommandArgument = Chr(34) & Replace(value, Chr(34), Chr(34) & Chr(34)) & Chr(34)
End Function

Function ReadDiagnostic(path)
    Dim stream, text
    If Not fileSystem.FileExists(path) Then
        ReadDiagnostic = "No diagnostic output was captured."
        Exit Function
    End If
    Set stream = fileSystem.OpenTextFile(path, 1, False)
    text = stream.ReadAll
    stream.Close
    If Len(Trim(text)) = 0 Then text = "No diagnostic output was captured."
    ReadDiagnostic = text
End Function
