; Zynk installer (Inno Setup 6)
; Build with build_exe.bat, or: "C:\...\ISCC.exe" installer.iss

#define AppName "Zynk"
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
#define AppPublisher "Zynk"
#define AppExeName "Zynk.exe"
#define DriverMsi "{app}\_internal\vgamepad\win\vigem\install\x64\ViGEmBusSetup_x64.msi"

#ifndef BuildDir
  #define BuildDir "dist"
#endif

[Setup]
AppId={{B2B090DF-6A56-42B4-9BE6-D30E404A90EA}
AppName={#AppName}
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
VersionInfoProductVersion={#AppVersion}
VersionInfoProductName={#AppName}
VersionInfoDescription=Zynk Setup
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\Zynk
DefaultGroupName=Zynk
DisableProgramGroupPage=yes
OutputDir={#BuildDir}
OutputBaseFilename=Zynk-Setup
SetupIconFile=zynk.ico
UninstallDisplayIcon={app}\{#AppExeName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
CloseApplications=yes
RestartApplications=no
MinVersion=10.0

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Files]
Source: "{#BuildDir}\Zynk\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "README-EXE.txt"; DestDir: "{app}"; DestName: "README.txt"; Flags: ignoreversion

[Icons]
Name: "{group}\Zynk"; Filename: "{app}\{#AppExeName}"; Comment: "Phone gamepad receiver"
Name: "{group}\Zynk (Console / troubleshooting)"; Filename: "{app}\Zynk-Console.exe"; Comment: "Zynk with a console window"
Name: "{group}\Uninstall Zynk"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Zynk"; Filename: "{app}\{#AppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch Zynk"; Flags: nowait postinstall skipifsilent runasoriginaluser

[UninstallRun]
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Zynk Receiver TCP"""; Flags: runhidden; RunOnceId: "RemoveZynkFirewallRuleTCP"
Filename: "netsh.exe"; Parameters: "advfirewall firewall delete rule name=""Zynk Receiver UDP"""; Flags: runhidden; RunOnceId: "RemoveZynkFirewallRuleUDP"

[Code]
function NeedsDriver: Boolean;
begin
  Result := not FileExists(ExpandConstant('{sys}\drivers\ViGEmBus.sys'))
    and FileExists(ExpandConstant('{#DriverMsi}'));
end;

function FirewallRuleExists: Boolean;
var
  ResultCode: Integer;
begin
  Result := Exec('netsh.exe', 'advfirewall firewall show rule name="Zynk Receiver"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode) and (ResultCode = 0);
end;

function NeedsFirewallRule: Boolean;
begin
  Result := not FirewallRuleExists;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    if NeedsDriver then
    begin
      WizardForm.StatusLabel.Caption := 'Installing the virtual controller driver...';
      Exec('msiexec.exe', '/i "' + ExpandConstant('{#DriverMsi}') + '" /qn /norestart',
        '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
    if NeedsFirewallRule then
    begin
      WizardForm.StatusLabel.Caption := 'Adding Windows Firewall rules...';
      Exec('netsh.exe',
        'advfirewall firewall add rule name="Zynk Receiver TCP" dir=in action=allow protocol=TCP localport=8000 profile=Private,Public',
        '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
      Exec('netsh.exe',
        'advfirewall firewall add rule name="Zynk Receiver UDP" dir=in action=allow protocol=UDP profile=Private,Public',
        '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
  end;
end;
