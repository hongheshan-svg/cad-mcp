; CadMCP Windows 安装程序（Inno Setup 6）。由 packaging/build.py 调用：
;   ISCC /DAppVersion=0.1.0 /DSourceDir=<nuitka 输出目录> /DOutputDir=dist /DCompany=... /DIconFile=... /DLicenseFile=... cadmcp.iss
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef Company
  #define Company "CadMCP"
#endif

[Setup]
AppId={{0552C534-30CA-4110-BF8A-466C03869D3A}
AppName=CadMCP
AppVersion={#AppVersion}
AppPublisher={#Company}
DefaultDirName={autopf}\CadMCP
DefaultGroupName=CadMCP
UninstallDisplayIcon={app}\CadMCP.exe
SetupIconFile={#IconFile}
LicenseFile={#LicenseFile}
OutputDir={#OutputDir}
OutputBaseFilename=CadMCP-{#AppVersion}-windows-x64-setup
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
; 多线程压缩：打包快几倍，安装包略大
Compression=lzma2/normal
LZMAUseSeparateProcess=yes
LZMANumBlockThreads=4
SolidCompression=yes
WizardStyle=modern
PrivilegesRequiredOverridesAllowed=dialog
CloseApplications=force
; 只关闭占用本程序 exe 的进程。默认还按 dll 找，会把加载了这里运行库的 SolidWorks 也强行关掉，丢掉没保存的图
CloseApplicationsFilter=*.exe
RestartApplications=no

[Languages]
Name: "chs"; MessagesFile: "ChineseSimplified.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "开机自动运行（最小化到托盘）"; GroupDescription: "启动："

; 升级：同一 AppId 原地覆盖安装目录。卸载：只删安装目录和快捷方式。
; 用户数据不在安装目录，升级和卸载都不碰：%APPDATA%\CadMCP（授权、设置、node.yaml、policy.yaml、日志）
; 和 %USERPROFILE%\cadmcp（inputs、workspaces、releases、design）。不要加指向它们的 [UninstallDelete]。
[InstallDelete]
; 0.1.2 及以前带的 MFC 文件，程序不用
Type: files; Name: "{app}\mfc140u.dll"
Type: files; Name: "{app}\win32ui.pyd"
; 上次升级时让位的旧文件（见 [Code]），没人占用了就删掉
Type: files; Name: "{app}\*.cadmcp-old*"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; BeforeInstall: MoveLockedFile

[Icons]
Name: "{group}\CadMCP"; Filename: "{app}\CadMCP.exe"
; cadmcp-cli.exe 与主程序相同，只是控制台子系统：cmd / PowerShell 里运行 doctor、design approve 时会等它结束
Name: "{group}\CadMCP 命令行"; Filename: "{cmd}"; Parameters: "/K cadmcp-cli.exe --help"; WorkingDir: "{app}"
Name: "{group}\卸载 CadMCP"; Filename: "{uninstallexe}"
Name: "{autodesktop}\CadMCP"; Filename: "{app}\CadMCP.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "CadMCP";   ValueData: """{app}\CadMCP.exe"" --minimized"; Flags: uninsdeletevalue; Tasks: autostart
; 程序自己也会按设置写这个值：没勾安装任务时卸载也要删掉
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "CadMCP"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\CadMCP.exe"; Description: "{cm:LaunchProgram,CadMCP}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM CadMCP.exe"; Flags: runhidden; RunOnceId: "KillCadMCP"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM cadmcp-cli.exe"; Flags: runhidden; RunOnceId: "KillCadMCPCli"

[Code]
// 旧文件被别的程序加载着时删不掉，但 Windows 允许改名：改名让位，新文件照常写入，旧文件重启后删除。
procedure MoveLockedFile();
var
  Target, Old: String;
  I: Integer;
begin
  Target := ExpandConstant(CurrentFileName);
  if not FileExists(Target) then
    exit;
  if DeleteFile(Target) then
    exit;
  for I := 1 to 50 do
  begin
    Old := Target + '.cadmcp-old' + IntToStr(I);
    if not FileExists(Old) then
    begin
      if RenameFile(Target, Old) then
      begin
        Log('MoveLockedFile: ' + Target + ' -> ' + Old);
        if IsAdmin then
          RestartReplace(Old, '');
      end
      else
        Log('MoveLockedFile failed: ' + Target);
      exit;
    end;
  end;
end;
