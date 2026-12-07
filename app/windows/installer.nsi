Unicode true
!include "LogicLib.nsh"
Name "拾光 Windows 验收版"
OutFile "${OUTPUT_EXE}"
InstallDir "$LOCALAPPDATA\Programs\Shiguang Validation"
RequestExecutionLevel user
Page instfiles
UninstPage uninstConfirm
UninstPage instfiles

Section "拾光 Windows 验收版"
  # Do not overlay an old running installation or leave mixed DLLs on upgrade.
  IfFileExists "$INSTDIR\*" 0 fresh
    MessageBox MB_ICONSTOP "目标目录已存在。请先卸载旧验收版，或选择新的空目录。"
    Abort
  fresh:
  SetOutPath "$INSTDIR"
  File /r "${APP_DIR}\*"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateDirectory "$SMPROGRAMS\拾光 Windows 验收版"
  CreateShortcut "$SMPROGRAMS\拾光 Windows 验收版\拾光.lnk" "$INSTDIR\Shiguang.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ShiguangValidation" "DisplayName" "拾光 Windows 验收版"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ShiguangValidation" "UninstallString" '$\"$INSTDIR\Uninstall.exe$\"'
SectionEnd

Section "Uninstall"
  ClearErrors
  IfFileExists "$INSTDIR\Shiguang.exe" 0 +2
    Delete "$INSTDIR\Shiguang.exe"
  IfFileExists "$INSTDIR\ShiguangBackend.exe" 0 +2
    Delete "$INSTDIR\ShiguangBackend.exe"
  ${If} ${Errors}
    MessageBox MB_ICONSTOP "无法卸载，请先关闭拾光再重试。"
    Abort
  ${EndIf}
  !include "${UNINSTALL_FILES}"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\拾光 Windows 验收版\拾光.lnk"
  RMDir "$SMPROGRAMS\拾光 Windows 验收版"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ShiguangValidation"
SectionEnd
