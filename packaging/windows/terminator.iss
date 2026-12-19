#ifndef AppVersion
  #define AppVersion "0.0.0-dev"
#endif
#ifndef NumericVersion
  #define NumericVersion "0.0.0.0"
#endif
#ifndef StagingDir
  #define StagingDir "..\..\build\windows\staging"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif

[Setup]
AppId={{8D6B4F2B-6B2C-4E12-9F8A-2E7B7F2D9C41}
AppName=Terminator
AppVersion={#AppVersion}
AppVerName=Terminator {#AppVersion}
AppPublisher=Feuerwehr Karlshuld
DefaultDirName={autopf}\Terminator
DefaultGroupName=Terminator
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=terminator-{#AppVersion}-windows-amd64-setup
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
VersionInfoVersion={#NumericVersion}
UninstallDisplayIcon={app}\TerminatorService.exe

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
Source: "{#StagingDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Open Terminator Web UI"; Filename: "http://localhost:{code:GetPort}"
Name: "{group}\Open Terminator Data Folder"; Filename: "{code:GetDataDir}"
Name: "{group}\Open Terminator Service Logs"; Filename: "{code:GetDataDir}\logs"
Name: "{group}\Uninstall Terminator"; Filename: "{uninstallexe}"

[UninstallRun]
Filename: "{app}\TerminatorService.exe"; Parameters: "stop"; Flags: runhidden waituntilterminated; RunOnceId: "StopTerminatorService"
Filename: "{app}\TerminatorService.exe"; Parameters: "uninstall"; Flags: runhidden waituntilterminated; RunOnceId: "UninstallTerminatorService"

[UninstallDelete]
Type: files; Name: "{app}\TerminatorService.xml"
Type: files; Name: "{app}\TerminatorService.exe.config"

[Code]
var
  DataDirPage: TInputDirWizardPage;
  AdminPage: TInputQueryWizardPage;
  ProxyPage: TInputQueryWizardPage;
  HttpsProxyCheckBox: TNewCheckBox;

function GetDataDir(Param: string): string;
begin
  if DataDirPage <> nil then
    Result := RemoveBackslashUnlessRoot(Trim(DataDirPage.Values[0]))
  else
    Result := ExpandConstant('{commonappdata}\Terminator\data');
end;

function GetPort(Param: string): string;
begin
  if ProxyPage <> nil then
    Result := Trim(ProxyPage.Values[1])
  else
    Result := '8000';
  if Result = '' then
    Result := '8000';
end;

function EnvExistsInDataDir(): Boolean;
begin
  Result := FileExists(AddBackslash(GetDataDir('')) + '.env');
end;

function JsonEscape(const S: string): string;
var
  I: Integer;
  C: Char;
begin
  Result := '';
  for I := 1 to Length(S) do
  begin
    C := S[I];
    if C = '\' then
      Result := Result + '\\'
    else if C = '"' then
      Result := Result + '\"'
    else if C = Chr(8) then
      Result := Result + '\b'
    else if C = Chr(9) then
      Result := Result + '\t'
    else if C = Chr(10) then
      Result := Result + '\n'
    else if C = Chr(13) then
      Result := Result + '\r'
    else
      Result := Result + C;
  end;
end;

function XmlEscape(const S: string): string;
begin
  Result := S;
  StringChangeEx(Result, '&', '&amp;', True);
  StringChangeEx(Result, '<', '&lt;', True);
  StringChangeEx(Result, '>', '&gt;', True);
  StringChangeEx(Result, '"', '&quot;', True);
  StringChangeEx(Result, '''', '&apos;', True);
end;

procedure InitializeWizard();
var
  DefaultDataDir: string;
  DefaultPublicHost: string;
  DefaultPort: string;
  DefaultAdminUser: string;
  DefaultAdminPass: string;
  DefaultGcalUrl: string;
begin
  DefaultDataDir := ExpandConstant('{param:DATA_DIR|{commonappdata}\Terminator\data}');
  DefaultPublicHost := ExpandConstant('{param:PUBLIC_HOST|terminator.example.org}');
  DefaultPort := ExpandConstant('{param:PORT|8000}');
  DefaultAdminUser := ExpandConstant('{param:ADMIN_USERNAME|terminator}');
  DefaultAdminPass := ExpandConstant('{param:ADMIN_PASSWORD|}');
  DefaultGcalUrl := ExpandConstant('{param:GCAL_ICS_URL|https://calendar.google.com/calendar/ical/l0ccpfng7c3bp0p4tfamibntns%40group.calendar.google.com/public/basic.ics}');

  DataDirPage := CreateInputDirPage(
    wpSelectDir,
    'Select Data Directory',
    'Where should Terminator store its database, media files, logs, and .env configuration?',
    'Select the folder for persistent application data. This folder is preserved across upgrades and uninstalls.',
    False,
    ''
  );
  DataDirPage.Add('');
  DataDirPage.Values[0] := DefaultDataDir;

  AdminPage := CreateInputQueryPage(
    DataDirPage.ID,
    'Administrator Account',
    'Create the initial Terminator web login account.',
    'Enter the administrator username and password. (Skipped automatically if .env already exists in the selected Data Directory.)'
  );
  AdminPage.Add('Admin username:', False);
  AdminPage.Add('Admin password:', True);
  AdminPage.Add('Confirm password:', True);
  AdminPage.Values[0] := DefaultAdminUser;
  AdminPage.Values[1] := DefaultAdminPass;
  AdminPage.Values[2] := DefaultAdminPass;

  ProxyPage := CreateInputQueryPage(
    AdminPage.ID,
    'Reverse Proxy & Calendar Configuration',
    'Configure public hostname, local upstream port, and Google Calendar feed.',
    'Terminator binds to 127.0.0.1 for same-host reverse proxy publishing (e.g. BunkerWeb).'
  );
  ProxyPage.Add('Public domain / hostname (for ALLOWED_HOSTS & CSRF):', False);
  ProxyPage.Add('Local HTTP port on 127.0.0.1:', False);
  ProxyPage.Add('Google Calendar .ics URL:', False);
  ProxyPage.Values[0] := DefaultPublicHost;
  ProxyPage.Values[1] := DefaultPort;
  ProxyPage.Values[2] := DefaultGcalUrl;

  HttpsProxyCheckBox := TNewCheckBox.Create(ProxyPage);
  HttpsProxyCheckBox.Parent := ProxyPage.Surface;
  HttpsProxyCheckBox.Left := 0;
  HttpsProxyCheckBox.Top := ProxyPage.Edits[2].Top + ProxyPage.Edits[2].Height + ScaleY(12);
  HttpsProxyCheckBox.Width := ProxyPage.SurfaceWidth;
  HttpsProxyCheckBox.Caption := 'Published via HTTPS reverse proxy (sets USE_HTTPS_COOKIES=true & TRUST_PROXY_SSL_HEADER=true)';
  HttpsProxyCheckBox.Checked := True;
end;

function ShouldSkipPage(PageID: Integer): Boolean;
begin
  Result := False;
  if ((PageID = AdminPage.ID) or (PageID = ProxyPage.ID)) and EnvExistsInDataDir() then
    Result := True;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  PortNum: Integer;
begin
  Result := True;

  if CurPageID = DataDirPage.ID then
  begin
    if Trim(DataDirPage.Values[0]) = '' then
    begin
      MsgBox('Please select a valid Data Directory.', mbError, MB_OK);
      Result := False;
    end;
  end
  else if CurPageID = AdminPage.ID then
  begin
    if Trim(AdminPage.Values[0]) = '' then
    begin
      MsgBox('Admin username is required.', mbError, MB_OK);
      Result := False;
    end
    else if AdminPage.Values[1] = '' then
    begin
      MsgBox('Admin password is required.', mbError, MB_OK);
      Result := False;
    end
    else if AdminPage.Values[1] <> AdminPage.Values[2] then
    begin
      MsgBox('Admin password and confirmation do not match.', mbError, MB_OK);
      Result := False;
    end;
  end
  else if CurPageID = ProxyPage.ID then
  begin
    PortNum := StrToIntDef(Trim(ProxyPage.Values[1]), -1);
    if Trim(ProxyPage.Values[0]) = '' then
    begin
      MsgBox('Public domain / hostname is required.', mbError, MB_OK);
      Result := False;
    end
    else if (PortNum < 1) or (PortNum > 65535) then
    begin
      MsgBox('Please enter a valid TCP port between 1 and 65535.', mbError, MB_OK);
      Result := False;
    end
    else if Trim(ProxyPage.Values[2]) = '' then
    begin
      MsgBox('Google Calendar .ics URL is required.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

procedure WriteServiceXml();
var
  TemplatePath, OutputPath, XmlContent: string;
  XmlAnsi: AnsiString;
begin
  TemplatePath := ExpandConstant('{app}\TerminatorService.xml.template');
  OutputPath := ExpandConstant('{app}\TerminatorService.xml');
  if LoadStringFromFile(TemplatePath, XmlAnsi) then
  begin
    XmlContent := string(XmlAnsi);
    StringChangeEx(XmlContent, '{{APP_DIR}}', XmlEscape(ExpandConstant('{app}')), True);
    StringChangeEx(XmlContent, '{{DATA_DIR}}', XmlEscape(GetDataDir('')), True);
    if not SaveStringToFile(OutputPath, AnsiString(XmlContent), False) then
      RaiseException('Failed to write TerminatorService.xml');
  end
  else
    RaiseException('Missing TerminatorService.xml.template');
end;

procedure InitializeEnvAndDatabase();
var
  ConfigPath, JsonPayload, PythonExe, Params, BehindHttps: string;
  ResultCode: Integer;
begin
  if EnvExistsInDataDir() then
    Exit;

  if HttpsProxyCheckBox.Checked then
    BehindHttps := 'true'
  else
    BehindHttps := 'false';

  JsonPayload :=
    '{' +
    '"admin_username":"' + JsonEscape(Trim(AdminPage.Values[0])) + '",' +
    '"admin_password":"' + JsonEscape(AdminPage.Values[1]) + '",' +
    '"public_host":"' + JsonEscape(Trim(ProxyPage.Values[0])) + '",' +
    '"port":' + GetPort('') + ',' +
    '"bind_host":"127.0.0.1",' +
    '"behind_https_proxy":' + BehindHttps + ',' +
    '"gcal_ics_url":"' + JsonEscape(Trim(ProxyPage.Values[2])) + '"' +
    '}';

  ConfigPath := ExpandConstant('{tmp}\terminator-init.json');
  if not SaveStringToFile(ConfigPath, AnsiString(JsonPayload), False) then
    RaiseException('Failed to write temporary configuration file.');

  PythonExe := ExpandConstant('{app}\python\python.exe');
  Params := '-I -m terminator_project.windows_service --init-env --data-dir "' + GetDataDir('') + '" --config-file "' + ConfigPath + '"';
  if not Exec(PythonExe, Params, ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
    RaiseException('Failed to execute Python environment initializer.');
  if ResultCode <> 0 then
    RaiseException('Environment initialization failed with exit code ' + IntToStr(ResultCode) + '.');
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  ServiceExe: string;
  ResultCode: Integer;
begin
  ServiceExe := ExpandConstant('{app}\TerminatorService.exe');

  if CurStep = ssInstall then
  begin
    if FileExists(ServiceExe) then
    begin
      Exec(ServiceExe, 'stop', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
      Exec(ServiceExe, 'uninstall', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);
    end;
  end
  else if CurStep = ssPostInstall then
  begin
    ForceDirectories(GetDataDir(''));
    ForceDirectories(AddBackslash(GetDataDir('')) + 'media');
    ForceDirectories(AddBackslash(GetDataDir('')) + 'logs');

    InitializeEnvAndDatabase();
    WriteServiceXml();

    Exec(ServiceExe, 'uninstall', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode);

    if not Exec(ServiceExe, 'install', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
      RaiseException('Failed to install TerminatorService.');
    if ResultCode <> 0 then
      RaiseException('TerminatorService install failed with exit code ' + IntToStr(ResultCode) + '.');

    if not Exec(ServiceExe, 'start', ExpandConstant('{app}'), SW_HIDE, ewWaitUntilTerminated, ResultCode) then
      RaiseException('Failed to start TerminatorService.');
    if ResultCode <> 0 then
      RaiseException('TerminatorService start failed with exit code ' + IntToStr(ResultCode) + '.');
  end;
end;
