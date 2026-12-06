; ============================================================
;  FastDownloader - Inno Setup 安装包脚本
;  编译:  ISCC.exe FastDownloader.iss
;  前置:  python build.py   (生成 dist\FastDownloader\)
; ============================================================
#define AppName "FastDownloader"
#define AppShortName "FastDownloader"
#define AppVersion "1.0.0"
#define AppPublisher "FastDownloader Project"
#define AppExeName "FastDownloader.exe"
#define SourceDir "dist\FastDownloader"

[Setup]
; ⚠ AppId 必须和改名前的旧包不同 —— 否则 Inno Setup 会认为"已安装过"，
;   直接沿用旧记录（安装到 C:\Program Files\TDMFastClone），不会走目录页。
AppId=C3F1A6D2-9B47-4E85-A1C3-7D06F28B4E19
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppShortName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
OutputDir=installer
OutputBaseFilename=FastDownloader-Setup-{#AppVersion}
SetupIconFile=build\icon.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
DisableDirPage=no
AllowNoIcons=yes
PrivilegesRequiredOverridesAllowed=dialog
MinVersion=10.0

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional tasks:"
Name: "startmenu"; Description: "Create a Start menu shortcut"; GroupDescription: "Additional tasks:"; Flags: checkedonce

[Files]
; ⚠ 顺序很重要：先把程序文件装好，文档单独放最后。
;   1) 主程序
Source: "{#SourceDir}\{#AppExeName}"; DestDir: "{app}"; Flags: ignoreversion
;   2) 其余依赖（_internal 等），跳过 Tcl/Tk 自带的 README（会和文档重名冲突）
Source: "{#SourceDir}\*"; DestDir: "{app}"; \
    Flags: ignoreversion recursesubdirs createallsubdirs; \
    Excludes: "README.md"
;   3) 文档：⚠ **不要用 isreadme** —— 它会让安装结束时自动打开 README，
;      文件被占用/被杀软扫描时 ShellExecuteEx 会失败并弹
;      "Unable to execute file ... code 2147746293"（用户已遇到）。
Source: "README.md"; DestDir: "{app}"; \
    Flags: ignoreversion skipifsourcedoesntexist
Source: "执行方案.md"; DestDir: "{app}"; \
    Flags: ignoreversion skipifsourcedoesntexist
Source: "使用说明.txt"; DestDir: "{app}"; \
    Flags: ignoreversion skipifsourcedoesntexist
Source: "LICENSE.txt"; DestDir: "{app}"; \
    Flags: ignoreversion skipifsourcedoesntexist

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; Tasks: startmenu
Name: "{group}\Uninstall {#AppName}"; Filename: "{uninstallexe}"; Tasks: startmenu
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; IconFilename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
; ⚠ 顺带清掉改名前遗留的旧**安装目录** TDMFastClone
;   （配置目录 %APPDATA%\TDMFastClone 不在这里删 ——
;     程序启动时会自动把它迁移到 %APPDATA%\FastDownloader）
Type: filesandordirs; Name: "{autopf}\TDMFastClone"
