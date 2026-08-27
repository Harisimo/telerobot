Option Explicit

Dim shell, fileSystem, projectRoot, batchPath, command, result
Set shell = CreateObject("WScript.Shell")
Set fileSystem = CreateObject("Scripting.FileSystemObject")

projectRoot = fileSystem.GetParentFolderName(WScript.ScriptFullName)
batchPath = fileSystem.BuildPath(projectRoot, "Run_UI.bat")

If Not fileSystem.FileExists(batchPath) Then
    MsgBox "Run_UI.bat was not found next to this launcher." & vbCrLf & batchPath, vbCritical, "TeLeRobot"
    WScript.Quit 1
End If

shell.CurrentDirectory = projectRoot
shell.Environment("Process")("TELEROBOT_UI_HIDDEN") = "1"
command = "cmd.exe /d /c call " & QuoteCommandArgument(batchPath)
result = shell.Run(command, 0, True)

If result <> 0 Then
    MsgBox "TeLeRobot could not start." & vbCrLf & vbCrLf & _
        "Run Run_UI.bat directly to see the full diagnostic message and repair instructions.", _
        vbCritical, "TeLeRobot"
    WScript.Quit result
End If

Function QuoteCommandArgument(value)
    QuoteCommandArgument = Chr(34) & Replace(value, Chr(34), Chr(34) & Chr(34)) & Chr(34)
End Function
