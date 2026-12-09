; Inno Setup script for Watch Skill Windows Installer
#ifndef MyAppVersion
#define MyAppVersion "2.0.0"
#endif

[Setup]
AppId={{B1884C62-97DE-4B22-8302-3D79DC7BD6F2}}
AppName=Watch Skill
AppVersion={#MyAppVersion}
AppPublisher=CodeVCN
AppPublisherURL=https://github.com/codevcn/watch-skill
AppSupportURL=https://github.com/codevcn/watch-skill/issues
AppUpdatesURL=https://github.com/codevcn/watch-skill/releases
DefaultDirName={localappdata}\Programs\watch-skill
DisableDirPage=no
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=watch-skill-installer
Compression=lzma2/max
SolidCompression=yes
ChangesEnvironment=yes
Uninstallable=yes
UninstallDisplayName=Watch Skill
UninstallDisplayIcon={app}\watch-skill.exe
SetupIconFile=watch-skill.ico
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
WizardStyle=modern

[InstallDelete]
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "..\..\dist\watch-skill\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "..\..\skills\watch\SKILL.md"; DestName: "watch-SKILL.md"; Flags: dontcopy

#include "common.iss"

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
var
  TempWatchSkill, GeminiSkillBase, ClaudeSkillBase: string;
  ResultCode: Integer;
begin
  if CurStep = ssPostInstall then
  begin
    // Add application directory to HKCU Path
    AddPathEntry(ExpandConstant('{app}'));

    // Extract consolidated watch skill file to temporary directory
    ExtractTemporaryFile('watch-SKILL.md');
    TempWatchSkill := ExpandConstant('{tmp}\watch-SKILL.md');

    // Safe deploy watch skill to Gemini and Claude skills (respects unmanaged pre-existing skills)
    // and clean up any legacy managed v1.x skills (watch-video-extra/cli, watching-videos, the-loop)
    GeminiSkillBase := ExpandConstant('{%USERPROFILE}\.gemini\config\skills');
    ClaudeSkillBase := ExpandConstant('{%USERPROFILE}\.claude\skills');
    SafeDeploySkill(TempWatchSkill, AddBackslash(GeminiSkillBase) + 'watch');
    SafeDeploySkill(TempWatchSkill, AddBackslash(ClaudeSkillBase) + 'watch');
    RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watch-video-extra');
    RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watch-video-cli');
    RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'watching-videos');
    RemoveManagedSkill(AddBackslash(GeminiSkillBase) + 'the-loop');
    RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watch-video-extra');
    RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watch-video-cli');
    RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'watching-videos');
    RemoveManagedSkill(AddBackslash(ClaudeSkillBase) + 'the-loop');

    // Register MCP server (`watch-skill serve`) with detected agents safely
    try
      Exec(ExpandConstant('{app}\watch-skill.exe'), 'setup --yes', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
    except
    end;

    // Ensure FFmpeg is present (winget fallback)
    EnsureFFmpeg();
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  GeminiSkillBase, ClaudeSkillBase: string;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    // Remove application directory from HKCU Path
    RemovePathEntry(ExpandConstant('{app}'));

    // Remove managed skills cleanly only if ownership marker exists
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
  end;
end;
