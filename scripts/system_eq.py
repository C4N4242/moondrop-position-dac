"""Windows system-wide EQ through Equalizer APO.

The DAC's own hardware DSP only affects the Position dongle. For any other output (an audio interface,
the motherboard jack, other DACs) the same EQ can run in software inside Equalizer APO. This module
manages one profile file per target in ``<APO>/config`` (``dsp-control-<id>.txt``; the id is a playback
device GUID or ``all``) and a single clearly marked block in ``config.txt`` that includes those files
for their devices. Everything outside that block is left alone, and ``config.txt`` is backed up once
before the first change.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

IS_WINDOWS = sys.platform == "win32"

ALL_TARGET = "all"
BACKUP_FILE = "config.txt.dsp-control.bak"
BLOCK_BEGIN = "# >>> DSP Control (managed block, edit via DSP Control) >>>"
BLOCK_END = "# <<< DSP Control <<<"
_BLOCK_RE = re.compile(rf"^[ \t]*{re.escape(BLOCK_BEGIN)}.*?^[ \t]*{re.escape(BLOCK_END)}[ \t]*\r?\n?", re.M | re.S)
_INCLUDE_RE = re.compile(r"^dsp-control-(?P<id>[0-9a-fA-F-]+|all)\.txt$")

_PKEY_DEVICE_DESC = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
_PKEY_INTERFACE_NAME = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"
_MMDEVICES_RENDER = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
DEVICE_STATE_ACTIVE = 0x1


class SystemEqError(RuntimeError):
    pass


@dataclass(frozen=True)
class ApoInstall:
    root: Path

    @property
    def config_dir(self) -> Path:
        return self.root / "config"

    @property
    def main_config(self) -> Path:
        return self.config_dir / "config.txt"

    def target_file(self, target_id: str) -> Path:
        return self.config_dir / f"dsp-control-{target_id}.txt"


@dataclass(frozen=True)
class RenderDevice:
    guid: str  # endpoint GUID including braces, e.g. "{12b0f658-...}"
    description: str  # e.g. "Speakers"
    interface_name: str  # e.g. "Focusrite USB Audio"
    active: bool

    @property
    def label(self) -> str:
        return f"{self.description} ({self.interface_name})" if self.interface_name else self.description

    @property
    def target_id(self) -> str:
        return self.guid.strip("{}").lower()


@dataclass(frozen=True)
class Entry:
    """One managed `Device:` + `Include:` pair inside config.txt."""

    target_id: str
    label: str


def pattern_for(target_id: str) -> str:
    """Equalizer APO matches a `Device:` pattern as a substring of the device identifiers."""
    return "all" if target_id == ALL_TARGET else "{" + target_id + "}"


def find_install(root: str | os.PathLike | None = None) -> ApoInstall | None:
    """Locate Equalizer APO (registry first, then the default folder). `root` overrides the search."""
    if root is not None:
        path = Path(root)
        return ApoInstall(path) if (path / "config").is_dir() else None
    candidates: list[Path] = []
    if IS_WINDOWS:
        import winreg

        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                access = winreg.KEY_READ | view
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\EqualizerAPO", 0, access) as key:
                    candidates.append(Path(winreg.QueryValueEx(key, "InstallPath")[0]))
            except OSError:
                continue
    for env in ("ProgramFiles", "ProgramW6432"):
        if os.environ.get(env):
            candidates.append(Path(os.environ[env]) / "EqualizerAPO")
    for path in candidates:
        if (path / "config").is_dir():
            return ApoInstall(path)
    return None


def list_render_devices(include_inactive: bool = False) -> list[RenderDevice]:
    """Playback endpoints known to Windows (read from the registry, no admin rights needed)."""
    if not IS_WINDOWS:
        return []
    import winreg

    devices: list[RenderDevice] = []
    try:
        base = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _MMDEVICES_RENDER)
    except OSError:
        return []
    with base:
        for index in range(winreg.QueryInfoKey(base)[0]):
            guid = winreg.EnumKey(base, index)
            try:
                with winreg.OpenKey(base, guid) as device_key:
                    state = winreg.QueryValueEx(device_key, "DeviceState")[0]
                    with winreg.OpenKey(device_key, "Properties") as props:
                        description = _query_str(props, _PKEY_DEVICE_DESC)
                        interface = _query_str(props, _PKEY_INTERFACE_NAME)
            except OSError:
                continue
            active = state & 0xF == DEVICE_STATE_ACTIVE
            if active or include_inactive:
                devices.append(RenderDevice(guid, description, interface, active))
    devices.sort(key=lambda device: (not device.active, device.label.casefold()))
    return devices


def _query_str(key, name: str) -> str:
    import winreg

    try:
        value = winreg.QueryValueEx(key, name)[0]
    except OSError:
        return ""
    return value if isinstance(value, str) else ""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return path.read_text(encoding="cp932", errors="replace")
    except FileNotFoundError:
        return ""


def _write(path: Path, text: str) -> None:
    try:
        path.write_text(text, encoding="utf-8", newline="\r\n")
    except PermissionError as exc:
        raise SystemEqError(
            f"Cannot write {path}. Equalizer APO's config folder is normally writable by all users; "
            "check its permissions or run the app as administrator."
        ) from exc


def _parse_block(text: str) -> list[Entry]:
    match = _BLOCK_RE.search(text)
    if not match:
        return []
    entries: list[Entry] = []
    label = ""
    for raw in match.group(0).splitlines():
        line = raw.strip()
        if line in (BLOCK_BEGIN, BLOCK_END):
            continue
        if line.startswith("#"):
            label = line.lstrip("# ").strip()
        elif line.lower().startswith("include:"):
            found = _INCLUDE_RE.match(line.split(":", 1)[1].strip())
            if found:
                entries.append(Entry(found.group("id").lower(), label))
            label = ""
    return entries


def _render_block(entries: list[Entry]) -> str:
    lines = [BLOCK_BEGIN]
    for entry in entries:
        lines += [
            f"# {entry.label or entry.target_id}",
            f"Device: {pattern_for(entry.target_id)}",
            f"Include: dsp-control-{entry.target_id}.txt",
        ]
    lines += ["Device: all", BLOCK_END]
    return "\n".join(lines) + "\n"


def enabled_entries(install: ApoInstall) -> list[Entry]:
    return _parse_block(_read(install.main_config))


def is_enabled(install: ApoInstall, target_id: str) -> bool:
    return any(entry.target_id == target_id for entry in enabled_entries(install))


def _store_entries(install: ApoInstall, entries: list[Entry]) -> None:
    main = install.main_config
    original = _read(main)
    backup = install.config_dir / BACKUP_FILE
    if main.exists() and not backup.exists():
        shutil.copy2(main, backup)
    without_block = _BLOCK_RE.sub("", original).rstrip("\r\n")
    new_text = without_block + ("\n" if without_block else "") + (_render_block(entries) if entries else "")
    if new_text != original:
        _write(main, new_text)


def enable(install: ApoInstall, target_id: str, label: str, profile_text: str) -> None:
    """Write the target's profile file and make sure its entry is in the managed block."""
    _write(install.target_file(target_id), profile_text)
    entries = [entry for entry in enabled_entries(install) if entry.target_id != target_id]
    entries.append(Entry(target_id, label))
    entries.sort(key=lambda entry: (entry.target_id != ALL_TARGET, entry.label.casefold()))
    _store_entries(install, entries)


def disable(install: ApoInstall, target_id: str) -> bool:
    """Remove the target from the managed block and delete its profile file."""
    entries = enabled_entries(install)
    kept = [entry for entry in entries if entry.target_id != target_id]
    changed = len(kept) != len(entries)
    if changed:
        _store_entries(install, kept)
    try:
        install.target_file(target_id).unlink()
    except FileNotFoundError:
        pass
    except PermissionError as exc:
        raise SystemEqError(f"Cannot delete {install.target_file(target_id)}.") from exc
    return changed


def read_profile_text(install: ApoInstall, target_id: str) -> str | None:
    """The profile text of an enabled target, or None when the target is not active."""
    if not is_enabled(install, target_id):
        return None
    text = _read(install.target_file(target_id))
    return text or None
