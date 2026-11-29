"""Operating-system layer of Bannerlord Bridge.

Everything that differs between Windows, Linux and macOS lives here: Steam
detection, opening files and URLs, process checks and the Editor unit setting.
Blender itself is not imported, so the module can be unit tested outside Blender.
"""

import os
import re
import subprocess
import sys

WINDOWS = os.name == "nt"
MACOS = sys.platform == "darwin"
LINUX = not WINDOWS and not MACOS

GAME_APP_ID = "261550"
KIT_APP_ID = "1393600"
GAME_FOLDER = "Mount & Blade II Bannerlord"
CANDIDATE_LAUNCHERS = ("mountandblade.launcher", "bannerlord.launcher",
                       "bannerlordlauncher", "launcher.native")


def _steam_roots():
    """Known Steam installation folders for the current system."""
    roots = []
    if WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                roots.append(winreg.QueryValueEx(key, "SteamPath")[0])
        except (OSError, ImportError):
            pass
        for variable in ("PROGRAMFILES(X86)", "PROGRAMFILES"):
            base = os.environ.get(variable)
            if base:
                roots.append(os.path.join(base, "Steam"))
    elif MACOS:
        home = os.path.expanduser("~")
        roots.append(os.path.join(home, "Library", "Application Support", "Steam"))
    else:
        home = os.path.expanduser("~")
        roots.extend([
            os.path.join(home, ".steam", "steam"),
            os.path.join(home, ".local", "share", "Steam"),
            os.path.join(home, ".steam", "root"),
            os.path.join(home, "snap", "steam", "common", ".steam", "steam"),
        ])
    extra = os.environ.get("STEAM_ROOT", "")
    if extra:
        roots.append(extra)
    seen = set()
    unique = []
    for root in roots:
        normalized = os.path.normpath(root) if root else ""
        if normalized and normalized not in seen and os.path.isdir(normalized):
            seen.add(normalized)
            unique.append(normalized)
    return unique


def read_library_folders(steam_root):
    """Steam library roots from steamapps/libraryfolders.vdf plus the root itself."""
    libraries = [steam_root]
    vdf = os.path.join(steam_root, "steamapps", "libraryfolders.vdf")
    try:
        with open(vdf, "r", encoding="utf-8", errors="ignore") as handle:
            content = handle.read()
    except OSError:
        return libraries
    for match in re.findall(r'"path"\s+"([^"]+)"', content):
        path = match.replace("\\\\", "\\")
        if path and path not in libraries:
            libraries.append(path)
    return libraries


def steam_libraries():
    """Every Steam library folder found on this machine."""
    libraries = []
    for root in _steam_roots():
        for library in read_library_folders(root):
            if library not in libraries:
                libraries.append(library)
    return libraries


def find_game_install():
    """Install folder of Bannerlord, or an empty string."""
    for library in steam_libraries():
        game = os.path.join(library, "steamapps", "common", GAME_FOLDER)
        if os.path.isdir(os.path.join(game, "Modules")) or os.path.isdir(os.path.join(game, "bin")):
            return game
    return ""


def find_modules_folder():
    """The game's Modules folder, or an empty string."""
    game = find_game_install()
    modules = os.path.join(game, "Modules") if game else ""
    return modules if modules and os.path.isdir(os.path.join(modules, "Native")) else ""


def _run(command, timeout=20):
    """Run a helper process and return decoded stdout (empty on failure)."""
    try:
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError):
        return ""
    raw = completed.stdout or b""
    for encoding in ("utf-8", "cp866", "cp1251", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="ignore")


def _processes_linux():
    """All process command lines on Linux, read from procfs."""
    lines = []
    proc = "/proc"
    try:
        entries = os.listdir(proc)
    except OSError:
        return ""
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(os.path.join(proc, entry, "cmdline"), "rb") as handle:
                lines.append(handle.read().replace(b"\x00", b" ").decode("utf-8", errors="ignore"))
        except OSError:
            continue
    return "\n".join(lines)


