"""Windows scheduling and notifications for the Hongguo monitor.

The scheduler launches a short lived, windowless scan. Notifications use a
per-user Start menu shortcut and protocol activation, so clicking an alert can
open the Hongguo tab even after the scan process has exited.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from datetime import date
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlencode, urlsplit


APP_ID = "VideoProjectManager.Hongguo"
PROTOCOL = "videoproject-hongguo"
ACTIVATION_URI = PROTOCOL + "://new"
TOAST_STUB_CLSID = "{0C9D31FC-55B5-4F4B-9A3A-AFC22B552759}"
SHORTCUT_NAME = "Video Project Manager - Hongguo.lnk"
TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def notification_activation_uri(events: list[dict]) -> str:
    """Keep each toast tied to saved results, including already-viewed results."""
    updates = [event for event in events if event.get("kind") in {"new_season", "episode_update"}]
    movies = [event for event in events if event.get("kind") != "hot_rank"]
    selected = updates or movies or events
    view = "updates" if updates else "movies" if movies else "hot"
    pairs = [("view", view)]
    for event in selected:
        key = event.get("event_key")
        if updates and not key:
            notification_key = str(event.get("notification_key", ""))
            key = notification_key[7:] if notification_key.startswith("update:") else None
        name, value = ("event", key) if updates and key else ("series", event.get("series_id"))
        if not value:
            continue
        proposed = pairs + [(name, str(value))]
        uri = PROTOCOL + "://results?" + urlencode(proposed)
        if len(uri) <= 1800:
            pairs = proposed
    if len(pairs) == 1:
        return ACTIVATION_URI
    return PROTOCOL + "://results?" + urlencode(pairs)


def parse_notification_request(arguments: list[str]) -> dict | None:
    """Parse only our protocol; URL data never becomes a command or path."""
    request = None
    for argument in arguments:
        if not str(argument).lower().startswith(PROTOCOL + ":"):
            continue
        try:
            parsed = urlsplit(str(argument))
        except ValueError:
            continue
        if parsed.scheme.lower() != PROTOCOL:
            continue
        query = parse_qs(parsed.query)
        view = (query.get("view") or ["auto"])[0]
        request = {"view": view if view in {"updates", "movies", "hot"} else "auto",
                   "event_keys": [value for value in query.get("event", []) if value][:50],
                   "series_ids": [value for value in query.get("series", []) if value][:50]}
    if request is None and "--hongguo-tab" in arguments:
        request = {"view": "auto", "event_keys": [], "series_ids": []}
    return request


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("Tính năng lịch và thông báo này cần Windows 10/11.")


def validate_times(times: list[str]) -> list[str]:
    if not isinstance(times, (list, tuple)) or len(times) != 2:
        raise ValueError("Hãy nhập đúng 2 giờ dò mỗi ngày, theo dạng HH:MM.")
    cleaned = [str(value).strip() for value in times]
    if any(not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value) for value in cleaned):
        raise ValueError("Giờ dò phải theo dạng HH:MM, từ 00:00 đến 23:59.")
    if len(set(cleaned)) != 2:
        raise ValueError("Hai giờ dò phải khác nhau.")
    return sorted(cleaned)


def _launch_command(app_dir: Path, argument: str) -> tuple[str, list[str]]:
    app_dir = Path(app_dir).resolve()
    portable = app_dir / "VideoProjectManagerPortable.exe"
    if getattr(sys, "frozen", False) and Path(sys.executable).resolve().parent == app_dir:
        executable = Path(sys.executable).resolve()
        arguments = [argument]
    elif portable.is_file():
        # Also lets the source app configure the built portable installation.
        executable, arguments = portable, [argument]
    else:
        script = app_dir / "main.py"
        executable = Path(sys.executable).resolve().with_name("pythonw.exe")
        if not script.is_file() or not executable.is_file():
            raise RuntimeError("Không tìm thấy bản chạy app hoặc pythonw.exe để chạy ngầm.")
        arguments = [str(script), argument]
    return str(executable), arguments


def task_name(app_dir: Path) -> str:
    canonical = os.path.normcase(str(Path(app_dir).resolve()))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]
    return "VideoProjectManager-Hongguo-" + digest


@contextmanager
def _com_initialized():
    import pythoncom

    pythoncom.CoInitialize()
    try:
        yield
    finally:
        pythoncom.CoUninitialize()


def _service():
    import win32com.client

    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    return service


def _current_sid() -> str:
    import win32api
    import win32con
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        return win32security.ConvertSidToStringSid(sid)
    finally:
        token.Close()


def _task_xml(app_dir: Path, times: list[str], user_sid: str) -> str:
    """Build escaped scheduler XML; no shell or interpolated command scripts."""
    times = validate_times(times)
    executable, arguments = _launch_command(app_dir, "--hongguo-scan")
    ET.register_namespace("", TASK_NS)
    root = ET.Element("Task", {"version": "1.2", "xmlns": TASK_NS})

    def add(parent, name, value=None, **attributes):
        child = ET.SubElement(parent, name, attributes)
        if value is not None:
            child.text = str(value)
        return child

    registration = add(root, "RegistrationInfo")
    add(registration, "Description", "Dò phim và cập nhật tập/mùa trên Hongguo hai lần mỗi ngày.")
    add(registration, "Source", str(Path(app_dir).resolve()))
    triggers = add(root, "Triggers")
    for scan_time in times:
        trigger = add(triggers, "CalendarTrigger")
        add(trigger, "StartBoundary", f"{date.today().isoformat()}T{scan_time}:00")
        add(trigger, "Enabled", "true")
        schedule = add(trigger, "ScheduleByDay")
        add(schedule, "DaysInterval", "1")
    principals = add(root, "Principals")
    principal = add(principals, "Principal", id="CurrentUser")
    add(principal, "UserId", user_sid)
    add(principal, "LogonType", "InteractiveToken")
    add(principal, "RunLevel", "LeastPrivilege")
    settings = add(root, "Settings")
    for key, value in [
        ("MultipleInstancesPolicy", "IgnoreNew"),
        ("DisallowStartIfOnBatteries", "false"),
        ("StopIfGoingOnBatteries", "false"),
        ("AllowHardTerminate", "true"),
        ("StartWhenAvailable", "true"),
        ("RunOnlyIfNetworkAvailable", "false"),
        ("AllowStartOnDemand", "true"),
        ("Enabled", "true"),
        ("Hidden", "true"),
        ("RunOnlyIfIdle", "false"),
        ("WakeToRun", "false"),
        ("ExecutionTimeLimit", "PT1H"),
        ("Priority", "7"),
    ]:
        add(settings, key, value)
    retry = add(settings, "RestartOnFailure")
    add(retry, "Interval", "PT5M")
    add(retry, "Count", "2")
    actions = add(root, "Actions", Context="CurrentUser")
    action = add(actions, "Exec")
    add(action, "Command", executable)
    add(action, "Arguments", subprocess.list2cmdline(arguments))
    add(action, "WorkingDirectory", str(Path(app_dir).resolve()))
    return ET.tostring(root, encoding="unicode", xml_declaration=False)


def _is_missing_task(exc: Exception) -> bool:
    # GetTask returns HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND/PATH_NOT_FOUND).
    hresults = {getattr(exc, "hresult", None)}
    details = getattr(exc, "excepinfo", None)
    if details and len(details) > 5:
        hresults.add(details[5])
    return bool(hresults & {-2147024894, -2147024893, 2147942402, 2147942403})


def _read_task(task, name: str) -> dict:
    root = ET.fromstring(task.Xml)
    ns = {"t": TASK_NS}
    boundaries = root.findall("t:Triggers/t:CalendarTrigger/t:StartBoundary", ns)
    times = sorted(node.text[11:16] for node in boundaries if node.text)
    command = root.findtext("t:Actions/t:Exec/t:Command", default="", namespaces=ns)
    arguments = root.findtext("t:Actions/t:Exec/t:Arguments", default="", namespaces=ns)
    next_run = task.NextRunTime
    return {
        "exists": True,
        "enabled": bool(task.Enabled),
        "task_name": name,
        "times": times,
        "command": command,
        "arguments": arguments,
        # Task Scheduler exposes a local wall time through COM DATE. pywin32
        # tags that DATE as UTC; preserve its clock fields and attach local TZ.
        "next_run": next_run.replace(tzinfo=None).astimezone().isoformat() if getattr(next_run, "year", 1899) > 1900 else "",
        "last_result": int(task.LastTaskResult),
    }


def schedule_status(app_dir: Path) -> dict:
    _require_windows()
    name = task_name(app_dir)
    with _com_initialized():
        folder = _service().GetFolder("\\")
        task = None
        try:
            try:
                task = folder.GetTask(name)
            except Exception as exc:
                if _is_missing_task(exc):
                    return {"exists": False, "enabled": False, "task_name": name, "times": [], "next_run": ""}
                raise RuntimeError(f"Không đọc được lịch dò trong Windows: {exc}") from exc
            return _read_task(task, name)
        finally:
            task = None
            folder = None


def configure_schedule(app_dir: Path, enabled: bool, times: list[str]) -> dict:
    _require_windows()
    times = validate_times(times)
    name = task_name(app_dir)
    if enabled:
        # Fail before registering the task when notification setup is unavailable.
        ensure_notification_registration(app_dir)
    with _com_initialized():
        folder = _service().GetFolder("\\")
        try:
            if enabled:
                sid = _current_sid()
                folder.RegisterTask(name, _task_xml(app_dir, times, sid), 6, sid, None, 3)
            else:
                try:
                    folder.GetTask(name).Enabled = False
                except Exception as exc:
                    if not _is_missing_task(exc):
                        raise
        except Exception as exc:
            raise RuntimeError(f"Không lưu được lịch dò trong Windows: {exc}") from exc
        finally:
            folder = None
    actual = schedule_status(app_dir)
    if actual["enabled"] != bool(enabled):
        raise RuntimeError("Windows chưa áp dụng trạng thái lịch dò vừa chọn.")
    if enabled and actual["times"] != times:
        raise RuntimeError("Giờ trong Windows Task Scheduler khác giờ vừa chọn.")
    return actual


def ensure_notification_registration(app_dir: Path) -> None:
    _require_windows()
    import ctypes
    import pythoncom
    import pywintypes
    import winreg
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell

    executable, arguments = _launch_command(app_dir, "--hongguo-tab")
    protocol_command = subprocess.list2cmdline([executable, *arguments]) + ' "%1"'
    protocol_path = "Software\\Classes\\" + PROTOCOL
    for suffix, name, value in [
        ("", "", "URL:Video Project Manager Hongguo"),
        ("", "URL Protocol", ""),
        (r"\shell\open\command", "", protocol_command),
    ]:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, protocol_path + suffix, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    app_id_path = "Software\\Classes\\AppUserModelId\\" + APP_ID
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, app_id_path, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "Video Project Manager")
    app_data = os.environ.get("APPDATA")
    if not app_data:
        raise RuntimeError("Không tìm thấy thư mục Start Menu của tài khoản Windows.")
    shortcut_path = Path(app_data) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / SHORTCUT_NAME
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    with _com_initialized():
        link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER, shell.IID_IShellLink)
        link.SetPath(executable)
        link.SetArguments(subprocess.list2cmdline(arguments))
        link.SetWorkingDirectory(str(Path(app_dir).resolve()))
        link.SetDescription("Phim và cập nhật tập/mùa từ Hongguo")
        link.SetIconLocation(executable, 0)
        properties = link.QueryInterface(propsys.IID_IPropertyStore)
        properties.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID))
        # Stub CLSID + protocol-only activation keeps alerts in Notification Center.
        # This property key is defined by Microsoft Propkey.h (PID 26).
        toast_key = (pywintypes.IID("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"), 26)
        properties.SetValue(toast_key, propsys.PROPVARIANTType(pywintypes.IID(TOAST_STUB_CLSID), pythoncom.VT_CLSID))
        properties.Commit()
        link.QueryInterface(pythoncom.IID_IPersistFile).Save(str(shortcut_path), True)
        properties = None
        link = None
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)


def _toast_preview(event: dict) -> str:
    # Titles are data from the source website. Keep each preview to one line
    # and strip XML-forbidden control characters before building the document.
    title = re.sub(r"[\x00-\x1f\x7f\ufffe\uffff]+", " ", str(event.get("title", ""))).strip()[:100]
    kind = event.get("kind", "new_movie")
    if kind == "new_season":
        channels = event.get("tracking_channels", [])
        channels = channels if isinstance(channels, (list, tuple)) else []
        label = re.sub(r"[\x00-\x1f\x7f\ufffe\uffff]+", " ", ", ".join(str(value) for value in channels))[:80]
        serial = re.sub(r"[\x00-\x1f\x7f\ufffe\uffff]+", " ", str(event.get("tracking_serial") or "")).strip()[:40]
        reference = (serial if serial.startswith("Bộ ") else "STT " + serial) + " · " if serial else ""
        return "Mùa mới · " + reference + title + (" · Kênh: " + label if label else "")
    if kind == "episode_update":
        previous, current = event.get("old_episode_count"), event.get("new_episode_count")
        counts = f" ({previous} → {current})" if previous is not None and current is not None else ""
        return "Thêm tập · " + title + counts
    if kind == "new_movie":
        return "Bộ mới · " + title
    if kind == "hot_rank":
        heat = event.get("heat")
        return "Lên bảng hot · " + title + (f" ({heat / 10_000:,.0f} vạn độ hot)" if isinstance(heat, int) else "")
    return "Cập nhật · " + title


def _toast_xml(movies: list[dict], test: bool = False, summary: str | None = None) -> str:
    finished = summary is not None and not movies and not test
    activation_uri = ACTIVATION_URI if test or finished else notification_activation_uri(movies)
    toast = ET.Element("toast", {"activationType": "protocol", "launch": activation_uri, "duration": "long"})
    visual = ET.SubElement(toast, "visual")
    binding = ET.SubElement(visual, "binding", {"template": "ToastGeneric"})
    ET.SubElement(binding, "text").text = ("Thông báo thử Hongguo" if test else "Hongguo: quét xong" if finished
                                           else f"Hongguo: {len(movies)} cập nhật mới")
    if test:
        preview = "Thông báo Windows đã hoạt động. Bấm để mở mục Hongguo."
    elif finished:
        preview = summary[:300]
    else:
        preview = "\n".join(_toast_preview(movie) for movie in movies[:3])
        if len(movies) > 3:
            preview += f"\nVà {len(movies) - 3} cập nhật khác."
    ET.SubElement(binding, "text").text = preview
    ET.SubElement(binding, "text", {"placement": "attribution"}).text = "Video Project Manager · Hongguo"
    actions = ET.SubElement(toast, "actions")
    ET.SubElement(actions, "action", {"content": "Mở danh sách", "activationType": "protocol", "arguments": activation_uri})
    return ET.tostring(toast, encoding="unicode")


def _powershell(script: str, timeout: int = 30) -> str:
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    powershell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    # Feed one guarded script block via stdin. The XML payload is base64 and
    # user titles never become PowerShell source or command line arguments.
    wrapped = "& {\n$ErrorActionPreference = 'Stop'\n$ProgressPreference = 'SilentlyContinue'\ntry {\n" + script + "\n} catch {\n[Console]::Error.WriteLine($_.Exception.Message)\nexit 1\n}\n}\n\n"
    result = subprocess.run(
        [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", "-"],
        input=wrapped, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError("Windows không nhận được thông báo: " + detail[-1800:])
    return result.stdout.strip()


def show_notification(app_dir: Path, movies: list[dict], test: bool = False, summary: str | None = None) -> None:
    """Toast new items; with no items, ``summary`` reports a finished manual scan."""
    _require_windows()
    if not movies and not test and summary is None:
        return
    ensure_notification_registration(app_dir)
    encoded_xml = base64.b64encode(_toast_xml(movies, test, summary).encode("utf-8")).decode("ascii")
    script = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('VideoProjectManager.Hongguo')
if ([int]$notifier.Setting -ne 0) { throw ('Windows notifications disabled, setting=' + $notifier.Setting) }
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('__XML__')))
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = '__TAG__'
$toast.Group = 'hongguo'
$toast.ExpirationTime = [DateTimeOffset]::Now.AddDays(3)
$notifier.Show($toast)
Write-Output 'accepted'
""".replace("__XML__", encoded_xml).replace("__TAG__", "test" if test else "updates" if movies else "scan")
    if _powershell(script) != "accepted":
        raise RuntimeError("Windows chưa xác nhận nhận thông báo Hongguo.")
