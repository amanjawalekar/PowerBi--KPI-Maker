; Inno Setup 6 Script for PowerBI KPI Maker (Commercial Installer)
; Compile with: "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" installer\PowerBI_KPI_Maker.iss

#define MyAppName "PowerBI KPI Maker"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "PowerBI KPI Maker"
#define MyAppExeName "PowerBI KPI Maker.exe"

[Setup]
AppId={{8D6E7B42-3A5F-4D1C-9E2B-7F4A1C8D5E90}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
AllowNoIcons=yes
LicenseFile=..\docs_commercial\EULA.txt
SetupIconFile=..\assets\app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
OutputDir=..\dist_installer
OutputBaseFilename=PowerBI-KPI-Maker-Setup-{#MyAppVersion}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: checkedonce

[Files]
Source: "..\dist\PowerBI KPI Maker\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\docs_commercial\EULA.txt"; DestDir: "{app}\docs"; Flags: ignoreversion
Source: "..\docs_commercial\QUICK_START_GUIDE.html"; DestDir: "{app}\docs"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Quick-Start Guide"; Filename: "{app}\docs\QUICK_START_GUIDE.html"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
