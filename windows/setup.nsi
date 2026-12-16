Unicode true
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 16
!include "MUI2.nsh"
!include "x64.nsh"
!include "LogicLib.nsh"
!define PRODUCT "快驴采购助手"
!define EXE "KuailvHelper.exe"
!define ARP "Software\Microsoft\Windows\CurrentVersion\Uninstall\KuailvHelper"
!define MUI_ICON "${BUILD}\app.ico"
!define MUI_UNICON "${BUILD}\app.ico"
Name "${PRODUCT}"
OutFile "${OUT}"
InstallDir "$LOCALAPPDATA\Programs\KuailvHelper"
ShowInstDetails nevershow
ShowUninstDetails nevershow
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=2052 "ProductName" "${PRODUCT}"
VIAddVersionKey /LANG=2052 "FileDescription" "${PRODUCT} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "LegalCopyright" "内部使用"
!define MUI_WELCOMEPAGE_TITLE "安装快驴采购助手"
!define MUI_WELCOMEPAGE_TEXT "将为当前 Windows 用户安装采购助手，并创建桌面和开始菜单快捷方式。$\r$\n$\r$\n本安装包包含商龙登录信息和门店地址，仅限授权人员使用。请勿对外分发。$\r$\n$\r$\n运行时需要 Edge 或 Chrome 浏览器。使用手机加购前，请连接已授权 USB 调试的安卓手机并打开快驴购物车。"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_RUN "$INSTDIR\${EXE}"
!define MUI_FINISHPAGE_RUN_TEXT "打开快驴采购助手"
!insertmacro MUI_PAGE_FINISH
!define MUI_UNCONFIRMPAGE_TEXT_TOP "将卸载采购助手及快捷方式。已保存的商龙登录信息、门店配置和采购记录会留在当前 Windows 用户的本机数据目录。"
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

!macro checkIdle
  SetShellVarContext current
  SetRegView 64
  System::Call 'kernel32::OpenMutexW(i 0x100000, i 0, w "Local\KuailvHelper.Desktop") p.r0'
  StrCmp $0 0 idle
  System::Call 'kernel32::CloseHandle(p r0)'
  MessageBox MB_OK|MB_ICONEXCLAMATION "请在任务栏通知区域右击快驴采购助手，选择退出，再重试。" /SD IDOK
  SetErrorLevel 2
  Abort
  idle:
!macroend

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP|MB_OK "本安装程序需要 64 位 Windows。" /SD IDOK
    Abort
  ${EndIf}
  !insertmacro checkIdle
FunctionEnd

Function un.onInit
  !insertmacro checkIdle
FunctionEnd

Section "安装"
  SetOutPath "$INSTDIR"
  File /r "${APP}\*.*"
  InitPluginsDir
  SetOutPath "$PLUGINSDIR"
  File "${TRANSFER}\login.key"
  File "${TRANSFER}\login.bin"
  File "login-transfer.cjs"
  SetOutPath "$INSTDIR\_internal"
  nsExec::ExecToStack /TIMEOUT=45000 '"$INSTDIR\_internal\node.exe" "$PLUGINSDIR\login-transfer.cjs" install "$PLUGINSDIR"'
  Pop $0
  Pop $1
  Delete "$PLUGINSDIR\login.key"
  Delete "$PLUGINSDIR\login.bin"
  Delete "$PLUGINSDIR\login-transfer.cjs"
  StrCmp $0 0 loginOK
  MessageBox MB_OK|MB_ICONEXCLAMATION "商龙自动登录配置未能写入。请检查现有账户是否不同或 Windows 加密服务是否可用。" /SD IDOK
  SetErrorLevel 3
  loginOK:
  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  CreateDirectory "$SMPROGRAMS\${PRODUCT}"
  CreateShortcut "$DESKTOP\${PRODUCT}.lnk" "$INSTDIR\${EXE}"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\${PRODUCT}.lnk" "$INSTDIR\${EXE}"
  CreateShortcut "$SMPROGRAMS\${PRODUCT}\卸载${PRODUCT}.lnk" "$INSTDIR\Uninstall.exe"
  WriteRegStr HKCU "${ARP}" "DisplayName" "${PRODUCT}"
  WriteRegStr HKCU "${ARP}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${ARP}" "DisplayIcon" "$INSTDIR\${EXE}"
  WriteRegStr HKCU "${ARP}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${ARP}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
  WriteRegStr HKCU "${ARP}" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
  WriteRegDWORD HKCU "${ARP}" "NoModify" 1
  WriteRegDWORD HKCU "${ARP}" "NoRepair" 1
  SectionGetSize 0 $0
  WriteRegDWORD HKCU "${ARP}" "EstimatedSize" $0
SectionEnd

Section "Uninstall"
  Delete "$DESKTOP\${PRODUCT}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT}\${PRODUCT}.lnk"
  Delete "$SMPROGRAMS\${PRODUCT}\卸载${PRODUCT}.lnk"
  RMDir "$SMPROGRAMS\${PRODUCT}"
  !include "${BUILD}\uninstall.nsh"
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  DeleteRegKey HKCU "${ARP}"
SectionEnd