def _windows_process_names():
    names = []
    for line in _run(["tasklist", "/FO", "CSV", "/NH"]).splitlines():
        line = line.strip()
        if not line.startswith('"'):
            continue
        name = line.split('","')[0].strip('"').lower()
        if name:
            names.append(name)
    return names


def _linux_process_names():
    """Executable names from procfs; arguments alone never count as a running game."""
    names = []
    for line in _processes_linux().splitlines():
        for token in line.split():
            base = os.path.basename(token).lower()
            if base.endswith(".exe"):
                names.append(base)
    return names


def _macos_process_names():
    names = []
    for line in _run(["pgrep", "-fl", "."]).splitlines():
        parts = line.split(None, 1)
        if parts:
            names.append(os.path.basename(parts[0]).lower())
    return names


def process_names():
    """Lowercase executable names of the running processes."""
    if WINDOWS:
        return _windows_process_names()
    if LINUX:
        return _linux_process_names()
    return _macos_process_names()


def process_running(markers=CANDIDATE_LAUNCHERS):
    """True when one of the marker names belongs to a running executable."""
    markers = tuple(marker.lower() for marker in markers)
    return any(marker in name for name in process_names() for marker in markers)


def open_url(url):
    """Open a URL with the system handler; returns True on success."""
    try:
        if WINDOWS:
            os.startfile(url)
        elif MACOS:
            subprocess.Popen(["open", url])
        else:
            subprocess.Popen(["xdg-open", url])
        return True
    except (OSError, AttributeError):
        pass
    try:
        import webbrowser
        return bool(webbrowser.open(url))
    except Exception:
        return False


def open_path(path):
    """Open a folder in the system file manager; returns True on success."""
    path = os.path.normpath(path)
    if not os.path.isdir(path):
        return False
    try:
        if WINDOWS:
            os.startfile(path)
        elif MACOS:
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
        return True
    except (OSError, AttributeError):
        return False


def launcher_executable(game_root, editor=False):
    """Launcher binary of the game or the Modding Kit, or an empty string.

    Only Windows can execute the launcher directly; on other systems the game
    runs through Steam (Proton), so the Steam URL is used instead.
    """
    if not WINDOWS or not game_root:
        return ""
    build = "Win64_Shipping_wEditor" if editor else "Win64_Shipping_Client"
    path = os.path.join(game_root, "bin", build, "TaleWorlds.MountAndBlade.Launcher.exe")
    return path if os.path.isfile(path) else ""


def set_editor_import_unit_meters():
    """Tell the Modding Kit to import FBX files in metres (Windows registry only)."""
    if not WINDOWS:
        return False, "Editor import units can only be changed on Windows"
    try:
        import winreg
        key_path = r"Software\TaleWorlds\RGL\fbx_import_settings"
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key_path, 0,
                                winreg.KEY_READ | winreg.KEY_WRITE) as key:
            try:
                previous, value_type = winreg.QueryValueEx(key, "convert_to_unit")
            except FileNotFoundError:
                previous, value_type = None, winreg.REG_SZ
            try:
                import bpy
                config_dir = bpy.utils.user_resource("CONFIG", create=True)
                backup = os.path.join(config_dir, "bannerlord_fbx_units_before_bridge.json")
                if not os.path.exists(backup):
                    import json
                    with open(backup, "x", encoding="utf-8") as handle:
                        json.dump({"key": key_path, "value": "convert_to_unit",
                                   "previous": previous, "type": value_type}, handle, indent=2)
            except Exception:
                pass
            winreg.SetValueEx(key, "convert_to_unit", 0, value_type,
                              4 if value_type == winreg.REG_DWORD else "4")
        return True, ("Editor default import unit set to m; restart an open Editor. "
                      "Blend-shape mode still needs Editor selection per import type.")
    except (OSError, ImportError) as exc:
        return False, "Cannot set Editor import unit to m: %s" % exc
