"""Windows opens Naota like an app, the counterpart of the macOS launcher set.

    python tests/run.py windows_launcher

CI runs on Linux and cannot execute .bat or .ps1, so this is a static check. It guards the rules
whose breakage changes real behaviour and leaves cosmetic wording alone.

The rule that matters most: NAOTA.bat must probe /health before it calls start-naota.vbs, because
that script always kills the running instance before starting a new one. Without the probe, a
second double-click (just to bring the window back) restarts the server and wipes every
background job in flight. It looks fine the moment you click, so nobody suspects it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import sys

failed_labels = []


def expect(label, passed, shown=''):
    suffix = f'  [{shown}]' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


launcher_path = ROOT / 'NAOTA.bat'
autostart_bat_path = ROOT / 'naota-autostart.bat'
autostart_ps1_path = ROOT / 'naota-autostart.ps1'

expect('NAOTA.bat sits at the repo root (the Windows twin of NAOTA.app)', launcher_path.exists())
expect(
    'naota-autostart.bat and naota-autostart.ps1 both exist',
    autostart_bat_path.exists() and autostart_ps1_path.exists(),
)

launcher = launcher_path.read_text(encoding='utf-8')
autostart_ps1 = autostart_ps1_path.read_text(encoding='utf-8')
autostart_bat = autostart_bat_path.read_text(encoding='utf-8')

# The launcher script.
health_probe_at = launcher.find('/health')
# Look for the actual call line, not a comment that merely names the script.
vbs_call_at = launcher.find('wscript //nologo start-naota.vbs')
expect(
    'CANARY: /health is probed before start-naota.vbs runs (the vbs kills the old instance, '
    'so skipping the probe lets a second double-click kill running background work)',
    0 < health_probe_at < vbs_call_at,
)
expect('the port comes from NAOTA_PORT instead of a fixed number', 'NAOTA_PORT' in launcher)
expect('it opens an app window (--app=) rather than a plain tab', '--app=' in launcher)
expect(
    'with neither Edge nor Chrome it falls back to the default browser',
    'start "" %URL%' in launcher,
)
expect('older Windows without curl can still open it', 'where curl' in launcher)
expect(
    'the wait for the server is bounded, never an endless spin',
    'gtr 45' in launcher or 'gtr 40' in launcher,
)
expect(
    'it first does cd /d into its own folder (the inherited working directory is not trusted, '
    'as start-naota.vbs learned)',
    'cd /d "%~dp0"' in launcher,
)

# Autostart. It writes the very entry the dashboard toggle uses (HKCU Run "Naota") and no longer
# a Startup-folder shortcut: with both in place, two Naota copies fight over port 7777 at login.
expect(
    'autostart uses HKCU Run (no admin needed) under the dashboard entry name',
    'CurrentVersion\\Run' in autostart_ps1 and '$Name = "Naota"' in autostart_ps1,
)
expect(
    'the command runs wscript with start-naota.vbs /open (start in background, open dashboard)',
    'wscript.exe //nologo' in autostart_ps1
    and 'start-naota.vbs' in autostart_ps1
    and '`" /open"' in autostart_ps1,
)
expect(
    'install, uninstall and status are all offered',
    all(action in autostart_ps1 for action in ('install', 'uninstall', 'status')),
)
expect(
    'uninstall removes the Run entry and cleans up the old-style shortcut',
    'Remove-ItemProperty -Path $RunKey -Name $Name' in autostart_ps1
    and 'Remove-Item $Lnk' in autostart_ps1,
)
expect(
    'the .bat wrapper runs the ps1 with ExecutionPolicy Bypass (users block ps1 by default)',
    'ExecutionPolicy Bypass' in autostart_bat,
)

# Both READMEs point people at the launcher.
for language, readme_path in (
    ('vi', ROOT / 'docs' / 'i18n' / 'vi' / 'README.md'),
    ('en', ROOT / 'README.en.md'),
):
    readme = readme_path.read_text(encoding='utf-8')
    expect(
        f'the {language} README mentions NAOTA.bat',
        'NAOTA.bat' in readme and 'naota-autostart.bat' in readme,
    )

# The repo bans the em dash (text to speech trips over it).
EM_DASH = chr(0x2014)
for name, text in (
    ('NAOTA.bat', launcher),
    ('naota-autostart.ps1', autostart_ps1),
    ('naota-autostart.bat', autostart_bat),
):
    expect(f'{name} contains no em dash', EM_DASH not in text)

print()
if failed_labels:
    print(f'{len(failed_labels)} test HỎNG: ' + ', '.join(failed_labels))
    sys.exit(1)
print('Tất cả test windows_launcher đã qua.')
