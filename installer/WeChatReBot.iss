#ifndef AppVersion
  #error AppVersion is required
#endif

#ifndef UpdateUI
  #ifdef ShellDir
    #ifndef ShellId
      #error ShellId is required when ShellDir is defined
    #endif
  #else
    #ifndef ManagerExe
      #error ShellDir or ManagerExe is required
    #endif
  #endif

  #ifdef PayloadUrl
    #ifndef PayloadSHA256
      #error PayloadSHA256 is required for an online installer
    #endif
    #define OnlinePayload
  #else
    #ifndef PayloadArchive
      #error PayloadArchive is required for an offline installer
    #endif
  #endif
#endif

#define ProductName "WeChat ReBot"
#define ProductPublisher "WeChat ReBot"
#ifdef SmokeInstaller
  #define ProductAppIdRegistry "{374E927D-9F43-44D6-81C5-E89E7668F7B2}_is1"
#else
  #define ProductAppIdRegistry "{1C4802AA-38EB-4B98-9A1A-8D14A6C7DC31}_is1"
#endif

[Setup]
#ifdef SmokeInstaller
AppId={{374E927D-9F43-44D6-81C5-E89E7668F7B2}
#else
AppId={{1C4802AA-38EB-4B98-9A1A-8D14A6C7DC31}
#endif
AppName={#ProductName}
AppVersion={#AppVersion}
AppVerName={#ProductName} {#AppVersion}
AppPublisher={#ProductPublisher}
AppPublisherURL=https://ss.yyslss.online/
AppSupportURL=https://ss.yyslss.online/
AppUpdatesURL=https://github.com/c4znr7jpdy-arch/wechatrebot/releases
VersionInfoVersion={#AppVersion}
VersionInfoCompany={#ProductPublisher}
VersionInfoDescription={#ProductName} 标准安装程序
VersionInfoProductName={#ProductName}
#ifdef UpdateUI
DefaultDirName={tmp}
CreateAppDir=no
UsePreviousAppDir=no
UsePreviousPrivileges=no
PrivilegesRequired=lowest
DisableWelcomePage=yes
DisableDirPage=yes
DisableReadyPage=yes
DisableProgramGroupPage=yes
Uninstallable=no
CreateUninstallRegKey=no
CloseApplications=no
RestartApplications=no
OutputBaseFilename=WeChatReBot-UpdateUI
#else
DefaultDirName={code:DefaultInstallDirectory}
DefaultGroupName={#ProductName}
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
UsePreviousPrivileges=yes
#endif
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupArchitecture=x64
MinVersion=10.0.17763
WizardStyle=modern
#ifndef UpdateUI
DisableWelcomePage=no
DisableReadyPage=no
DisableProgramGroupPage=auto
AllowNoIcons=yes
AllowCancelDuringInstall=no
CloseApplications=yes
RestartApplications=no
SetupMutex=WeChatReBotSetupMutex
AppMutex=WeChatReBotManagerMutex
#endif
SetupIconFile=..\src\wechatrebot_manager\app_webui\assets\app-icon.ico
#ifndef UpdateUI
#ifdef ShellDir
UninstallDisplayIcon={app}\shells\{#ShellId}\WeChatReBotShell.exe
#else
UninstallDisplayIcon={app}\manager\WeChatReBot.exe
#endif
Compression=lzma2/ultra64
SolidCompression=yes
ArchiveExtraction=full
OutputBaseFilename=WeChatReBot-Setup-{#AppVersion}
CreateUninstallRegKey=yes
Uninstallable=yes
UninstallDisplayName={#ProductName}
ChangesEnvironment=no
#endif

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

#ifdef UpdateUI
[Code]
#include "update-progress.iss"
#else
[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加选项："; Flags: unchecked

[Files]
#ifdef ShellDir
Source: "{#ShellDir}\*"; DestDir: "{tmp}\bootstrap"; Flags: recursesubdirs createallsubdirs dontcopy noencryption
#else
Source: "{#ManagerExe}"; DestDir: "{tmp}"; DestName: "WeChatReBot-bootstrap.exe"; Flags: dontcopy noencryption
#endif
#ifndef OnlinePayload
Source: "{#PayloadArchive}"; DestDir: "{tmp}"; DestName: "payload.zip"; Flags: dontcopy noencryption
#endif

#ifdef ShellDir
[Icons]
Name: "{autoprograms}\{#ProductName}"; Filename: "{app}\shells\{#ShellId}\WeChatReBotShell.exe"; WorkingDir: "{app}"; IconFilename: "{app}\shells\{#ShellId}\WeChatReBotShell.exe"
Name: "{autodesktop}\{#ProductName}"; Filename: "{app}\shells\{#ShellId}\WeChatReBotShell.exe"; WorkingDir: "{app}"; IconFilename: "{app}\shells\{#ShellId}\WeChatReBotShell.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\shells\{#ShellId}\WeChatReBotShell.exe"; Description: "启动 {#ProductName}"; Flags: postinstall nowait skipifsilent runasoriginaluser
#else
[Icons]
Name: "{autoprograms}\{#ProductName}"; Filename: "{app}\启动机器人.exe"; WorkingDir: "{app}"; IconFilename: "{app}\manager\WeChatReBot.exe"
Name: "{autodesktop}\{#ProductName}"; Filename: "{app}\启动机器人.exe"; WorkingDir: "{app}"; IconFilename: "{app}\manager\WeChatReBot.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\启动机器人.exe"; Description: "启动 {#ProductName}"; Flags: postinstall nowait skipifsilent runasoriginaluser
#endif

[UninstallDelete]
Type: filesandordirs; Name: "{app}"

[Code]
const
  LegacyUninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\WeChatReBot';
  NativeUninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#ProductAppIdRegistry}';

var
  DownloadPage: TDownloadWizardPage;
  ExtractionPage: TExtractionWizardPage;
  InstallPage: TOutputMarqueeProgressWizardPage;
  PayloadArchivePath: String;
  PayloadStagingPath: String;

function RegistryInstallLocation(Root: HKEY; const Key: String): String;
begin
  Result := '';
  RegQueryStringValue(Root, Key, 'InstallLocation', Result);
end;

function DefaultInstallDirectory(Param: String): String;
begin
  Result := RegistryInstallLocation(HKEY_CURRENT_USER, NativeUninstallKey);
  if Result = '' then
    Result := RegistryInstallLocation(HKEY_LOCAL_MACHINE_64, NativeUninstallKey);
  if Result = '' then
    Result := RegistryInstallLocation(HKEY_CURRENT_USER, LegacyUninstallKey);
  if Result = '' then
    Result := RegistryInstallLocation(HKEY_LOCAL_MACHINE_64, LegacyUninstallKey);
  if Result = '' then
    Result := ExpandConstant('{autopf}\WeChatReBot');
end;

function RegistryVersion(Root: HKEY; const Key: String; var Version: Int64): Boolean;
var
  VersionText: String;
begin
  Result := RegQueryStringValue(Root, Key, 'DisplayVersion', VersionText) and
    StrToVersion(VersionText, Version);
end;

procedure ConsiderInstalledVersion(Root: HKEY; const Key: String; var Found: Boolean;
  var Highest: Int64);
var
  Candidate: Int64;
begin
  if RegistryVersion(Root, Key, Candidate) then
  begin
    if (not Found) or (ComparePackedVersion(Candidate, Highest) > 0) then
      Highest := Candidate;
    Found := True;
  end;
end;

function HighestInstalledVersion(var Version: Int64): Boolean;
begin
  Result := False;
  Version := 0;
  ConsiderInstalledVersion(HKEY_CURRENT_USER, NativeUninstallKey, Result, Version);
  ConsiderInstalledVersion(HKEY_LOCAL_MACHINE_64, NativeUninstallKey, Result, Version);
  ConsiderInstalledVersion(HKEY_CURRENT_USER, LegacyUninstallKey, Result, Version);
  ConsiderInstalledVersion(HKEY_LOCAL_MACHINE_64, LegacyUninstallKey, Result, Version);
end;

function InitializeSetup: Boolean;
var
  InstalledVersion: Int64;
  SetupVersion: Int64;
begin
  Result := True;
  if not StrToVersion('{#AppVersion}', SetupVersion) then
  begin
    SuppressibleMsgBox('安装程序版本号无效，无法继续。', mbCriticalError, MB_OK, IDOK);
    Result := False;
    Exit;
  end;

  if HighestInstalledVersion(InstalledVersion) and
    (ComparePackedVersion(InstalledVersion, SetupVersion) > 0) then
  begin
    SuppressibleMsgBox(
      '电脑中已安装更高版本（' + VersionToStr(InstalledVersion) + '）。' + #13#10 +
      '为避免配置和数据不兼容，本安装程序不会执行降级。请先卸载当前版本，或使用更新版本的安装程序。',
      mbError, MB_OK, IDOK);
    Result := False;
  end;
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage(
    '正在下载安装文件',
    '请保持网络连接。安装程序会校验文件完整性，校验失败不会写入软件目录。',
    nil);
  DownloadPage.ShowBaseNameInsteadOfUrl := True;
  ExtractionPage := CreateExtractionPage(
    '正在准备安装文件',
    '正在解压经过校验的安装载荷，请稍候。',
    nil);
  ExtractionPage.ShowArchiveInsteadOfFile := True;
  InstallPage := CreateOutputMarqueeProgressPage(
    '正在安装 {#ProductName}',
    '正在校验并写入程序、运行环境和默认配置。');
end;

procedure AcquirePayload;
begin
  PayloadArchivePath := ExpandConstant('{tmp}\payload.zip');
#ifdef OnlinePayload
  DownloadPage.Clear;
  DownloadPage.Add('{#PayloadUrl}', 'payload.zip', '{#PayloadSHA256}');
  DownloadPage.Show;
  try
    DownloadPage.Download;
  finally
    DownloadPage.Hide;
  end;
#else
  ExtractTemporaryFile('payload.zip');
#endif
end;

procedure ExtractPayload;
begin
  PayloadStagingPath := ExpandConstant('{tmp}\wechatrebot-payload');
  DelTree(PayloadStagingPath, True, True, True);
  ForceDirectories(PayloadStagingPath);
  ExtractionPage.Clear;
  ExtractionPage.Add(PayloadArchivePath, PayloadStagingPath, True);
  ExtractionPage.Show;
  try
    ExtractionPage.Extract;
  finally
    ExtractionPage.Hide;
  end;
end;

function InstallVerifiedPayload: Boolean;
var
  BootstrapDir: String;
  BootstrapExe: String;
  ExitCode: Integer;
#ifdef ShellDir
  ExtractedCount: Integer;
#endif
  Params: String;
  Status: AnsiString;
  StatusFile: String;
begin
  StatusFile := ExpandConstant('{tmp}\native-install-status.json');
#ifdef ShellDir
  BootstrapDir := ExpandConstant('{tmp}\bootstrap');
  BootstrapExe := BootstrapDir + '\WeChatReBotShell.exe';
  ExtractedCount := ExtractTemporaryFiles('{tmp}\bootstrap\*');
  Log(Format('Extracted onedir bootstrap files=%d exe=%d', [ExtractedCount, Ord(FileExists(BootstrapExe))]));
  if (ExtractedCount <= 0) or (not FileExists(BootstrapExe)) then
  begin
    Result := False;
    Exit;
  end;
  Params := 'install-from-native-setup --payload "' + PayloadStagingPath +
    '" --install-root "' + RemoveBackslashUnlessRoot(WizardDirValue) +
    '" --shell-dir "' + BootstrapDir +
    '" --shell-id "{#ShellId}" --status-file "' + StatusFile + '"';
#else
  BootstrapDir := ExpandConstant('{tmp}');
  BootstrapExe := BootstrapDir + '\WeChatReBot-bootstrap.exe';
  ExtractTemporaryFile('WeChatReBot-bootstrap.exe');
  Params := 'install-from-native-setup --payload "' + PayloadStagingPath +
    '" --install-root "' + RemoveBackslashUnlessRoot(WizardDirValue) +
    '" --status-file "' + StatusFile + '"';
#endif
  InstallPage.Show;
  InstallPage.Animate;
  ExitCode := -1;
  try
    Result := Exec(
      BootstrapExe,
      Params,
      BootstrapDir,
      SW_HIDE,
      ewWaitUntilTerminated,
      ExitCode) and (ExitCode = 0);
  finally
    InstallPage.Hide;
  end;
  Log(Format('Native install launched=%d exit=%d', [Ord(Result), ExitCode]));
  if LoadStringFromFile(StatusFile, Status) then
    Log('Native install status: ' + Utf8Decode(Status));
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  try
    AcquirePayload;
    ExtractPayload;
    if not InstallVerifiedPayload then
      Result := '安装程序未能完成文件校验和部署。现有安装与用户数据未被删除，请查看安装日志后重试。';
  except
    Result := '安装准备失败：' + GetExceptionMessage;
  end;
end;

function IsSafeSlotChar(Ch: Char): Boolean;
begin
  Result :=
    ((Ch >= 'A') and (Ch <= 'Z')) or
    ((Ch >= 'a') and (Ch <= 'z')) or
    ((Ch >= '0') and (Ch <= '9')) or
    (Ch = '.') or (Ch = '_') or (Ch = '-');
end;

function ExtractCurrentShellId(const Root: String): String;
var
  Raw: AnsiString;
  Content: String;
  Index: Integer;
  Len: Integer;
  Candidate: String;
begin
  Result := '';
  if not LoadStringFromFile(Root + '\current.json', Raw) then
    Exit;
  Content := String(Raw);
  Index := Pos('"shell_id"', Content);
  if Index <= 0 then
    Exit;
  Index := Index + Length('"shell_id"');
  Len := Length(Content);
  while (Index <= Len) and ((Content[Index] = ' ') or (Content[Index] = #9) or (Content[Index] = #13) or (Content[Index] = #10)) do
    Index := Index + 1;
  if (Index > Len) or (Content[Index] <> ':') then
    Exit;
  Index := Index + 1;
  while (Index <= Len) and ((Content[Index] = ' ') or (Content[Index] = #9) or (Content[Index] = #13) or (Content[Index] = #10)) do
    Index := Index + 1;
  if (Index > Len) or (Content[Index] <> '"') then
    Exit;
  Index := Index + 1;
  Candidate := '';
  while (Index <= Len) and (Content[Index] <> '"') do
  begin
    if not IsSafeSlotChar(Content[Index]) then
      Exit;
    Candidate := Candidate + Content[Index];
    if Length(Candidate) > 64 then
      Exit;
    Index := Index + 1;
  end;
  if (Index > Len) or (Content[Index] <> '"') then
    Exit;
  if (Candidate <> '') and (Pos('..', Candidate) = 0) then
    Result := Candidate;
end;

function ResolveInstalledManagerExecutable(const Root: String): String;
var
  ShellId: String;
  Candidate: String;
  FindRec: TFindRec;
begin
  ShellId := ExtractCurrentShellId(Root);
  if ShellId <> '' then
  begin
    Candidate := Root + '\shells\' + ShellId + '\WeChatReBotShell.exe';
    if FileExists(Candidate) then
    begin
      Result := Candidate;
      Exit;
    end;
  end;
#ifdef ShellId
  Candidate := Root + '\shells\{#ShellId}\WeChatReBotShell.exe';
  if FileExists(Candidate) then
  begin
    Result := Candidate;
    Exit;
  end;
#endif
  if FindFirst(Root + '\shells\*', FindRec) then
  begin
    try
      repeat
        if ((FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0) and
          (FindRec.Name <> '.') and (FindRec.Name <> '..') and
          (Pos('.staging-', FindRec.Name) <> 1) then
        begin
          Candidate := Root + '\shells\' + FindRec.Name + '\WeChatReBotShell.exe';
          if FileExists(Candidate) then
          begin
            Result := Candidate;
            Exit;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
  Result := Root + '\manager\WeChatReBot.exe';
end;

function InitializeUninstall: Boolean;
var
  ExitCode: Integer;
  Params: String;
  Executable: String;
  Root: String;
  Status: AnsiString;
  StatusFile: String;
begin
  Root := RemoveBackslashUnlessRoot(ExpandConstant('{app}'));
  StatusFile := ExpandConstant('{tmp}\native-uninstall-status.json');
  Params := 'prepare-native-uninstall --install-root "' + Root +
    '" --status-file "' + StatusFile + '"';
  Executable := ResolveInstalledManagerExecutable(Root);
  ExitCode := -1;
  Log('Native uninstall precheck: ' + Executable + ' ' + Params);
  Result := Exec(
    Executable,
    Params,
    Root,
    SW_HIDE,
    ewWaitUntilTerminated,
    ExitCode);
  Log(Format('Native uninstall precheck launched=%d exit=%d', [Ord(Result), ExitCode]));
  if LoadStringFromFile(StatusFile, Status) then
    Log('Native uninstall precheck status: ' + Utf8Decode(Status));
  Result := Result and (ExitCode = 0);
  if not Result then
    SuppressibleMsgBox('卸载前检查失败，为保护现有数据，已停止卸载。', mbError, MB_OK, IDOK);
end;
#endif
