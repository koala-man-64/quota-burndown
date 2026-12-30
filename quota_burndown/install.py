"""Wire the tool into Claude Code, Windows Task Scheduler, and Codex. Dry-run unless apply=True."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .config import TASK_NAME, claude_home, codex_home, project_root
from .util import atomic_write_text, read_json

STATUSLINE_REFRESH_S = 60
SERVICE_TASK_NAME = "QuotaBurndownService"


def launcher_path() -> Path:
    return project_root() / "quota-burndown.py"


def python_launcher() -> str:
    """`py` on Windows when available (matches how Claude Code hooks are usually written), else this interpreter."""
    if os.name == "nt":
        return "py"
    return sys.executable


def statusline_command() -> str:
    return f'{python_launcher()} "{launcher_path()}" statusline'


def task_command() -> str:
    exe = Path(sys.executable)
    windowless = exe.with_name("pythonw.exe")
    interpreter = windowless if windowless.exists() else exe
    return f'"{interpreter}" "{launcher_path()}" collect --render --quiet'


def _backup(path: Path) -> Path:
    stamp = time.strftime("%Y%m%dT%H%M%S")
    backup_dir = path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / f"{path.name}.{stamp}.quota-burndown.bak"
    target.write_bytes(path.read_bytes())
    return target


def install_statusline(settings_path: Path | None = None, apply: bool = False, force: bool = False) -> str:
    settings_path = settings_path or claude_home() / "settings.json"
    data = read_json(settings_path, None)
    if data is None and settings_path.exists():
        return f"skip: {settings_path} is not valid JSON"
    data = data if isinstance(data, dict) else {}
    desired = {"type": "command", "command": statusline_command(), "refreshInterval": STATUSLINE_REFRESH_S}
    existing = data.get("statusLine")
    if existing == desired:
        return f"statusLine already installed in {settings_path}"
    if existing and "quota-burndown" not in json.dumps(existing) and not force:
        return f"skip: a different statusLine is configured in {settings_path} ({json.dumps(existing)}); use --force to replace it"
    if not apply:
        return f"would set statusLine in {settings_path}: {json.dumps(desired)}"
    backup = _backup(settings_path) if settings_path.exists() else None
    data["statusLine"] = desired
    atomic_write_text(settings_path, json.dumps(data, indent=2) + "\n")
    return f"statusLine set in {settings_path}" + (f" (backup: {backup})" if backup else "")


def uninstall_statusline(settings_path: Path | None = None, apply: bool = False) -> str:
    settings_path = settings_path or claude_home() / "settings.json"
    data = read_json(settings_path, None)
    if not isinstance(data, dict) or "statusLine" not in data:
        return "statusLine not installed"
    if "quota-burndown" not in json.dumps(data["statusLine"]):
        return "skip: statusLine belongs to something else"
    if not apply:
        return f"would remove statusLine from {settings_path}"
    backup = _backup(settings_path)
    del data["statusLine"]
    atomic_write_text(settings_path, json.dumps(data, indent=2) + "\n")
    return f"statusLine removed from {settings_path} (backup: {backup})"


def task_settings_command() -> list[str]:
    """schtasks creates tasks that refuse to start on battery and stop when unplugged, which on
    a laptop silently halts collection for hours. This applies laptop-friendly settings: run on
    battery, catch up one missed run after sleep, never overlap, give up after 10 minutes."""
    script = (
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 10); "
        f"Set-ScheduledTask -TaskName '{TASK_NAME}' -Settings $s | Out-Null"
    )
    return ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]


def install_task(apply: bool = False, every_min: int = 5) -> str:
    if os.name != "nt":
        return f"skip: scheduled task is Windows-only; add a cron entry such as: */{every_min} * * * * {task_command()}"
    cmd = ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(every_min), "/TN", TASK_NAME, "/TR", task_command()]
    if not apply:
        return "would run: " + subprocess.list2cmdline(cmd) + "\nthen apply settings: " + subprocess.list2cmdline(task_settings_command())
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return f"schtasks failed ({result.returncode}): {(result.stderr or result.stdout).strip()}"
    settings = subprocess.run(task_settings_command(), capture_output=True, text=True)
    if settings.returncode != 0:
        return f"scheduled task {TASK_NAME} created, but its settings could not be applied ({settings.returncode}): {(settings.stderr or settings.stdout).strip()}"
    return f"scheduled task {TASK_NAME} runs every {every_min} min, on battery too: {task_command()}"


def uninstall_task(apply: bool = False, name: str = TASK_NAME) -> str:
    if os.name != "nt":
        return "skip: scheduled task is Windows-only"
    cmd = ["schtasks", "/Delete", "/F", "/TN", name]
    if not apply:
        return "would run: " + subprocess.list2cmdline(cmd)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        return f"schtasks failed ({result.returncode}): {(result.stderr or result.stdout).strip()}"
    return f"scheduled task {name} removed"


def uninstall_service(apply: bool = False) -> str:
    startup = startup_shortcut()
    removed = []
    if startup.exists():
        if not apply:
            removed.append(f"would remove user startup shortcut {startup}; stop the running service separately")
        else:
            startup.unlink()
            removed.append(f"removed user startup shortcut {startup}; running process remains until stopped or sign-out")
    if os.name == "nt":
        check = subprocess.run(["schtasks", "/Query", "/TN", SERVICE_TASK_NAME], capture_output=True, text=True)
        if check.returncode == 0:
            if not apply:
                removed.append(f"would remove scheduled task {SERVICE_TASK_NAME}")
            else:
                subprocess.run(["schtasks", "/End", "/TN", SERVICE_TASK_NAME], capture_output=True, text=True)
                res = uninstall_task(apply=True, name=SERVICE_TASK_NAME)
                removed.append(res)
    return "; ".join(removed) if removed else "service not installed"


def startup_shortcut() -> Path:
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    return roaming / "Microsoft/Windows/Start Menu/Programs/Startup" / (SERVICE_TASK_NAME + ".lnk")


def _clean_legacy_task() -> str:
    if os.name != "nt":
        return ""
    script = (
        f"if (Get-ScheduledTask -TaskName '{TASK_NAME}' -ErrorAction SilentlyContinue) {{ "
        f"  Unregister-ScheduledTask -TaskName '{TASK_NAME}' -Confirm:$false "
        f"}}"
    )
    res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                         capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if res.returncode != 0:
        return f" (warning: failed to remove legacy task {TASK_NAME}: {(res.stderr or res.stdout).strip()})"
    return ""


def _install_startup(interpreter: Path, arguments: str) -> str:
    """Normal per-user autostart when task registration requires administrator rights."""
    shortcut = startup_shortcut()
    shortcut.parent.mkdir(parents=True, exist_ok=True)
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    script = (
        "$ErrorActionPreference='Stop'; $shell=New-Object -ComObject WScript.Shell; "
        f"$link=$shell.CreateShortcut({quote(shortcut)}); "
        f"$link.TargetPath={quote(interpreter)}; $link.Arguments={quote(arguments)}; "
        f"$link.WorkingDirectory={quote(project_root())}; $link.WindowStyle=7; $link.Save(); "
        f"Start-Process -FilePath {quote(interpreter)} -ArgumentList {quote(arguments)} -WindowStyle Hidden"
    )
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        return f"service installation failed ({result.returncode}): {(result.stderr or result.stdout).strip()}"
    legacy_warn = _clean_legacy_task()
    return f"installed and started per-user Startup service: {shortcut}; Task Scheduler registration denied; periodic collection delegates via writer lease{legacy_warn}"


def install_service(apply: bool = False, home: str | None = None) -> str:
    """Installation owns the logon process; serving runtime never installs itself."""
    if os.name != "nt":
        return "Start quota-burndown serve with your user service manager."
    exe = Path(sys.executable)
    interpreter = exe.with_name("pythonw.exe")
    if not interpreter.exists():
        interpreter = exe
    quote = lambda value: "'" + str(value).replace("'", "''") + "'"
    arguments = subprocess.list2cmdline(["-B", str(launcher_path()), *(["--home", home] if home else []), "serve"])
    # The default priority, 7, runs the service below normal for CPU, disk and memory, so a
    # busy machine starves the dashboard build and CLI polls. 4 is normal for all three; 5 and 6 still lower memory.
    target_priority = 4
    script = (
        f"$existing = Get-ScheduledTask -TaskName '{SERVICE_TASK_NAME}' -ErrorAction SilentlyContinue; "
        f"if ($existing) {{ "
        f"  $actionMatches = @($existing.Actions).Count -eq 1 -and $existing.Actions[0].Execute -eq {quote(interpreter)} -and $existing.Actions[0].Arguments -eq {quote(arguments)}; "
        f"  if ($actionMatches) {{ "
        f"    if ($existing.State -eq 'Disabled') {{ "
        f"      Write-Output 'task_exists_disabled'; exit 0 "
        f"    }} "
        f"    if ($existing.Settings.Priority -eq {target_priority}) {{ "
        f"      Start-ScheduledTask -TaskName '{SERVICE_TASK_NAME}' -ErrorAction SilentlyContinue; "
        f"      Write-Output 'task_already_registered'; exit 0 "
        f"    }} "
        f"    $driftPriority = $existing.Settings.Priority; "
        f"  }} else {{ "
        f"    $driftAction = $existing.Actions[0].Execute + ' ' + $existing.Actions[0].Arguments; "
        f"  }} "
        f"}}; "
        f"$a = New-ScheduledTaskAction -Execute {quote(interpreter)} -Argument {quote(arguments)}; "
        "$t = New-ScheduledTaskTrigger -AtLogOn; "
        "$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) "
        "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) "
        f"-Priority {target_priority}; "
        "try { "
        f"  Register-ScheduledTask -TaskName '{SERVICE_TASK_NAME}' -Action $a -Trigger $t -Settings $s -Force | Out-Null "
        "} catch { "
        "  if ($driftAction) { Write-Output ('task_exists_drift:' + $driftAction) } "
        "  elseif ($null -ne $driftPriority) { Write-Output ('task_exists_priority_drift:' + $driftPriority) }; "
        "  throw $_ "
        "}; "
        f"Start-ScheduledTask -TaskName '{SERVICE_TASK_NAME}'"
    )
    if not apply:
        return f"would install and start {SERVICE_TASK_NAME} at logon; remove {TASK_NAME}; command: {interpreter} {arguments}"
    command = ["powershell", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop'; " + script]
    result = subprocess.run(command, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        if "task_exists_drift:" in result.stdout:
            drift_action = result.stdout.split("task_exists_drift:", 1)[1].strip()
            err_detail = f": {result.stderr.strip()}" if result.stderr.strip() else ""
            return (
                f"service installation failed: scheduled task '{SERVICE_TASK_NAME}' already exists with different action "
                f"({drift_action}); re-run with Administrator privileges to update it or unregister it first{err_detail}"
            )
        if "task_exists_priority_drift:" in result.stdout:
            drift_priority = result.stdout.split("task_exists_priority_drift:", 1)[1].strip()
            err_detail = f": {result.stderr.strip()}" if result.stderr.strip() else ""
            return (
                f"service installation failed: scheduled task '{SERVICE_TASK_NAME}' already exists with priority "
                f"{drift_priority} (expected {target_priority}); re-run with Administrator privileges to update it or unregister it first{err_detail}"
            )
        if "0x80070005" in result.stderr or "Access is denied" in result.stderr:
            return _install_startup(interpreter, arguments)
        return f"service installation failed ({result.returncode}): {(result.stderr or result.stdout).strip()}"
    if "task_exists_disabled" in result.stdout:
        return (
            f"service installation failed: scheduled task '{SERVICE_TASK_NAME}' exists in Task Scheduler but is Disabled; "
            f"enable it with 'Enable-ScheduledTask {SERVICE_TASK_NAME}' or unregister it first"
        )
    startup = startup_shortcut()
    unlink_warning = ""
    if startup.exists():
        try:
            startup.unlink()
        except OSError as exc:
            unlink_warning = f" (warning: failed to remove legacy startup shortcut {startup}: {exc})"
    legacy_warn = _clean_legacy_task()
    if "task_already_registered" in result.stdout:
        return f"{SERVICE_TASK_NAME} already registered in Task Scheduler and started{unlink_warning}{legacy_warn}"
    return f"installed and started {SERVICE_TASK_NAME}; periodic collection removed{unlink_warning}{legacy_warn}"


def task_status() -> str:
    if os.name != "nt":
        return "n/a (not Windows)"
    result = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"], capture_output=True, text=True)
    if result.returncode != 0:
        return "not installed"
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    status = "; ".join(line for line in lines if line.split(":")[0] in ("Status", "Next Run Time", "Last Run Time"))
    info = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command",
         f"$i = Get-ScheduledTaskInfo -TaskName '{TASK_NAME}'; $s = (Get-ScheduledTask -TaskName '{TASK_NAME}').Settings; "
         "\"missed runs: $($i.NumberOfMissedRuns); last result: $($i.LastTaskResult); runs on battery: $(-not $s.DisallowStartIfOnBatteries)\""],
        capture_output=True, text=True,
    )
    if info.returncode == 0 and info.stdout.strip():
        status += "; " + info.stdout.strip()
    return status


def install_codex_skill(home: Path | None = None, apply: bool = False) -> str:
    home = home or codex_home()
    source = project_root() / "codex" / "skills" / "quota-burndown" / "SKILL.md"
    if not source.exists():
        return f"skip: {source} missing"
    text = source.read_text(encoding="utf-8").replace("__QB_LAUNCHER__", str(launcher_path())).replace("__QB_PY__", python_launcher())
    target = home / "skills" / "quota-burndown" / "SKILL.md"
    if target.exists() and target.read_text(encoding="utf-8") == text:
        return f"codex skill already installed at {target}"
    if not apply:
        return f"would write codex skill to {target}"
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, text)
    return f"codex skill written to {target}"


def plugin_instructions() -> str:
    root = project_root()
    return (
        "Claude Code plugin (adds the on-demand /quota-burndown:burndown skill; no hooks, nothing scheduled):\n"
        f"  /plugin marketplace add {root}\n"
        "  /plugin install quota-burndown@rudy-local\n"
        f"  or for one session: claude --plugin-dir \"{root}\""
    )
