; Inno Setup script for Standalone Watch Skill Uninstaller
#ifndef MyAppVersion
#define MyAppVersion "2.0.0"
#endif

[Setup]
AppId={{B1884C62-97DE-4B22-8302-3D79DC7BD6F2}}-uninstaller
AppName=Watch Skill Uninstaller
AppVersion={#MyAppVersion}
AppPublisher=CodeVCN
AppPublisherURL=https://github.com/codevcn/watch-skill
DefaultDirName={tmp}\watch-skill-cleanup
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=watch-skill-uninstaller
Compression=lzma2/max
SolidCompression=yes
Uninstallable=no
CreateUninstallRegKey=no
UpdateUninstallLogAppName=no
SetupIconFile=watch-skill.ico
WizardStyle=modern

#include "common.iss"

[Code]
function InitializeSetup(): Boolean;
var
  RegKey, UninstStr, AppDir, InternalDir, GeminiSkillBase, ClaudeSkillBase: string;
  ResultCode: Integer;
begin
  RegKey := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\' + WATCHSKILL_APP_ID + '_is1';

  // Resolve installed directory from uninstall registry key before removing it
  if not RegQueryStringValue(HKCU, RegKey, 'InstallLocation', AppDir) then
    AppDir := '';
  AppDir := NormalizePath(AppDir);
  if AppDir = '' then
    AppDir := ExpandConstant('{localappdata}\Programs\watch-skill');

  // 1. Try to invoke the standard uninstaller silently if present
  if RegQueryStringValue(HKCU, RegKey, 'QuietUninstallString', UninstStr) then
  begin
    Exec('cmd.exe', '/c ' + UninstStr, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end
  else if RegQueryStringValue(HKCU, RegKey, 'UninstallString', UninstStr) then
  begin
    Exec('cmd.exe', '/c ' + UninstStr + ' /SILENT /NORESTART', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;

  // 2. Residual cleanup (idempotent, safe fallback)
  RemovePathEntry(AppDir);

  GeminiSkillBase := ExpandConstant('{%USERPROFILE}\.gemini\config\skills');
  ClaudeSkillBase := ExpandConstant('{%USERPROFILE}\.claude\skills');
  RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watch');
  RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watch-video-extra');
  RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watch-video-cli');
  RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watching-videos');
  RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'the-loop');
  RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watch');
  RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watch-video-extra');
  RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watch-video-cli');
  RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watching-videos');
  RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'the-loop');

  // Thoroughly remove PyInstaller onedir _internal runtime before deleting AppDir
  InternalDir := AddBackslash(AppDir) + '_internal';
  if DirExists(InternalDir) then
  begin
    DelTree(InternalDir, True, True, True);
  end;

  // Clean remaining files in AppDir if standard uninstaller missed them
  if DirExists(AppDir) then
  begin
    DeleteFile(AddBackslash(AppDir) + 'watch-skill.exe');
    DeleteFile(AddBackslash(AppDir) + 'unins000.exe');
    DeleteFile(AddBackslash(AppDir) + 'unins000.dat');
    RemoveDir(AppDir);
  end;

  // Clean residual registry key
  RegDeleteKeyIncludingSubkeys(HKCU, RegKey);

  // Broadcast environment variable refresh
  BroadcastEnvironmentChange();

  if not WizardSilent then
  begin
    MsgBox('Watch Skill has been successfully uninstalled from your system.', mbInformation, MB_OK);
  end;

  // Return False to exit without displaying unnecessary setup wizard pages
  Result := False;
end;
