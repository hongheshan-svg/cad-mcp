; CadMCP Windows 安装程序（Inno Setup 6）。由 packaging/build.py 调用：
;   ISCC /DAppVersion=0.0.2 /DSourceDir=<nuitka 输出目录> /DOutputDir=dist /DCompany=... /DIconFile=... /DLicenseFile=... cadmcp.iss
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
; 早期测试版（0.1.x，已撤下）带的 MFC 文件，程序不用
Type: files; Name: "{app}\mfc140u.dll"
Type: files; Name: "{app}\win32ui.pyd"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; BeforeInstall: MoveLockedFile

[Icons]
Name: "{group}\CadMCP"; Filename: "{app}\CadMCP.exe"
; cadmcp-cli.exe 与主程序相同，只是控制台子系统：cmd / PowerShell 里运行 doctor、design approve 时会等它结束
Name: "{group}\CadMCP 命令行"; Filename: "{cmd}"; Parameters: "/K cadmcp-cli.exe --help"; WorkingDir: "{app}"
Name: "{group}\卸载 CadMCP"; Filename: "{uninstallexe}"
Name: "{autodesktop}\CadMCP"; Filename: "{app}\CadMCP.exe"; Tasks: desktopicon

[Registry]
; 开机自启由 [Run] 写、程序自己也会按设置写：卸载时删掉
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "CadMCP"; Flags: uninsdeletevalue

[Run]
; 标准用户输管理员密码安装时，[Registry] 的 HKCU 是管理员的账户：以原来的用户身份写，才对本人生效
Filename: "{sys}\reg.exe"; Parameters: "add HKCU\Software\Microsoft\Windows\CurrentVersion\Run /v CadMCP /t REG_SZ /d ""\""{app}\CadMCP.exe\"" --minimized"" /f"; Flags: runhidden runasoriginaluser; Tasks: autostart
Filename: "{app}\CadMCP.exe"; Description: "{cm:LaunchProgram,CadMCP}"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM CadMCP.exe"; Flags: runhidden; RunOnceId: "KillCadMCP"
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM cadmcp-cli.exe"; Flags: runhidden; RunOnceId: "KillCadMCPCli"

[Code]
// 旧文件被别的程序加载着时替换不了，但 Windows 允许改名：改名让位，新文件照常写入，
// 旧文件在下次安装或卸载时删除。不要登记“重启后删除”：没重启前再装一次会被 Inno 拦下，要求先重启。
function IsLocked(const FileName: String): Boolean;
var
  Stream: TFileStream;
  I: Integer;
begin
  Result := True;
  for I := 1 to 6 do  // 杀毒软件扫描等只占一小会儿：等约一秒再下结论
  begin
    try
      Stream := TFileStream.Create(FileName, fmOpenReadWrite or fmShareDenyNone);
      Stream.Free;
      Result := False;
    except
    end;
    if not Result then
      exit;
    Sleep(200);
  end;
end;

procedure MoveLockedFile();
var
  Target, Old: String;
  I: Integer;
begin
  Target := ExpandConstant(CurrentFileName);
  if not FileExists(Target) then
    exit;
  if not IsLocked(Target) then
    exit;
  for I := 1 to 50 do
  begin
    Old := Target + '.cadmcp-old' + IntToStr(I);
    if not FileExists(Old) then
    begin
      if RenameFile(Target, Old) then
        Log('MoveLockedFile: ' + Target + ' -> ' + Old)
      else
        Log('MoveLockedFile failed: ' + Target);
      exit;
    end;
  end;
end;

procedure RemoveOldFiles(const Folder: String);
var
  Found: TFindRec;
begin
  if not FindFirst(Folder + '\*', Found) then
    exit;
  try
    repeat
      if (Found.Name <> '.') and (Found.Name <> '..') then
      begin
        if (Found.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
          RemoveOldFiles(Folder + '\' + Found.Name)
        else if Pos('.cadmcp-old', Found.Name) > 0 then
          DeleteFile(Folder + '\' + Found.Name);
      end;
    until not FindNext(Found);
  finally
    FindClose(Found);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
    RemoveOldFiles(ExpandConstant('{app}'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RemoveOldFiles(ExpandConstant('{app}'));
end;
