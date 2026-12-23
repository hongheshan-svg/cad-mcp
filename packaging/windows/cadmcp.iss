; CadMCP Windows 安装程序（Inno Setup 6）。由 packaging/build.py 调用：
;   ISCC /DAppVersion=0.0.3 /DSourceDir=<nuitka 输出目录> /DOutputDir=dist /DHashFile=<files.sha256> /DCompany=... /DIconFile=... /DLicenseFile=... cadmcp.iss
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
; 每次安装都留日志（%TEMP%\Setup Log 日期 #编号.txt），用户报错时能查
SetupLogging=yes

[Languages]
Name: "chs"; MessagesFile: "ChineseSimplified.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "开机自动运行（最小化到托盘）"; GroupDescription: "启动："

; 升级：先用旧版自带的卸载程序卸掉旧版（见 UninstallOld），再装新版。卸载：只删安装目录和快捷方式。
; 用户数据不在安装目录，升级和卸载都不碰：%APPDATA%\CadMCP（授权、设置、node.yaml、policy.yaml、日志）
; 和 %USERPROFILE%\cadmcp（inputs、workspaces、releases、design）。不要加指向它们的 [UninstallDelete]。
[InstallDelete]
; 早期测试版（0.1.x，已撤下）带的 MFC 文件，程序不用
Type: files; Name: "{app}\mfc140u.dll"
Type: files; Name: "{app}\win32ui.pyd"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; BeforeInstall: MoveLockedFile; Check: NeedsCopy
; 各文件的 SHA-256，由 build.py 生成：被占用而内容没变的文件据此跳过
Source: "{#HashFile}"; DestName: "files.sha256"; Flags: dontcopy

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
// 覆盖安装时旧文件可能被别的程序占着：加载着的 dll 不能删但能改名；杀毒、加密、备份软件只读打开时连改名都不行。
// 不去猜是哪种占用，直接试着把旧文件改名移开：
//   移得开   → 新文件写到空出来的名字上，旧文件能删就删，删不掉的下次安装或卸载时清；
//   移不开   → 等几秒再试；内容和新文件相同就跳过，不同才请用户关掉占用的程序。
// 不要登记“重启后删除”：没重启前再装一次会被 Inno 拦下，要求先重启。
var
  Installing: Boolean;
  Hashes: TStringList;
  StuckCount: Integer;

function MoveAway(const Target: String; var Old: String): Boolean;
var
  I, J, Tries: Integer;
begin
  Result := False;
  Tries := 15;
  if StuckCount >= 5 then  // 很多文件都移不开时不再逐个等
    Tries := 1;
  for J := 1 to Tries do
  begin
    for I := 1 to 50 do
    begin
      Old := Target + '.cadmcp-old' + IntToStr(I);
      if not FileExists(Old) then
      begin
        Result := RenameFile(Target, Old);
        break;
      end;
    end;
    if Result then
      exit;
    if J < Tries then
      Sleep(300);
  end;
  StuckCount := StuckCount + 1;
end;

function SameContent(const Target: String): Boolean;
var
  Name: String;
begin
  Result := False;
  try
    if Hashes = nil then
    begin
      ExtractTemporaryFile('files.sha256');
      Hashes := TStringList.Create;
      Hashes.LoadFromFile(ExpandConstant('{tmp}\files.sha256'));
    end;
    Name := Copy(Target, Length(ExpandConstant('{app}')) + 2, Length(Target));
    Result := Hashes.IndexOf(Name + '=' + GetSHA256OfFile(Target)) >= 0;
  except
    Log('SameContent: ' + Target + ': ' + GetExceptionMessage);
  end;
end;

function NeedsCopy(): Boolean;
var
  Target, Old: String;
begin
  Result := True;
  if not Installing then  // 向导阶段也会来问，那时不能动文件
    exit;
  Target := ExpandConstant(CurrentFileName);
  if not FileExists(Target) then
    exit;
  if MoveAway(Target, Old) then
  begin
    RenameFile(Old, Target);
    exit;
  end;
  if SameContent(Target) then
  begin
    Log('NeedsCopy: in use but unchanged, skipped: ' + Target);
    Result := False;
  end;
