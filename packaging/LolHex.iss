; 海克斯大乱斗助手安装包。先运行 packaging/build.ps1（它会调用本脚本）。
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef InstallerId
  #define InstallerId "{{1107079E-6C48-46FD-938D-04B1C3EA9A72}"
#endif
#ifndef PayloadDir
  #define PayloadDir "..\build\dist\AramHex"
#endif

[Setup]
AppId={#InstallerId}
AppName=AramHex 海克斯大乱斗助手
AppVersion={#AppVersion}
AppPublisher=czgreat
AppPublisherURL=https://github.com/czgreat/aramhex
AppSupportURL=https://github.com/czgreat/aramhex/issues
AppUpdatesURL=https://github.com/czgreat/aramhex/releases
DefaultDirName={localappdata}\Programs\AramHex
DefaultGroupName=海克斯大乱斗助手
AllowNoIcons=yes
; 装到用户目录，不需要管理员权限；始终"只为当前用户安装"（卸载信息写在 HKCU），在线更新才能改「应用」列表里的版本号
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=force
OutputDir=..\build\installer
OutputBaseFilename=AramHex-Setup-{#AppVersion}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayName=海克斯大乱斗助手
UninstallDisplayIcon={app}\AramHex.exe
SetupIconFile=lolhex.ico
LicenseFile=..\LICENSE

[Languages]
Name: "chs"; MessagesFile: "ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; 升级时先清掉旧的程序文件（onedir 目录合并安装，否则旧版本多出来的文件会留下）
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{group}\海克斯大乱斗助手"; Filename: "{app}\AramHex.exe"
Name: "{group}\卸载海克斯大乱斗助手"; Filename: "{uninstallexe}"
Name: "{userdesktop}\海克斯大乱斗助手"; Filename: "{app}\AramHex.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\AramHex.exe"; Description: "立即启动"; Flags: nowait postinstall skipifsilent
; 助手里点「立即更新」走的是 /SILENT：装完自动重新打开
Filename: "{app}\AramHex.exe"; Flags: nowait; Check: LaunchAfterSilentInstall

[UninstallRun]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; WorkingDir: "{app}"; Parameters: "-NoProfile -NonInteractive -Command ""$target = [IO.Path]::Combine([Environment]::CurrentDirectory, 'AramHex.exe'); Get-Process -Name AramHex -ErrorAction SilentlyContinue | Where-Object {{ $_.Path -eq $target } | Stop-Process -Force -ErrorAction SilentlyContinue"""; Flags: runhidden; RunOnceId: "KillAramHex"

[Code]
function LaunchAfterSilentInstall: Boolean;
begin
  Result := WizardSilent and (ExpandConstant('{param:NOAUTOSTART|0}') <> '1');
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    { Only a completed full installation can retire an incomplete rollback. }
    DeleteFile(ExpandConstant('{app}\update-rollback-incomplete.txt'));
    DeleteFile(ExpandConstant('{app}\update-failed.txt'));
    DelTree(ExpandConstant('{app}\_update_old'), True, True, True);
    DelTree(ExpandConstant('{app}\_update_new'), True, True, True);
  end;
end;

function RunCommandMatchesExe(const Cmd, ExePath: String): Boolean;
var
  S, Target, Prefix: String;
  P: Integer;
begin
  Result := False;
  S := Trim(Cmd);
  if S = '' then
    Exit;
  if S[1] = '"' then
  begin
    Delete(S, 1, 1);
    P := Pos('"', S);
    if P > 0 then
      Target := Trim(Copy(S, 1, P - 1))
    else
      Target := Trim(S);
    Result := CompareText(Target, ExePath) = 0;
  end
  else
  begin
    if CompareText(S, ExePath) = 0 then
      Result := True
    else if Length(S) > Length(ExePath) then
    begin
      Prefix := Copy(S, 1, Length(ExePath));
      Result := (CompareText(Prefix, ExePath) = 0) and
                ((S[Length(ExePath) + 1] = ' ') or (S[Length(ExePath) + 1] = #9));
    end;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  RunKey, RunVal, InstalledExe: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    RunKey := 'Software\Microsoft\Windows\CurrentVersion\Run';
    if RegQueryStringValue(HKEY_CURRENT_USER, RunKey, 'AramHex', RunVal) then
    begin
      InstalledExe := ExpandConstant('{app}\AramHex.exe');
      if RunCommandMatchesExe(RunVal, InstalledExe) then
        RegDeleteValue(HKEY_CURRENT_USER, RunKey, 'AramHex');
    end;
  end;
end;
