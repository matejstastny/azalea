"""Prism Launcher integration: export and import pack."""

import json
import os
import platform
import shutil
import subprocess
import zipfile
from pathlib import Path
from typing import Any

from azalea.commands import export
from azalea.log import log_err, log_info, log_ok, log_warn
from azalea.util import safe_name

_WIN_EXE = "prismlauncher.exe"

_DATA_DIR = "PrismLauncher"
_CFG = "prismlauncher.cfg"
_FLATPAK_DATA = Path.home() / ".var/app/org.prismlauncher.PrismLauncher/data" / _DATA_DIR

# Prism reads this when the import dialog opens and writes it back once you confirm,
# so seeding it is enough to preselect a group without touching instgroups.json
_GROUP_KEY = "LastUsedGroupForNewInstance"

# the Windows installer never touches PATH, so look where it records itself instead:
# InstallDir is written on every install, InstallLocation only when an uninstaller is made
_WIN_REG_VALUES = [
    (r"Software\PrismLauncher", "InstallDir"),
    (r"Software\Microsoft\Windows\CurrentVersion\Uninstall\PrismLauncher", "InstallLocation"),
]

_MAC_APP = Path("Prism Launcher.app") / "Contents" / "MacOS" / "prismlauncher"


def _winreg() -> Any:
    """The stdlib winreg module, untyped so this file still checks on Linux and macOS."""
    import winreg

    return winreg


def _prism_override() -> list[str] | None:
    """Honour AZALEA_PRISM, for portable installs and anything in an unusual place."""
    raw = os.environ.get("AZALEA_PRISM", "").strip().strip('"')
    if not raw:
        return None

    candidate = Path(raw).expanduser()
    if candidate.is_file():
        return [str(candidate)]

    found = shutil.which(raw)
    if found:
        return [found]

    log_warn(f"AZALEA_PRISM points at '{raw}', which is not an executable — ignoring it")
    return None


def _windows_prism() -> list[str] | None:
    """Find prismlauncher.exe via the registry, then the usual install directories."""
    reg = _winreg()
    dirs: list[Path] = []

    for root in (reg.HKEY_CURRENT_USER, reg.HKEY_LOCAL_MACHINE):
        for subkey, value_name in _WIN_REG_VALUES:
            try:
                with reg.OpenKey(root, subkey) as key:
                    value, _ = reg.QueryValueEx(key, value_name)
            except OSError:
                continue
            if value:
                dirs.append(Path(value))

    for var in ("LOCALAPPDATA", "ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if not base:
            continue
        dirs += [
            Path(base) / "Programs" / "PrismLauncher",
            Path(base) / "PrismLauncher",
            Path(base) / "Prism Launcher",
        ]

    for d in dirs:
        exe = d / _WIN_EXE
        if exe.is_file():
            return [str(exe)]
    return None


def _windows_mrpack_handler() -> bool:
    """True when some app is registered for .mrpack files."""
    reg = _winreg()

    try:
        with reg.OpenKey(reg.HKEY_CLASSES_ROOT, ".mrpack") as key:
            return bool(reg.QueryValueEx(key, "")[0])
    except OSError:
        return False


def _macos_prism() -> list[str] | None:
    for base in (Path("/Applications"), Path.home() / "Applications"):
        exe = base / _MAC_APP
        if exe.is_file():
            return [str(exe)]
    return None


def _flatpak_prism() -> list[str] | None:
    if not shutil.which("flatpak"):
        return None
    result = subprocess.run(
        ["flatpak", "list", "--app", "--columns=application"],
        capture_output=True,
        text=True,
        check=False,
    )
    if "org.prismlauncher.PrismLauncher" in result.stdout:
        return ["flatpak", "run", "org.prismlauncher.PrismLauncher"]
    return None


def _find_prism() -> list[str] | None:
    """Return the Prism Launcher command as a list, or None if not found."""
    override = _prism_override()
    if override:
        return override

    for name in ("prismlauncher", "PrismLauncher"):
        found = shutil.which(name)
        if found:
            return [found]

    system = platform.system()
    if system == "Windows":
        return _windows_prism()
    if system == "Darwin":
        return _macos_prism()
    return _flatpak_prism()


def _missing_prism_error() -> None:
    log_err("Prism Launcher not found")
    if platform.system() == "Windows":
        log_err("Install it from https://prismlauncher.org, or, for a portable copy,")
        log_err(r"point AZALEA_PRISM at it: setx AZALEA_PRISM C:\path\to\prismlauncher.exe")
    else:
        log_err("Make sure 'prismlauncher' is in your PATH, or set AZALEA_PRISM to its path")
        log_err("Download from: https://prismlauncher.org")


def _spawn_detached(cmd: list[str]) -> None:
    """Start a GUI app fully detached, so it survives azalea exiting and stays silent."""
    kwargs: dict[str, Any] = {}
    if hasattr(os, "setsid"):
        kwargs["start_new_session"] = True
    else:  # windows: no console, own process group
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )

    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        **kwargs,
    )