end;

procedure MoveLockedFile();
var
  Target, Old: String;
begin
  Target := ExpandConstant(CurrentFileName);
  while FileExists(Target) do
  begin
    if MoveAway(Target, Old) then
    begin
      if not DeleteFile(Old) then
        Log('MoveLockedFile: ' + Target + ' -> ' + Old);
      exit;
    end;
    Log('MoveLockedFile failed: ' + Target);
    if SuppressibleMsgBox('文件正被其他程序占用，暂时不能更新：' + #13#10 + Target + #13#10#13#10 +
        '请关闭 SolidWorks 和正在使用 CadMCP 的 AI 客户端（如 Claude、Codex），再点“重试”。' + #13#10 +
        '仍然不行时，请重启电脑后先运行安装包，或暂时退出杀毒、加密软件。',
        mbError, MB_RETRYCANCEL, IDCANCEL) <> IDRETRY then
      exit;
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

// 装新版前先卸掉旧版：旧版卸载程序只删它自己装的文件，用户放进安装目录的文件和安装目录外的数据都不动。
// “所有用户”和“仅自己”两种装法各有一份登记，都要查，否则会同时留着两份程序。
// 卸不掉（用户拒绝授权、文件被占用）不中断：同一目录的继续覆盖安装，别处的那份提示用户自己卸载。
procedure UninstallOld(const AllUsers: Boolean);
var
  Key, Exe, Data: String;
  Code, I: Integer;
  Found: Boolean;
begin
  Key := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{0552C534-30CA-4110-BF8A-466C03869D3A}_is1';
  if AllUsers then
    Found := RegQueryStringValue(HKLM, Key, 'UninstallString', Exe)
  else
    Found := RegQueryStringValue(HKCU, Key, 'UninstallString', Exe);
  if not Found then
    exit;
  Exe := RemoveQuotes(Exe);
  if not FileExists(Exe) then
  begin
    Log('UninstallOld: missing ' + Exe);
    exit;
  end;
  WizardForm.StatusLabel.Caption := '正在卸载旧版本…';
  if Exec(Exe, '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART', '', SW_HIDE, ewWaitUntilTerminated, Code) and (Code = 0) then
    for I := 1 to 120 do  // 卸载程序最后才删自己，删掉才算卸完
    begin
      if not FileExists(Exe) then
        break;
      Sleep(500);
    end;
  if not FileExists(Exe) then
  begin
    Log('UninstallOld: done ' + Exe);
    exit;
  end;
  Log('UninstallOld: failed ' + Exe + ', code ' + IntToStr(Code));
  Data := RemoveBackslashUnlessRoot(ExtractFilePath(Exe));
  if CompareText(Data, RemoveBackslashUnlessRoot(ExpandConstant('{app}'))) <> 0 then
    SuppressibleMsgBox('电脑里还有一份旧版 CadMCP 没能自动卸载：' + #13#10 + Data + #13#10#13#10 +
      '新版会继续安装。装好后请到“设置 → 应用”里卸载旧的那份。', mbInformation, MB_OK, IDOK);
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  RunKey, Command: String;
  AutoStart: Boolean;
begin
  if CurStep = ssInstall then
  begin
    // 卸载旧版会删掉开机自启，用户原来开着的要还原
    RunKey := 'Software\Microsoft\Windows\CurrentVersion\Run';
    AutoStart := RegQueryStringValue(HKCU, RunKey, 'CadMCP', Command);
    UninstallOld(True);
    UninstallOld(False);
    if AutoStart then
      RegWriteStringValue(HKCU, RunKey, 'CadMCP', '"' + ExpandConstant('{app}') + '\CadMCP.exe" --minimized');
    RemoveOldFiles(ExpandConstant('{app}'));
    Installing := True;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
    RemoveOldFiles(ExpandConstant('{app}'));
end;
