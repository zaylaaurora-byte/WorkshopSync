; Inno Setup 6 script for WorkshopSync Windows Installer
; Built in CI via: ISCC.exe installer.iss

#define MyAppName "WorkshopSync"
#define MyAppVersion "2.0.1"
#define MyAppPublisher "Off-Script Studios"
#define MyAppURL "https://github.com/zaylaaurora-byte/WorkshopSync"
#define MyAppExeName "WorkshopSync.exe"

[Setup]
AppId={{8F6F8C91-4B27-4E3A-B1B5-4C93B9D7B201}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={localappdata}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=LICENSE
OutputDir=dist
OutputBaseFilename=WorkshopSync-Setup
SetupIconFile=assets\icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=lowest
ChangesAssociations=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "assocsyncpack"; Description: "Open .syncpack modpack files with WorkshopSync"; GroupDescription: "File Associations:"

[Files]
Source: "dist\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "LICENSE"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
Root: HKA; Subkey: "Software\Classes\.syncpack"; ValueType: string; ValueName: ""; ValueData: "WorkshopSync.SyncPack"; Flags: uninsdeletevalue; Tasks: assocsyncpack
Root: HKA; Subkey: "Software\Classes\WorkshopSync.SyncPack"; ValueType: string; ValueName: ""; ValueData: "WorkshopSync Modpack File"; Flags: uninsdeletekey; Tasks: assocsyncpack
Root: HKA; Subkey: "Software\Classes\WorkshopSync.SyncPack\DefaultIcon"; ValueType: string; ValueName: ""; ValueData: "{app}\{#MyAppExeName},0"; Tasks: assocsyncpack
Root: HKA; Subkey: "Software\Classes\WorkshopSync.SyncPack\shell\open\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: assocsyncpack

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent
