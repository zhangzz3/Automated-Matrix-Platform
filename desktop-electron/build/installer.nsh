!macro KillSynapseProcess imageName
  DetailPrint "Stopping ${imageName} if running..."
  nsExec::ExecToLog 'taskkill /IM ${imageName}'
  Sleep 800
  nsExec::ExecToLog 'taskkill /F /T /IM ${imageName}'
!macroend

!ifdef BUILD_UNINSTALLER
  Var /GLOBAL deleteSynapseUserData
!endif

!macro customInit
  ; Stop the packaged app and all managed child processes before install.
  !insertmacro KillSynapseProcess "SynapseAutomation.exe"
  !insertmacro KillSynapseProcess "supervisor.exe"
  !insertmacro KillSynapseProcess "backend.exe"
  !insertmacro KillSynapseProcess "playwright-worker.exe"
  !insertmacro KillSynapseProcess "celery-worker.exe"
  !insertmacro KillSynapseProcess "redis-server.exe"
  Sleep 1500
!macroend

!macro customInstall
  CreateShortCut "$DESKTOP\数智自动化平台.lnk" "$INSTDIR\数智自动化平台.exe"
!macroend

!macro customUnInstall
  Delete "$DESKTOP\数智自动化平台.lnk"
  Delete "$DESKTOP\SynapseAutomation.lnk"
  ${if} $deleteSynapseUserData == "1"
    RMDir /r "$APPDATA\数智自动化平台"
    DetailPrint "已删除本地用户数据: $APPDATA\数智自动化平台"
  ${else}
    DetailPrint "已保留本地用户数据: $APPDATA\数智自动化平台"
  ${endif}
!macroend

; Keep user data by default. Record the choice here, then delete only after
; the application files have actually been uninstalled.
!macro customUnInit
  StrCpy $deleteSynapseUserData "0"
  ; Stop the desktop process and all managed child services so Windows can
  ; remove the application directory completely.
  !insertmacro KillSynapseProcess "SynapseAutomation.exe"
  !insertmacro KillSynapseProcess "数智自动化平台.exe"
  !insertmacro KillSynapseProcess "supervisor.exe"
  !insertmacro KillSynapseProcess "backend.exe"
  !insertmacro KillSynapseProcess "playwright-worker.exe"
  !insertmacro KillSynapseProcess "celery-worker.exe"
  !insertmacro KillSynapseProcess "redis-server.exe"
  Sleep 1500
  ${ifNot} ${isUpdated}
    MessageBox MB_ICONQUESTION|MB_YESNO|MB_DEFBUTTON2 \
      "是否同时删除本地数据？\r\n\r\n选择“否”将保留账号、Cookie、浏览器配置、稳定指纹、代理绑定、素材和任务记录，重新安装后仍可继续使用。\r\n\r\n选择“是”将永久删除全部本地数据。" \
      IDNO keep_user_data
    MessageBox MB_ICONEXCLAMATION|MB_YESNO|MB_DEFBUTTON2 \
      "请再次确认：删除后账号、Cookie、指纹、代理绑定、素材和任务记录将无法恢复。确定继续吗？" \
      IDNO keep_user_data
    StrCpy $deleteSynapseUserData "1"
    Goto user_data_choice_done
    keep_user_data:
    StrCpy $deleteSynapseUserData "0"
    user_data_choice_done:
  ${endif}
!macroend
