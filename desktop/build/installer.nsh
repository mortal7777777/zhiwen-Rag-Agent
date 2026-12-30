; 知问 ZhiWen NSIS 安装程序定制脚本（electron-builder nsis.include 钩子）
;
; 安装前版本检测（修复重复点击安装包会重复安装的问题）：
;   - 已安装同版本 → 弹窗提示，可直接启动已安装的知问，不再重复解压安装
;   - 已安装更高版本 → 警告降级风险，默认取消（确认后才降级）
;   - 已安装更低版本 / 全新安装 → 正常安装（升级）
;   - /force 参数跳过版本检测（强制重装 / 降级 / 修复），如：
;       zhiwen-setup-0.3.16.exe /force
;   - 静默安装（/S，electron-updater 自动更新走此路径）：同版本或更高版本直接成功退出，
;     仅在安装包版本更新时执行升级，避免自动更新空转重装或降级
;
; 版本来源：卸载注册表项 DisplayVersion（electron-builder 安装时写入），
; 注册表缺失时回退读取已安装主程序 ZhiWen.exe 的文件版本。

!ifndef BUILD_UNINSTALLER

!include "LogicLib.nsh"
!include "FileFunc.nsh"

; 注意：本文件被 electron-builder 放在共享头（installer.nsi 的 common.nsh / multiUser.nsh 之前），
; 因此这里只能用命令行 -D 传入的宏（PRODUCT_FILENAME / UNINSTALL_APP_KEY / VERSION），
; 不能引用模板稍后才定义的 APP_EXECUTABLE_FILENAME / UNINSTALL_REGISTRY_KEY。
!define ZHIWEN_EXE_FILE "${PRODUCT_FILENAME}.exe"
!define ZHIWEN_UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${UNINSTALL_APP_KEY}"

Var zwInstalledVersion
Var zwInstalledExe
Var zwVersionOld
Var zwVersionNew
Var zwVersionCmp
Var zwOldMajor
Var zwOldMinor
Var zwOldPatch
Var zwOldBuild

; 提交当前数字段：$R6 = 数字串，$R5 = 段序号（0..3），写入 $R1..$R4
!macro ZHIWEN_COMMIT_VERSION_PART
  ${If} $R6 == ""
    StrCpy $R6 0
  ${Else}
    IntOp $R6 $R6 + 0
  ${EndIf}
  ${If} $R5 == 0
    StrCpy $R1 $R6
  ${ElseIf} $R5 == 1
    StrCpy $R2 $R6
  ${ElseIf} $R5 == 2
    StrCpy $R3 $R6
  ${ElseIf} $R5 == 3
    StrCpy $R4 $R6
  ${EndIf}
  IntOp $R5 $R5 + 1
!macroend

; 解析版本串（如 "v0.3.16"、"0.3.16-beta.1"、"0.3.16.0"）
; 入参：$R0 = 版本串；出参：$R1..$R4 = major / minor / patch / build（缺失或非数字记 0）
; 预发布后缀（- / + 之后）忽略
Function ZhiWenParseVersion
  Push $R5
  Push $R6
  Push $R7
  Push $R8
  Push $R9

  StrCpy $R1 0
  StrCpy $R2 0
  StrCpy $R3 0
  StrCpy $R4 0
  StrCpy $R5 0
  StrCpy $R6 ""

  ; 去掉前导 v / V
  StrCpy $R7 $R0 1
  StrCmp $R7 "v" 0 +2
    StrCpy $R0 $R0 "" 1
  StrCpy $R7 $R0 1
  StrCmp $R7 "V" 0 +2
    StrCpy $R0 $R0 "" 1

  StrLen $R7 $R0
  StrCpy $R8 0

  ${Do}
    ${If} $R8 >= $R7
      ${ExitDo}
    ${EndIf}
    StrCpy $R9 $R0 1 $R8
    ${If} $R9 == "."
      !insertmacro ZHIWEN_COMMIT_VERSION_PART
      StrCpy $R6 ""
    ${ElseIf} $R9 == "-"
    ${OrIf} $R9 == "+"
      ${ExitDo}
    ${ElseIf} $R9 == "0"
    ${OrIf} $R9 == "1"
    ${OrIf} $R9 == "2"
    ${OrIf} $R9 == "3"
    ${OrIf} $R9 == "4"
    ${OrIf} $R9 == "5"
    ${OrIf} $R9 == "6"
    ${OrIf} $R9 == "7"
    ${OrIf} $R9 == "8"
    ${OrIf} $R9 == "9"
      StrCpy $R6 "$R6$R9"
    ${EndIf}
    IntOp $R8 $R8 + 1
  ${Loop}

  ; 提交最后一段
  !insertmacro ZHIWEN_COMMIT_VERSION_PART

  Pop $R9
  Pop $R8
  Pop $R7
  Pop $R6
  Pop $R5
FunctionEnd

