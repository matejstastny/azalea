# --------------------------------------------------------------------------------------------
# azalea - A Python Minecraft Modpack manager
# --------------------------------------------------------------------------------------------
# Author: Matej Stastny
# Date: 2026-12-30 (YYYY-MM-DD)
# License: MIT
# Link: https://github.com/matejstastny/azalea
# --------------------------------------------------------------------------------------------

"""One-shot edits to a player's enabled resource pack list.

A launcher only extracts files, so nothing azalea ships can reach an existing
options.txt on its own. The enabled pack list sits in that file next to every
keybind and video setting, so shipping options.txt to turn one pack on takes the
player's settings with it.

Instead, `options.resourcepacks` in azalea.json is compiled into a manifest at
config/azalea/options.json, each entry keyed by the release it belongs to. A mod
in the pack reads that manifest, applies the entries it has not applied before,
and records which ones it has, so a player who skips a release still gets its
changes and nobody gets them twice.
"""

import json
import os
import re
import sys

from azalea.log import log_err, log_info

# where the manifest lands inside the export's overrides/, and what reads it
MANIFEST_PATH = "config/azalea/options.json"
SCHEMA_VERSION = 1

FILE_PREFIX = "file/"
POSITIONS = ("top", "bottom")

# the ids Minecraft itself uses. Every other built-in pack comes from a mod and
# is namespaced, like continuity:default, so anything else names a file
BUILTIN_IDS = frozenset(
    {"vanilla", "fabric", "mod_resources", "server", "world", "programmer_art", "high_contrast"}
)

_VERSION = re.compile(r"v?\d+(\.\d+)*$")


def _version_key(raw: str) -> tuple[int, ...]:
    return tuple(int(part) for part in raw.lstrip("vV").split("."))


def shipped_resourcepacks(files: list[dict], override_files: dict[str, object]) -> set[str]:
    """Names of the resource packs an export puts in the instance's resourcepacks/.

    Covers both halves of an export: packs the launcher downloads from Modrinth,
    and packs that come from overrides or export.include. A name is the first
    path segment, so a zip is its filename and an unzipped pack is its directory.
    """
    names: set[str] = set()

    for entry in files:
        path = str(entry.get("path", ""))
        if path.startswith("resourcepacks/"):
            names.add(path[len("resourcepacks/") :].split("/")[0])

    for rel in override_files:
        parts = str(rel).replace(os.sep, "/").split("/")
        if len(parts) > 1 and parts[0] == "resourcepacks":
            names.add(parts[1])

    return names


def _pack_id(value, where: str, shipped: set[str] | None, problems: list[str]) -> str | None:
    """Turn one azalea.json pack name into the id options.txt uses.

    A built-in keeps its id, whether it is Minecraft's own or a namespaced one
    from a mod. Everything else names a file in resourcepacks/, zipped or not,
    and gets the `file/` prefix the game writes. `shipped` is None where the pack
    is not expected to exist any more, which is the whole point of disabling it.
    """
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{where}: pack names must be non-empty strings")
        return None

    value = value.strip()
    if value in BUILTIN_IDS or ":" in value:
        return value

    name = value[len(FILE_PREFIX) :] if value.startswith(FILE_PREFIX) else value
    if shipped is not None and name not in shipped:
        problems.append(f"{where}: no resource pack named '{name}' ships with this pack")
        return None

    return FILE_PREFIX + name


def _pack_ids(entry: dict, key: str, where: str, shipped, problems) -> list[str]:
    values = entry.get(key) or []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        problems.append(f"{where}: '{key}' must be a list of pack names")
        return []

    ids = [_pack_id(v, f"{where} {key}", shipped, problems) for v in values]
    return [i for i in ids if i]


def build_manifest(cfg: dict, shipped: set[str]) -> str | None:
    """Compile options.resourcepacks from azalea.json into the shipped manifest.

    Returns the file contents, or None when the pack declares no changes. A
    mistake here is silent on the player's machine, the mod has nothing to turn
    on and says so to a log nobody reads, so anything wrong stops the export.
    """
    options = cfg.get("options") or {}
    if not isinstance(options, dict):
        log_err("azalea.json: 'options' must be an object")
        sys.exit(1)

    entries = options.get("resourcepacks") or []
    if not isinstance(entries, list):
        log_err("azalea.json: 'options.resourcepacks' must be a list")
        sys.exit(1)
    if not entries:
        return None

    problems: list[str] = []
    compiled: list[dict] = []
    seen: set[str] = set()

    for index, entry in enumerate(entries):
        where = f"options.resourcepacks[{index}]"
        if not isinstance(entry, dict):
            problems.append(f"{where}: must be an object")
            continue

        version = str(entry.get("version", "")).strip()
        if not version:
            problems.append(f"{where}: needs the pack 'version' it ships with, it is the key")
            continue
        if not _VERSION.fullmatch(version):
            problems.append(f"{where}: version '{version}' is not a version number")
            continue
        if version in seen:
            problems.append(f"{where}: version '{version}' is already used by another entry")
            continue
        seen.add(version)

        position = str(entry.get("position", "top")).lower()
        if position not in POSITIONS:
            problems.append(f"{where}: position '{position}' is not one of {', '.join(POSITIONS)}")
            continue

        enable = _pack_ids(entry, "enable", where, shipped, problems)
        disable = _pack_ids(entry, "disable", where, None, problems)
        if not enable and not disable:
            problems.append(f"{where}: nothing to enable or disable")
            continue

        compiled.append(
            {
                "version": version,
                "position": position,
                "enable": enable,
                "disable": disable,
            }
        )

    if problems:
        for problem in problems:
            log_err(problem)
        sys.exit(1)

    compiled.sort(key=lambda e: _version_key(e["version"]))

    changes = sum(len(e["enable"]) + len(e["disable"]) for e in compiled)
    log_info(
        f"Shipping {MANIFEST_PATH}: {changes} resource pack "
        f"{'change' if changes == 1 else 'changes'} over {len(compiled)} "
        f"{'release' if len(compiled) == 1 else 'releases'}"
    )

    manifest = {
        "schema": SCHEMA_VERSION,
        "pack": cfg.get("name", ""),
        "version": cfg.get("version", ""),
        "resourcepacks": compiled,
    }
    return json.dumps(manifest, indent=2) + "\n"
