; KA Lite Windows installer (maintenance fork)
; Build with: wine inno-compiler/ISCC.exe KALiteSetup.iss
; Requires app\python (see build-windows-installer.sh).

#define MyAppName "KA Lite"
#define MyAppVersion "0.17.5-working.2"
#define MyAppPublisher "KA Lite Maintenance Fork"
#define MyAppURL "https://github.com/mesangbedo-source/ka-lite"
#define MyAppExeName "Start KA Lite.bat"

#ifndef MyCompression
  #define MyCompression "lzma"
#endif
#ifndef MyOutputBaseFilename
  #define MyOutputBaseFilename "KALiteSetup-" + MyAppVersion
#endif

[Setup]
AppId=KA Lite Maintenance Fork
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={pf}\KA Lite
DefaultGroupName=KA Lite
AllowNoIcons=yes
LicenseFile=..\LICENSE
OutputDir=..\dist
OutputBaseFilename={#MyOutputBaseFilename}
SetupIconFile=logo48.ico
UninstallDisplayIcon={app}\ka-lite.ico
Compression={#MyCompression}
SolidCompression=yes
PrivilegesRequired=admin
ChangesEnvironment=yes
MinVersion=6.1
DisableDirPage=auto

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "app\python\*"; DestDir: "{app}\python"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "app\ka-lite-content\*"; DestDir: "{app}\ka-lite-content"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "app\*.bat"; DestDir: "{app}"; Flags: ignoreversion
Source: "app\*.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "app\README.txt"; DestDir: "{app}"; Flags: ignoreversion isreadme
Source: "logo48.ico"; DestDir: "{app}"; DestName: "ka-lite.ico"
Source: "..\LICENSE"; DestDir: "{app}"; DestName: "LICENSE.txt"

[Icons]
Name: "{group}\Start KA Lite"; Filename: "{app}\Start KA Lite.bat"; WorkingDir: "{app}"; IconFilename: "{app}\ka-lite.ico"
Name: "{group}\Open KA Lite in browser"; Filename: "http://127.0.0.1:8008/"
Name: "{group}\{cm:UninstallProgram,KA Lite}"; Filename: "{uninstallexe}"
Name: "{commondesktop}\KA Lite"; Filename: "{app}\Start KA Lite.bat"; WorkingDir: "{app}"; IconFilename: "{app}\ka-lite.ico"; Tasks: desktopicon

[Registry]
Root: HKLM; Subkey: "SYSTEM\CurrentControlSet\Control\Session Manager\Environment"; ValueType: string; ValueName: "KALITE_PYTHON"; ValueData: "{app}\python\python.exe"; Flags: uninsdeletevalue
Root: HKLM; Subkey: "SYSTEM\CurrentControlSet\Control\Session Manager\Environment"; ValueType: string; ValueName: "KALITE_SCRIPT_DIR"; ValueData: "{app}\python\Scripts"; Flags: uninsdeletevalue

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Start KA Lite now"; Flags: postinstall shellexec nowait skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}\python"
Type: filesandordirs; Name: "{app}\*"