; 比较安装包版本与已安装版本
; 入参：$zwVersionOld = 已安装版本；$zwVersionNew = 安装包版本
; 出参：$zwVersionCmp = 1（安装包更新）/ 0（同版本）/ -1（安装包更旧，即降级）
Function ZhiWenCompareVersions
  Push $R0
  Push $R1
  Push $R2
  Push $R3
  Push $R4

  StrCpy $R0 $zwVersionOld
  Call ZhiWenParseVersion
  StrCpy $zwOldMajor $R1
  StrCpy $zwOldMinor $R2
  StrCpy $zwOldPatch $R3
  StrCpy $zwOldBuild $R4

  StrCpy $R0 $zwVersionNew
  Call ZhiWenParseVersion

  StrCpy $zwVersionCmp 0
  ${If} $R1 > $zwOldMajor
    StrCpy $zwVersionCmp 1
  ${ElseIf} $R1 < $zwOldMajor
    StrCpy $zwVersionCmp -1
  ${ElseIf} $R2 > $zwOldMinor
    StrCpy $zwVersionCmp 1
  ${ElseIf} $R2 < $zwOldMinor
    StrCpy $zwVersionCmp -1
  ${ElseIf} $R3 > $zwOldPatch
    StrCpy $zwVersionCmp 1
  ${ElseIf} $R3 < $zwOldPatch
    StrCpy $zwVersionCmp -1
  ${ElseIf} $R4 > $zwOldBuild
    StrCpy $zwVersionCmp 1
  ${ElseIf} $R4 < $zwOldBuild
    StrCpy $zwVersionCmp -1
  ${EndIf}

  Pop $R4
  Pop $R3
  Pop $R2
  Pop $R1
  Pop $R0
FunctionEnd

; 探测已安装的知问
; 出参：$zwInstalledVersion = 已安装版本（空串 = 未安装 / 安装已损坏，按正常安装处理）
;       $zwInstalledExe = 已安装主程序路径
Function ZhiWenDetectInstalled
  Push $R0

  StrCpy $zwInstalledVersion ""
  StrCpy $zwInstalledExe "$INSTDIR\${ZHIWEN_EXE_FILE}"

  ReadRegStr $zwInstalledVersion HKCU "${ZHIWEN_UNINSTALL_KEY}" DisplayVersion
  ${If} $zwInstalledVersion == ""
    ReadRegStr $zwInstalledVersion HKLM "${ZHIWEN_UNINSTALL_KEY}" DisplayVersion
  ${EndIf}

  ; 注册表残留但主程序不存在（损坏 / 手工删目录）→ 视为未安装，走正常安装修复
  ${IfNot} ${FileExists} "$zwInstalledExe"
    StrCpy $zwInstalledVersion ""
    Pop $R0
    Return
  ${EndIf}

  ; 卸载项里没有版本号（很旧的安装）→ 读主程序文件版本兜底
  ${If} $zwInstalledVersion == ""
    ${GetFileVersion} "$zwInstalledExe" $zwInstalledVersion
  ${EndIf}

  Pop $R0
FunctionEnd

; electron-builder 钩子：在 .onInit 中执行（此时 $INSTDIR 已确定为已有安装目录）
!macro customInit
  Call ZhiWenDetectInstalled

  ${If} $zwInstalledVersion != ""
    ; /force：跳过版本检测，强制安装
    ${GetParameters} $R0
    ${GetOptions} $R0 "/force" $R1
    ${If} ${Errors}
      StrCpy $zwVersionOld $zwInstalledVersion
      StrCpy $zwVersionNew "${VERSION}"
      Call ZhiWenCompareVersions

      ${If} $zwVersionCmp == 1
        ; 安装包更新 → 正常升级
      ${ElseIf} $zwVersionCmp == 0
        ; 同版本 → 不重复安装
        ${If} ${Silent}
          !insertmacro quitSuccess
        ${EndIf}
        MessageBox MB_YESNO|MB_ICONINFORMATION|MB_TOPMOST \
          "知问 ZhiWen v${VERSION} 已经安装，无需重复安装。$\n$\n选择「是」直接启动知问；选择「否」退出。$\n（如需强制重新安装，请用命令行参数 /force 运行安装包）" \
          /SD IDYES IDYES zhiwen_same_launch IDNO zhiwen_same_quit
      zhiwen_same_launch:
        ExecShell "open" "$zwInstalledExe"
      zhiwen_same_quit:
        !insertmacro quitSuccess
      ${Else}
        ; 已安装更高版本 → 默认取消，避免误降级
        ${If} ${Silent}
          !insertmacro quitSuccess
        ${EndIf}
        MessageBox MB_YESNO|MB_ICONEXCLAMATION|MB_TOPMOST \
          "检测到已安装更高版本的知问 v$zwInstalledVersion（当前安装包 v${VERSION}）。$\n$\n继续安装会降级到旧版本，可能导致数据不兼容。$\n选择「否」退出（推荐）；选择「是」仍要降级安装。" \
          /SD IDNO IDYES zhiwen_downgrade_go IDNO zhiwen_downgrade_quit
      zhiwen_downgrade_quit:
        !insertmacro quitSuccess
      zhiwen_downgrade_go:
      ${EndIf}
    ${EndIf}
  ${EndIf}
!macroend

!endif