def _prism_data_dir(cmd: list[str] | None) -> Path | None:
    """Find the directory Prism keeps prismlauncher.cfg in."""
    raw = os.environ.get("AZALEA_PRISM_DIR", "").strip().strip('"')
    if raw:
        candidate = Path(raw).expanduser()
        if (candidate / _CFG).is_file():
            return candidate
        log_warn(f"AZALEA_PRISM_DIR points at '{raw}', which holds no {_CFG} — ignoring it")

    candidates: list[Path] = []
    flatpak = False

    if cmd:
        if cmd[0] == "flatpak":
            flatpak = True
            candidates.append(_FLATPAK_DATA)
        else:
            # portable installs keep their data next to the binary
            candidates.append(Path(cmd[0]).resolve().parent)

    system = platform.system()
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        if appdata:
            candidates.append(Path(appdata) / _DATA_DIR)
    elif system == "Darwin":
        candidates.append(Path.home() / "Library" / "Application Support" / _DATA_DIR)
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
        candidates.append(base / _DATA_DIR)
        if not flatpak:
            candidates.append(_FLATPAK_DATA)

    for d in candidates:
        if (d / _CFG).is_file():
            return d
    return None


def _ini_quote(value: str) -> str:
    """Quote a value the way Prism's INIFile expects, when it needs quoting at all."""
    if value == value.strip() and not any(c in value for c in '"\\\n\t'):
        return value
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    )
    return f'"{escaped}"'


def _set_import_group(data_dir: Path, group: str) -> bool:
    """Preselect group in Prism's new-instance dialog by seeding its remembered group."""
    cfg = data_dir / _CFG
    entry = f"{_GROUP_KEY}={_ini_quote(group)}"

    try:
        original = cfg.read_text(encoding="utf-8").splitlines()
    except OSError as e:
        log_warn(f"Could not read {cfg}: {e}")
        return False

    lines = list(original)
    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == _GROUP_KEY:
            lines[i] = entry
            break
    else:
        at = next((i for i, line in enumerate(lines) if line.strip() == "[General]"), None)
        if at is None:
            lines = ["[General]", entry, *lines]
        else:
            lines.insert(at + 1, entry)

    if lines == original:
        return True

    tmp = cfg.with_name(cfg.name + ".azalea-tmp")
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        os.replace(tmp, cfg)
    except OSError as e:
        log_warn(f"Could not update {cfg}: {e}")
        tmp.unlink(missing_ok=True)
        return False
    return True


def _patch_mrpack(src: Path, tag: str) -> Path:
    """Return a copy of src with the pack name suffixed by [tag]."""
    with zipfile.ZipFile(src, "r") as z:
        manifest = json.loads(z.read("modrinth.index.json"))
        # keep the ZipInfo, not just the name, or repacking drops every entry's
        # Unix mode and strips the executable bit off shipped scripts
        other = [
            (info, z.read(info.filename))
            for info in z.infolist()
            if info.filename != "modrinth.index.json"
        ]

    manifest["name"] = f"{manifest['name']} [{tag}]"

    dest = src.parent / src.name.replace(".mrpack", f"-{safe_name(tag)}.mrpack")
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("modrinth.index.json", json.dumps(manifest, indent=2))
        for info, data in other:
            z.writestr(info, data)

    return dest


def prism_import(
    client_only: bool = False, tag: str = "azalea-dev", group: str = "z.azalea"
) -> None:
    """Export the pack and open it in Prism Launcher's import dialog."""
    cmd = _find_prism()
    windows = platform.system() == "Windows"
    handoff = not cmd and windows and _windows_mrpack_handler()

    if not cmd and not handoff:
        _missing_prism_error()
        return

    path = export(client_only=client_only)
    if path is None:
        return

    if path.suffix == ".zip":
        log_err("This pack uses presets, which produce a .zip of .mrpack files.")
        log_err("Prism can only import individual .mrpack files.")
        log_err(f"Extract one from {path} and import it manually.")
        return

    dev_path = _patch_mrpack(path, tag)

    if group:
        data_dir = _prism_data_dir(cmd)
        if data_dir is None:
            log_warn(f"Prism's data directory not found, can't preselect the '{group}' group")
            log_warn("Set AZALEA_PRISM_DIR to the directory holding prismlauncher.cfg")
        elif _set_import_group(data_dir, group):
            log_info(f"Import dialog will land the instance in the '{group}' group")
            log_info("If Prism is already open, pick the group in the dialog or restart it first")

    if cmd:
        log_info(f"Opening {dev_path.name} in Prism Launcher…")
        _spawn_detached(cmd + ["--import", str(dev_path.resolve())])
        log_ok("Prism Launcher launched")
        return

    # windows fallback: Prism claims .mrpack when it installs, so let the shell route it
    log_warn("Prism Launcher not found, opening with the default .mrpack app instead")
    log_info(f"Opening {dev_path.name}…")
    os.startfile(str(dev_path.resolve()))  # type: ignore[attr-defined]
    log_ok("Handed off to your default .mrpack app")
