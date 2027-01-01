"""All CLI command implementations."""

import difflib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from azalea.config import (
    API,
    BASE,
    CLIENT_OVERRIDES,
    CONFIG,
    ICON,
    MODS,
    PRESETS_OVERRIDES,
    RESOURCEPACKS,
    SHADERPACKS,
    SHARED_OVERRIDES,
)
from azalea.log import (
    Log,
    log_err,
    log_info,
    log_ok,
    log_warn,
    restore_cursor_clear,
    save_cursor,
    spinning,
)
from azalea.minecraft import (
    SUPPORTED_LOADERS,
    get_latest_loader_version,
    get_latest_release_version,
    get_release_versions,
    mc_version_matches,
    resolve_target_mc,
)
from azalea.modrinth import (
    find_best_version,
    find_project,
    find_version,
    parse_modrinth_url,
    prompt_select,
    resolve_project,
    search_hits,
)
from azalea.options import MANIFEST_PATH as OPTIONS_MANIFEST_PATH
from azalea.options import build_manifest, shipped_resourcepacks
from azalea.util import (
    ensure_pack_dirs,
    http_json,
    load_config,
    safe_name,
    save_json,
)

_ALL_CONTENT_DIRS = [
    (MODS, "mod"),
    (RESOURCEPACKS, "resourcepack"),
    (SHADERPACKS, "shader"),
]

# mrpack dependency IDs per the Modrinth modpack format spec; only fabric/quilt use "-loader"
_LOADER_DEP_KEYS = {
    "fabric": "fabric-loader",
    "quilt": "quilt-loader",
    "forge": "forge",
    "neoforge": "neoforge",
}


def _find_installed(slug):
    """Return (path, type_name) for an installed slug, or (None, None)."""
    for dir_path, type_name in _ALL_CONTENT_DIRS:
        p = dir_path / f"{slug}.json"
        if p.exists():
            return p, type_name
    return None, None


def _normalise(name):
    """Lowercase a name and drop everything that isn't a letter or digit."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _installed_entries():
    """Return [(path, type_name)] for every installed project."""
    entries = []
    for dir_path, type_name in _ALL_CONTENT_DIRS:
        for p in sorted(dir_path.glob("*.json")):
            entries.append((p, type_name))
    return entries


def _fuzzy_matches(query):
    """Return installed entries loosely matching query, best candidates first."""
    q = _normalise(query)
    if not q:
        return []

    keyed = [(_normalise(p.stem), p, type_name) for p, type_name in _installed_entries()]

    exact = [(p, t) for key, p, t in keyed if key == q]
    if exact:
        return exact

    # shortest first, so "sodi" offers sodium before sodium-extra
    prefix = [(p, t) for key, p, t in keyed if key.startswith(q)]
    substring = [(p, t) for key, p, t in keyed if q in key and not key.startswith(q)]
    ranked = sorted(prefix, key=lambda e: len(e[0].stem)) + sorted(
        substring, key=lambda e: len(e[0].stem)
    )
    if ranked:
        return ranked

    by_key = {key: (p, t) for key, p, t in keyed}
    close = difflib.get_close_matches(q, list(by_key), n=5, cutoff=0.55)
    return [by_key[key] for key in close]


def _prompt_match(query, matches):
    """Ask which of several matching projects was meant. Returns (path, type) or (None, None)."""
    log_info(f"'{query}' matches several installed projects:")
    for i, (p, type_name) in enumerate(matches, 1):
        print(f"  {Log.BOLD}{i}){Log.RESET} {Log.CYAN}{p.stem}{Log.RESET} ({type_name})")
    while True:
        try:
            choice = input("Enter number (or press Enter to cancel): ").strip()
        except EOFError:
            return None, None
        if not choice:
            return None, None
        if choice.isdigit() and 1 <= int(choice) <= len(matches):
            return matches[int(choice) - 1]
        log_warn("Invalid selection.")


def _resolve_installed(query):
    """Find an installed project by slug, falling back to fuzzy matching.

    Returns (path, type_name), or (None, None) when nothing matched or the user cancelled.
    """
    p, type_name = _find_installed(query)
    if p:
        return p, type_name

    matches = _fuzzy_matches(query)
    if not matches:
        log_warn(f"{query} is not installed")
        return None, None

    if len(matches) == 1:
        p, type_name = matches[0]
        log_info(f"'{query}' → {p.stem}")
        return p, type_name

    if not sys.stdin.isatty():
        log_err(
            f"'{query}' matches several installed projects: "
            + ", ".join(p.stem for p, _ in matches)
        )
        return None, None

    return _prompt_match(query, matches)


def _project_id_to_slug():
    """Build a {project_id: slug} map from all installed content."""
    mapping = {}
    for dir_path, _ in _ALL_CONTENT_DIRS:
        for f in dir_path.glob("*.json"):
            try:
                d = json.loads(f.read_text())
                mapping[d["project_id"]] = d["slug"]
            except Exception:
                pass
    return mapping


def _check_compat(target_mc, loader):
    """Check all installed mods for compatibility with target_mc.

    Returns list of incompatible slugs.
    """
    files = list(MODS.glob("*.json"))

    def _check_one(f):
        mod = json.loads(f.read_text())
        pid = mod["project_id"]
        slug = mod["slug"]
        try:
            versions = http_json(f"{API}/project/{pid}/version")
        except HTTPError as e:
            if e.code == 404:
                return slug
            raise
        compatible = any(
            mc_version_matches(target_mc, v.get("game_versions", []))
            and (
                not v.get("loaders")
                or loader in v.get("loaders", [])
                or "minecraft" in v.get("loaders", [])
            )
            for v in versions
        )
        return None if compatible else slug

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_check_one, files))

    return [r for r in results if r is not None]


def install_mod(identifier, installed=None, explicit=True, project=None):
    if installed is None:
        installed = set()

    cfg = load_config()
    mc, loader = cfg["minecraft_version"], cfg["loader"]

    parsed = parse_modrinth_url(identifier) if isinstance(identifier, str) else None
    version_ref = parsed[1] if parsed else None

    proj = project or resolve_project(identifier)
    pid, slug = proj["id"], proj["slug"]

    project_type = proj.get("project_type", "mod")

    if project_type == "modpack":
        log_err(f"{slug} is a modpack, not an installable project type")
        return
    elif project_type == "resourcepack":
        target_dir = RESOURCEPACKS
    elif project_type == "shader":
        target_dir = SHADERPACKS
    else:
        target_dir = MODS

    if slug in installed:
        existing = target_dir / f"{slug}.json"
        if explicit and existing.exists():
            data = json.loads(existing.read_text())
            if not data.get("explicit", False):
                data["explicit"] = True
                save_json(existing, data)
                log_info(f"Promoted {slug} to explicit mod")
        return
    installed.add(slug)

    if version_ref:
        with spinning(f"Resolving {slug} {version_ref}"):
            version = find_version(pid, version_ref)
        if not version:
            log_err(f"{slug} has no version '{version_ref}'")
            return
        if not mc_version_matches(mc, version.get("game_versions", [])):
            log_warn(
                f"{slug} {version['version_number']} does not list Minecraft {mc}; "
                "installing anyway"
            )
    else:
        with spinning(f"Resolving {slug}"):
            version = find_best_version(pid, mc, loader)
    if not version:
        if project_type == "resourcepack":
            log_warn(f"No version of {slug} matches Minecraft {mc}; installing latest available")
            with spinning(f"Fetching versions for {slug}"):
                all_versions = http_json(f"{API}/project/{pid}/version")
            version = all_versions[0] if all_versions else None
        if not version:
            log_err(f"No compatible version for {slug}")
            return

    file = next((f for f in version["files"] if f.get("primary")), version["files"][0])
    file_size = file.get("size", 0)

    deps = [d["project_id"] for d in version["dependencies"] if d["dependency_type"] == "required"]

    client_supported = proj.get("client_side", "unknown") != "unsupported"
    server_supported = proj.get("server_side", "unknown") != "unsupported"

    if client_supported and server_supported:
        side = "both"
    elif client_supported:
        side = "client"
    elif server_supported:
        side = "server"
    else:
        side = "unknown"

    target_path = target_dir / f"{slug}.json"

    # a mod you asked for by name stays explicit when something later pulls it in
    # as a dependency. The in-memory `installed` guard above only covers repeats
    # within one run, so without this a dependency install from a later run
    # silently demotes it and prune_unused_deps becomes free to delete it.
    if not explicit and target_path.exists():
        try:
            explicit = json.loads(target_path.read_text()).get("explicit", False)
        except (OSError, json.JSONDecodeError):
            pass

    data = {
        "project_id": pid,
        "slug": slug,
        "version_id": version["id"],
        "version_number": version["version_number"],
        "side": side,
        "file": {
            "url": file["url"],
            "filename": file["filename"],
            "sha512": file["hashes"]["sha512"],
            "sha1": file["hashes"].get("sha1"),
            "size": file_size,
        },
        "explicit": explicit,
        "dependencies": deps,
    }

    target_dir.mkdir(exist_ok=True)
    save_json(target_path, data)
    log_ok(f"Installed {slug} {version['version_number']}")
    if version_ref:
        log_info(f"Run `azalea pin {slug}` to keep this version through updates")

    for dep in deps:
        install_mod(dep, installed, explicit=False)


def _install_batch(identifiers: list[str], projects: list | None = None):
    """Install a list of identifiers, surviving individual failures.

    Returns (installed, failed) lists of the identifiers that worked and didn't.
    """
    installed: set[str] = set()
    ok: list[str] = []
    failed: list[str] = []

    for i, identifier in enumerate(identifiers):
        project = projects[i] if projects else None
        try:
            install_mod(identifier, installed=installed, explicit=True, project=project)
            ok.append(identifier)
        except SystemExit:
            log_err(f"Failed to install {identifier}")
            failed.append(identifier)
        except Exception as e:
            log_err(f"Failed to install {identifier}: {e}")
            failed.append(identifier)

    return ok, failed


def _report_batch(ok: list[str], failed: list[str]):
    if ok:
        log_ok(f"Batch install complete: {len(ok)} installed")
    if failed:
        log_warn(f"{len(failed)} entries failed: " + ", ".join(failed))


def install_mods(identifiers: list[str]):
    """Install one or more mods given as slugs, search terms, or Modrinth links.

    Several arguments normally mean several mods (`azalea add sodium lithium`), but when
    any of them isn't a real project the whole lot is treated as one search phrase, so
    `azalea add fabric api` works too.
    """
    names = [i.strip() for i in identifiers if i.strip()]

    if not names:
        log_err("Provide a mod name, slug, or Modrinth link")
        return

    if len(names) == 1:
        install_mod(names[0])
        return

    projects = [find_project(name) for name in names]

    if all(projects):
        ok, failed = _install_batch(names, projects)
        _report_batch(ok, failed)
        return

    phrase = " ".join(names)
    hits = search_hits(phrase)

    if hits:
        selected = prompt_select(hits)
        if selected:
            install_mod(selected["project_id"])
        return

    unknown = [name for name, proj in zip(names, projects) if proj is None]
    log_warn(f'Nothing on Modrinth matches "{phrase}", adding each argument separately')
    log_info("Unrecognised: " + ", ".join(unknown))
    ok, failed = _install_batch(names, projects)
    _report_batch(ok, failed)


def install_from_file(file_path: str):
    p = Path(file_path)

    if not p.exists():
        log_err(f"File not found: {file_path}")
        return

    entries = [
        line.strip()
        for line in p.read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    ok, failed = _install_batch(entries)
    _report_batch(ok, failed)


def _resolve_modpack_entry(entry):
    """Resolve a modrinth.index.json file entry to its Modrinth version + project.

    Returns (path, version, project) on success, or (path, None, None) on failure.
    """
    path = entry.get("path", "")
    hashes = entry.get("hashes", {})
    file_hash = hashes.get("sha1") or hashes.get("sha512")
    if not file_hash:
        return path, None, None

    algo = "sha1" if hashes.get("sha1") else "sha512"
    try:
        version = http_json(f"{API}/version_file/{file_hash}?algorithm={algo}")
        project = http_json(f"{API}/project/{version['project_id']}")
    except HTTPError:
        return path, None, None

    return path, version, project


def install_modpack(identifier):
    """Install every mod, resourcepack, and shader bundled in a Modrinth modpack."""
    cfg = load_config()
    mc, loader = cfg["minecraft_version"], cfg["loader"]

    proj = resolve_project(identifier)
    pid, slug = proj["id"], proj["slug"]

    if proj.get("project_type") != "modpack":
        log_err(f"{slug} is not a modpack")
        return

    with spinning(f"Resolving {slug}"):
        version = find_best_version(pid, mc, loader)
        if not version:
            versions = http_json(f"{API}/project/{pid}/version")
            version = versions[0] if versions else None

    if not version:
        log_err(f"No versions available for {slug}")
        return
    if not mc_version_matches(mc, version.get("game_versions", [])):
        log_warn(
            f"{slug} {version.get('version_number', '?')} targets a different Minecraft "
            f"version than this pack ({mc}); installing anyway"
        )

    file = next((f for f in version["files"] if f.get("primary")), version["files"][0])

    with spinning(f"Downloading {slug} {version.get('version_number', '?')}"):
        req = Request(file["url"], headers={"User-Agent": "azalea/0.1"})
        with urlopen(req) as r:
            archive = r.read()
        with zipfile.ZipFile(io.BytesIO(archive)) as z:
            index = json.loads(z.read("modrinth.index.json"))

    entries = index.get("files", [])
    if not entries:
        log_warn(f"{slug} has no downloadable files")
        return

    with spinning(f"Resolving {len(entries)} files from {slug}"):
        with ThreadPoolExecutor(max_workers=8) as pool:
            resolved = list(pool.map(_resolve_modpack_entry, entries))

    installed: set[str] = set()
    failed: list[str] = []

    for path, ver, content_proj in resolved:
        if ver is None:
            failed.append(path)
            continue

        if path.startswith("mods/"):
            target_dir = MODS
        elif path.startswith("resourcepacks/"):
            target_dir = RESOURCEPACKS
        elif path.startswith("shaderpacks/"):
            target_dir = SHADERPACKS
        else:
            continue

        content_slug = content_proj["slug"]

        existing_path, _ = _find_installed(content_slug)
        if existing_path:
            data = json.loads(existing_path.read_text())
            if not data.get("explicit", False):
                data["explicit"] = True
                save_json(existing_path, data)
            installed.add(content_slug)
            continue

        vfile = next((f for f in ver["files"] if f.get("primary")), ver["files"][0])

        client_supported = content_proj.get("client_side", "unknown") != "unsupported"
        server_supported = content_proj.get("server_side", "unknown") != "unsupported"
        if client_supported and server_supported:
            side = "both"
        elif client_supported:
            side = "client"
        elif server_supported:
            side = "server"
        else:
            side = "unknown"

        deps = [
            d["project_id"]
            for d in ver.get("dependencies", [])
            if d.get("dependency_type") == "required"
        ]

        data = {
            "project_id": content_proj["id"],
            "slug": content_slug,
            "version_id": ver["id"],
            "version_number": ver.get("version_number", "?"),
            "side": side,
            "file": {
                "url": vfile["url"],
                "filename": vfile["filename"],
                "sha512": vfile["hashes"]["sha512"],
                "sha1": vfile["hashes"].get("sha1"),
                "size": vfile.get("size", 0),
            },
            "explicit": True,
            "dependencies": deps,
        }

        target_dir.mkdir(exist_ok=True)
        save_json(target_dir / f"{content_slug}.json", data)
        installed.add(content_slug)

        for dep in deps:
            install_mod(dep, installed, explicit=False)

    if installed:
        log_ok(f"Installed {len(installed)} projects from {slug}")
    if failed:
        log_warn(f"{len(failed)} files could not be resolved: " + ", ".join(failed))


def prune_unused_deps():
    """Remove mods that are only dependencies and no longer required."""
    mods = []
    for f in MODS.glob("*.json"):
        mods.append(json.loads(f.read_text()))

    by_id = {m["project_id"]: m for m in mods}
    needed = set(m["project_id"] for m in mods if m.get("explicit"))

    stack = list(needed)
    while stack:
        cur = stack.pop()
        mod = by_id.get(cur)
        if not mod:
            continue
        for dep in mod.get("dependencies", []):
            if dep not in needed:
                needed.add(dep)
                stack.append(dep)

    removed = []
    for f in MODS.glob("*.json"):
        data = json.loads(f.read_text())
        if data["project_id"] not in needed:
            f.unlink()
            removed.append(data["slug"])

    return removed


def remove_mods(names):
    """Remove one or more installed projects, then prune dependencies left behind."""
    removed = []

    for name in names:
        p, _ = _resolve_installed(name)
        if not p:
            continue
        slug = p.stem
        p.unlink()
        removed.append(slug)
        log_ok(f"Removed {slug}")

    if not removed:
        return

    pruned = prune_unused_deps()
    if pruned:
        log_info("Pruned unused dependencies: " + ", ".join(pruned))


def remove_from_file(file_path: str):
    p = Path(file_path)

    if not p.exists():
        log_err(f"File not found: {file_path}")
        return

    names = []
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line)

    remove_mods(names)


def check(user_arg=None):
    cfg = load_config()
    loader = cfg["loader"]

    if user_arg is None:
        target_mc = cfg["minecraft_version"]
        log_info(f"Checking against current pack version: {target_mc}")
    else:
        target_mc = resolve_target_mc(user_arg)

    with spinning(f"Checking mods against MC {target_mc}"):
        incompatible = _check_compat(target_mc, loader)

    if incompatible:
        for slug in incompatible:
            print(f"{slug} - no version available for Minecraft {target_mc}")
    else:
        log_ok(f"All mods support Minecraft {target_mc}")


def _hook_env(cfg: dict) -> dict:
    """Environment handed to export hooks, so a build script knows what it builds for."""
    env = dict(os.environ)
    env.update(
        {
            "AZALEA_PACK_NAME": str(cfg.get("name", "")),
            "AZALEA_PACK_VERSION": str(cfg.get("version", "")),
            "AZALEA_MC_VERSION": str(cfg.get("minecraft_version", "")),
            "AZALEA_LOADER": str(cfg.get("loader", "")),
            "AZALEA_LOADER_VERSION": str(cfg.get("loader_version", "")),
            "AZALEA_ROOT": str(BASE.resolve()),
        }
    )
    return env


def run_export_hooks(cfg: dict, phase: str) -> None:
    """Run the export.hooks.<phase> commands from azalea.json, in order.

    A command is a string run through the shell, or a list run directly with no
    shell at all. Either way the working directory is the pack root. The first
    failure aborts, because a half-built export is worse than none.
    """
    hooks = (cfg.get("export") or {}).get("hooks") or {}
    commands = hooks.get(phase) or []
    if isinstance(commands, str):
        commands = [commands]
    if not commands:
        return

    env = _hook_env(cfg)
    for command in commands:
        shell = isinstance(command, str)
        label = command if shell else shlex.join(command)
        log_info(f"{phase}-export hook: {label}")
        sys.stdout.flush()  # the hook writes to the same terminal, keep the order honest
        try:
            result = subprocess.run(command, shell=shell, cwd=str(BASE), env=env, check=False)
        except OSError as e:
            log_err(f"{phase}-export hook could not start: {e}")
            sys.exit(1)
        if result.returncode != 0:
            log_err(f"{phase}-export hook failed with exit code {result.returncode}")
            sys.exit(1)


def _collect_includes(cfg: dict) -> dict[str, Path]:
    """Resolve export.include into {path inside overrides/: source file}.

    Each entry is {"from": ..., "to": ...}. `from` is a path or glob relative to
    the pack root, `to` is the directory inside overrides/ it lands in. This is
    how a build directory that git ignores still reaches the right place in the
    exported pack.
    """
    includes = (cfg.get("export") or {}).get("include") or []
    result: dict[str, Path] = {}

    for entry in includes:
        if isinstance(entry, str):
            entry = {"from": entry, "to": ""}
        src = entry.get("from")
        if not src:
            log_warn("export.include entry has no 'from', skipping")
            continue
        dest = str(entry.get("to", "")).strip("/")
        optional = bool(entry.get("optional", False))

        matches = sorted(BASE.glob(src)) if any(c in src for c in "*?[") else [BASE / src]
        matches = [m for m in matches if m.exists()]
        if not matches:
            if not optional:
                log_warn(f"export.include '{src}' matched nothing")
            continue

        for match in matches:
            if match.is_dir():
                for file in sorted(match.rglob("*")):
                    if file.is_file():
                        rel = file.relative_to(match).as_posix()
                        result[f"{dest}/{rel}" if dest else rel] = file
            else:
                result[f"{dest}/{match.name}" if dest else match.name] = match

    return result


def _collect_overrides(*src_dirs: Path) -> dict[str, Path]:
    """Collect override files from directories, later dirs win on path collision."""
    result: dict[str, Path] = {}
    for src_dir in src_dirs:
        if not src_dir.exists():
            continue
        for file in src_dir.rglob("*"):
            if file.is_file():
                result[file.relative_to(src_dir).as_posix()] = file
    return result


def _collect_export_mods(client_only: bool):
    """Return installed mod entries that should be included in an export."""
    installed = {}
    for f in MODS.glob("*.json"):
        try:
            data = json.loads(f.read_text())
        except Exception:
            continue

        installed[data["project_id"]] = data

    included = set()
    stack = []

    for data in installed.values():
        if client_only and data.get("side") == "server":
            continue
        pid = data["project_id"]
        included.add(pid)
        stack.append(pid)

    while stack:
        cur = stack.pop()
        for dep in installed.get(cur, {}).get("dependencies", []):
            dep_data = installed.get(dep)
            if not dep_data:
                continue
            if client_only and dep_data.get("side") == "server":
                continue
            if dep not in included:
                included.add(dep)
                stack.append(dep)

    return [installed[pid] for pid in installed if pid in included]


def export(client_only: bool = False):
    """Export a .mrpack archive, optionally filtering out server-side mods."""
    cfg = load_config()

    run_export_hooks(cfg, "pre")
    includes = _collect_includes(cfg)

    out_dir = BASE / "dist"
    out_dir.mkdir(exist_ok=True)

    pack_name = safe_name(cfg.get("name", "pack"))
    pack_ver = safe_name(cfg.get("version", "0"))
    mc_ver = safe_name(cfg.get("minecraft_version", "mc"))

    suffix = "-client" if client_only else ""
    filename = f"{pack_name}-{pack_ver}-mc{mc_ver}{suffix}.mrpack"
    path = out_dir / filename

    deps = {
        "minecraft": cfg["minecraft_version"],
    }

    if cfg.get("loader") in _LOADER_DEP_KEYS and cfg.get("loader_version"):
        deps[_LOADER_DEP_KEYS[cfg["loader"]]] = cfg["loader_version"]

    manifest = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": cfg["version"],
        "name": cfg["name"],
        "dependencies": deps,
        "files": [],
    }

    def add_files_from(dir_path, prefix):
        for f in dir_path.glob("*.json"):
            mod = json.loads(f.read_text())
            hashes = {"sha512": mod["file"]["sha512"]}

            if mod["file"].get("sha1"):
                hashes["sha1"] = mod["file"]["sha1"]

            manifest["files"].append(
                {
                    "path": f"{prefix}/{mod['file']['filename']}",
                    "hashes": hashes,
                    "downloads": [mod["file"]["url"]],
                    "fileSize": mod["file"].get("size", 0),
                }
            )

    if client_only:
        for mod in _collect_export_mods(True):
            hashes = {"sha512": mod["file"]["sha512"]}

            if mod["file"].get("sha1"):
                hashes["sha1"] = mod["file"]["sha1"]

            manifest["files"].append(
                {
                    "path": f"mods/{mod['file']['filename']}",
                    "hashes": hashes,
                    "downloads": [mod["file"]["url"]],
                    "fileSize": mod["file"].get("size", 0),
                }
            )
    else:
        add_files_from(MODS, "mods")

    add_files_from(RESOURCEPACKS, "resourcepacks")
    add_files_from(SHADERPACKS, "shaderpacks")

    override_files = {
        **_collect_overrides(SHARED_OVERRIDES, CLIENT_OVERRIDES),
        **includes,
    }
    options_manifest = build_manifest(cfg, shipped_resourcepacks(manifest["files"], override_files))
    if options_manifest:
        # azalea writes this one itself, a committed copy is a stale copy
        stale = [
            rel for rel in override_files if str(rel).replace(os.sep, "/") == OPTIONS_MANIFEST_PATH
        ]
        for rel in stale:
            log_warn(f"overrides ship {OPTIONS_MANIFEST_PATH}, using the generated one instead")
            del override_files[rel]

    if client_only and PRESETS_OVERRIDES.exists():
        presets = sorted(
            [p for p in PRESETS_OVERRIDES.iterdir() if p.is_file() and p.suffix == ".txt"]
        )
    else:
        presets = []

    if presets:
        outer_path = out_dir / f"{pack_name}-{pack_ver}-mc{mc_ver}-client-presets.zip"
        with spinning("Building mrpack archive"):
            with zipfile.ZipFile(outer_path, "w") as outer_zip:
                for preset_file in presets:
                    preset_name = safe_name(preset_file.stem)
                    inner_filename = f"{preset_name}.mrpack"
                    buf = io.BytesIO()
                    with zipfile.ZipFile(buf, "w") as inner_zip:
                        inner_zip.writestr("modrinth.index.json", json.dumps(manifest, indent=2))
                        for rel, file in override_files.items():
                            inner_zip.write(file, f"overrides/{rel}")
                        if options_manifest:
                            inner_zip.writestr(
                                f"overrides/{OPTIONS_MANIFEST_PATH}", options_manifest
                            )
                        if ICON.exists():
                            inner_zip.write(ICON, "pack.png")
                        try:
                            options_content = preset_file.read_text()
                        except Exception:
                            options_content = ""
                        inner_zip.writestr("overrides/options.txt", options_content)
                    outer_zip.writestr(inner_filename, buf.getvalue())
        log_ok(f"Exported {outer_path}")
        run_export_hooks(cfg, "post")
        return outer_path
    else:
        with spinning("Building mrpack archive"):
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("modrinth.index.json", json.dumps(manifest, indent=2))
                for rel, file in override_files.items():
                    z.write(file, f"overrides/{rel}")
                if options_manifest:
                    z.writestr(f"overrides/{OPTIONS_MANIFEST_PATH}", options_manifest)
                if ICON.exists():
                    z.write(ICON, "pack.png")
        log_ok(f"Exported {path}")
        run_export_hooks(cfg, "post")
        return path


_LETTERS = "abcdefghijklmnopqrstuvwxyz"


def _connector(index: int, total: int) -> str:
    """Return ├─ for all items except the last, └─ for the last."""
    return "└─" if index == total - 1 else "├─"


def _field(connector: str, label: str, default: str = "") -> str:
    """Single tree-connected prompt line with an optional default in yellow."""
    dflt_str = f"({default})" if default else ""
    prefix = (
        f"  {Log.CYAN}{connector}{Log.RESET} "
        f"{Log.BOLD}{label:<8}{Log.RESET} "
        f"{Log.YELLOW}{dflt_str:<11}{Log.RESET} "
        f"{Log.CYAN}›{Log.RESET}"
    )
    try:
        val = input(f"{prefix} ").strip()
        return val if val else default
    except (EOFError, KeyboardInterrupt):
        return default


def _draw_field_done(connector: str, label: str, default: str, value: str) -> None:
    """Print a completed field line (no input, just the value)."""
    dflt_str = f"({default})" if default else ""
    print(
        f"  {Log.CYAN}{connector}{Log.RESET} "
        f"{Log.BOLD}{label:<8}{Log.RESET} "
        f"{Log.YELLOW}{dflt_str:<11}{Log.RESET} "
        f"{Log.CYAN}›{Log.RESET} {value}"
    )


def _pick_mc_version(releases: list) -> str:
    """Tree list of recent MC versions selected by letter; collapses on pick."""
    recent = sorted(
        releases,
        key=lambda v: v.get("date_published") or v.get("date", ""),
        reverse=True,
    )[:10]
    all_valid = {r["version"] for r in releases}
    n = len(recent)

    while True:
        save_cursor()
        log_info("Minecraft version:")
        for i, r in enumerate(recent):
            conn = _connector(i, n)
            print(f"{Log.CYAN}{conn}{Log.RESET} {Log.BOLD}{_LETTERS[i]}){Log.RESET} {r['version']}")

        try:
            raw = input(f"{Log.CYAN} Enter letter or version:{Log.RESET} ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            raw = "a"

        if not raw:
            raw = "a"

        selected: str
        if len(raw) == 1 and raw in _LETTERS[:n]:
            selected = recent[_LETTERS.index(raw)]["version"]
        elif raw in all_valid:
            selected = raw
        else:
            restore_cursor_clear()
            log_warn(f"Enter a letter (a–{_LETTERS[n - 1]}) or a version like 1.21")
            continue

        restore_cursor_clear()
        log_info(f"Minecraft version: {selected}")
        return selected


def _pick_loader() -> str:
    """Tree list of loaders selected by name; collapses on pick."""
    n = len(SUPPORTED_LOADERS)

    while True:
        save_cursor()
        log_info("Mod loaders:")
        for i, loader in enumerate(SUPPORTED_LOADERS):
            conn = _connector(i, n)
            print(f"{Log.CYAN}{conn}{Log.RESET} {Log.BOLD}{_LETTERS[i]}){Log.RESET} {loader}")

        try:
            raw = (
                input(f"{Log.CYAN} Enter letter or loader (default fabric):{Log.RESET} ")
                .strip()
                .lower()
            )
        except (EOFError, KeyboardInterrupt):
            raw = ""

        if not raw:
            raw = "a"

        if len(raw) == 1 and raw in _LETTERS[:n]:
            loader = SUPPORTED_LOADERS[_LETTERS.index(raw)]
        elif raw in SUPPORTED_LOADERS:
            loader = raw
        else:
            restore_cursor_clear()
            log_warn(f"Enter a letter (a–{_LETTERS[n - 1]}) or a loader name")
            continue

        restore_cursor_clear()
        log_info(f"Mod loader: {loader}")
        return loader


def init(
    yes: bool = False,
    name: str | None = None,
    author: str | None = None,
    pack_version: str | None = None,
    pack_license: str | None = None,
    mc: str | None = None,
    loader: str | None = None,
):
    if CONFIG.exists():
        log_warn("Already initialized")
        return

    ensure_pack_dirs()

    non_interactive = yes or any(
        v is not None for v in [name, author, pack_version, pack_license, mc, loader]
    )

    if non_interactive:
        if mc:
            with spinning(f"Resolving MC {mc}"):
                mc_version = resolve_target_mc(mc)
        else:
            with spinning("Fetching latest Minecraft version"):
                mc_version = get_latest_release_version() or ""
            if not mc_version:
                log_err("Could not fetch latest Minecraft version")
                return
            log_info(f"Using latest Minecraft {mc_version}")

        target_loader = loader or "fabric"

        with spinning(f"Resolving {target_loader} loader version"):
            loader_version = get_latest_loader_version(target_loader, mc_version) or ""
        if loader_version:
            log_info(f"Using {target_loader} {loader_version}")
        else:
            log_warn(f"Could not resolve {target_loader} loader version for Minecraft {mc_version}")

        data = {
            "name": name or "My Pack",
            "author": author or "",
            "version": pack_version or "0.1.0",
            "license": pack_license or "",
            "minecraft_version": mc_version,
            "loader": target_loader,
            "loader_version": loader_version,
        }
        save_json(CONFIG, data)
        log_ok(
            f"Initialized · {data['name']} · MC {mc_version} · {target_loader} {loader_version or '?'}"
        )
        return

    with spinning("Fetching Minecraft versions"):
        releases = get_release_versions()
    if not releases:
        log_warn("Could not fetch Minecraft versions; using fallback 1.21")
        releases = [{"version": "1.21", "date": "2024-06-13"}]

    fields = [
        ("Name", "My Pack"),
        ("Author", ""),
        ("Version", "0.1.0"),
        ("License", ""),
    ]
    values: list[str] = []

    save_cursor()
    for i, (label, default) in enumerate(fields):
        restore_cursor_clear()
        log_info("New pack")
        for j in range(i):
            prev_label, prev_default = fields[j]
            _draw_field_done("├─", prev_label, prev_default, values[j])
        val = _field("└─", label, default)
        values.append(val)

    name, author, version, license_ = values
    restore_cursor_clear()
    summary = name
    if author:
        summary += f"  ·  {author}"
    summary += f"  ·  v{version}"
    log_ok(summary)

    mc_version = _pick_mc_version(releases)
    target_loader = _pick_loader()

    with spinning(f"Resolving {target_loader} loader version"):
        loader_version = get_latest_loader_version(target_loader, mc_version) or ""
    if loader_version:
        log_info(f"Using {target_loader} {loader_version}")
    else:
        log_warn(f"Could not resolve {target_loader} loader version for Minecraft {mc_version}")

    data = {
        "name": name,
        "author": author,
        "version": version,
        "license": license_,
        "minecraft_version": mc_version,
        "loader": target_loader,
        "loader_version": loader_version,
    }

    save_json(CONFIG, data)
    log_ok(f"Initialized · {name} · MC {mc_version} · {target_loader} {loader_version or '?'}")


def upgrade(target_mc_arg=None, loader_only=False):
    cfg = load_config()
    current_mc = cfg["minecraft_version"]
    loader = cfg["loader"]
    loader_ver = cfg["loader_version"]

    if loader_only:
        if target_mc_arg:
            log_err("Cannot use --loader together with a target Minecraft version")
            return
        with spinning(f"Resolving latest {loader} loader version"):
            new_loader_ver = get_latest_loader_version(loader, current_mc)
        if not new_loader_ver:
            log_err(f"Could not resolve a {loader} loader version for Minecraft {current_mc}")
            return
        if new_loader_ver == loader_ver:
            log_warn(f"{loader} loader already latest")
            return
        cfg["loader_version"] = new_loader_ver
        save_json(CONFIG, cfg)
        log_ok(f"Updated {loader} loader to {new_loader_ver}")
        return

    if target_mc_arg:
        target_mc = resolve_target_mc(target_mc_arg)
    else:
        with spinning("Resolving latest Minecraft version"):
            latest = get_latest_release_version()
        if not latest:
            log_err("Could not resolve latest Minecraft version")
            return
        target_mc = latest

    if target_mc == current_mc:
        log_warn(f"Pack already on Minecraft {current_mc}")
        return

    with spinning(f"Checking upgrade compatibility: {current_mc} → {target_mc}"):
        incompatible = _check_compat(target_mc, loader)

    if incompatible:
        log_err("Upgrade blocked. These mods have no compatible version:")
        for slug in incompatible:
            print(f"  - {slug}")
        return

    cfg["minecraft_version"] = target_mc

    new_loader_ver = get_latest_loader_version(loader, target_mc)
    if new_loader_ver == loader_ver:
        log_info(f"{loader} loader already latest")
    elif new_loader_ver:
        cfg["loader_version"] = new_loader_ver
        log_info(f"Updated {loader} loader to {new_loader_ver}")
    else:
        log_warn(f"Could not resolve a {loader} loader version for Minecraft {target_mc}")

    save_json(CONFIG, cfg)
    log_ok(f"Pack upgraded to Minecraft {target_mc}")


def update_all(force=False):
    cfg = load_config()
    mc = cfg["minecraft_version"]
    loader = cfg["loader"]

    all_files = [
        f for dir_path, _ in _ALL_CONTENT_DIRS if dir_path.exists() for f in dir_path.glob("*.json")
    ]

    def _update_one(f):
        try:
            data = json.loads(f.read_text())
            pid = data["project_id"]
            slug = data.get("slug", pid)
            current_version = data.get("version_id")

            if data.get("pinned"):
                return ("skipped", f"{slug} (pinned)")

            newest = find_best_version(pid, mc, loader)
            if not newest:
                return ("failed", slug)

            if newest["id"] == current_version and not force:
                return ("skipped", slug)

            file = next((f for f in newest["files"] if f.get("primary")), newest["files"][0])

            data.update(
                {
                    "version_id": newest["id"],
                    "version_number": newest.get("version_number", "?"),
                    "file": {
                        "url": file["url"],
                        "filename": file["filename"],
                        "sha512": file["hashes"]["sha512"],
                        "sha1": file["hashes"].get("sha1"),
                        "size": file.get("size", 0),
                    },
                    "dependencies": [
                        d["project_id"]
                        for d in newest.get("dependencies", [])
                        if d.get("dependency_type") == "required"
                    ],
                }
            )

            save_json(f, data)
            return ("updated", slug)
        except Exception:
            return ("failed", f.stem)

    with spinning("Checking for updates"):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_update_one, all_files))

    updated = [slug for status, slug in results if status == "updated"]
    skipped = [slug for status, slug in results if status == "skipped"]
    failed = [slug for status, slug in results if status == "failed"]

    if updated:
        log_ok(f"Updated {len(updated)} projects: " + ", ".join(updated))
    if skipped:
        log_info("Already latest: " + ", ".join(skipped))
    if failed:
        log_warn("Failed to update: " + ", ".join(failed))


def readme():
    readme_path = BASE / "README.md"

    if not readme_path.exists():
        log_err("README.md not found in project root")
        return

    content = readme_path.read_text()

    start_tag = "<!-- AZALEA_MODLIST_START -->"
    end_tag = "<!-- AZALEA_MODLIST_END -->"

    if start_tag not in content:
        log_err("README start marker missing:")
        log_err(start_tag)
        return
    if end_tag not in content:
        log_err("README end marker missing:")
        log_err(end_tag)
        return

    entries = []

    def collect_from(dir_path, type_name):
        if not dir_path.exists():
            return
        for f in dir_path.glob("*.json"):
            try:
                data = json.loads(f.read_text())
            except Exception:
                continue

            slug = data.get("slug", "unknown")
            side = data.get("side", "?")
            version = data.get("version_number", "?")

            url = f"https://modrinth.com/project/{slug}"
            entries.append(f"| [{slug}]({url}) | {type_name} | {side} | {version} |")

    collect_from(MODS, "mod")
    collect_from(RESOURCEPACKS, "resourcepack")
    collect_from(SHADERPACKS, "shader")

    header = [
        "| Name | Type | Side | Version |",
        "|------|------|------|---------|",
    ]

    table_lines = header + sorted(entries, key=str.lower)
    table_block = "\n".join(table_lines)

    before = content.split(start_tag)[0]
    after = content.split(end_tag)[1]

    new_content = before + start_tag + "\n" + table_block + "\n" + end_tag + after

    readme_path.write_text(new_content)
    log_ok("README mod list updated")


def search(query):
    """Search Modrinth and display results, filtered by the pack's loader when available."""
    non_mod_types = ["project_type:resourcepack", "project_type:shader", "project_type:datapack"]
    all_types = ["project_type:mod"] + non_mod_types

    facet_groups = [all_types]

    if CONFIG.exists():
        try:
            loader = load_config().get("loader", "")
            if loader:
                facet_groups.append([f"categories:{loader}"] + non_mod_types)
        except Exception:
            pass

    facets = quote(json.dumps(facet_groups))
    with spinning("Searching Modrinth"):
        data = http_json(f"{API}/search?query={quote(query)}&limit=10&facets={facets}")
    hits = data.get("hits", [])

    if not hits:
        log_warn("No results found")
        return

    print()
    for i, h in enumerate(hits, 1):
        title = h.get("title") or h.get("slug")
        slug = h.get("slug", "")
        project_type = h.get("project_type", "mod")
        desc = h.get("description", "")
        downloads = h.get("downloads", 0)

        print(
            f"  {Log.BOLD}{i}){Log.RESET} {Log.CYAN}{title}{Log.RESET}"
            f"  {Log.YELLOW}({slug}){Log.RESET}  [{project_type}]"
        )
        if desc:
            print(f"     {desc[:90]}")
        print(f"     {Log.GREEN}{downloads:,} downloads{Log.RESET}")
        print()


def info(slug):
    """Display details of an installed mod/resourcepack/shader."""
    p, type_name = _resolve_installed(slug)

    if not p:
        return

    data = json.loads(p.read_text())
    pinned = data.get("pinned", False)
    explicit = data.get("explicit", True)
    deps = data.get("dependencies", [])

    id_map = _project_id_to_slug()
    dep_slugs = [id_map.get(d, d) for d in deps]

    print()
    print(f"  {Log.BOLD}{Log.CYAN}{data['slug']}{Log.RESET}")
    print(f"  {'Type':<12}: {type_name}")
    print(f"  {'Version':<12}: {data.get('version_number', '?')}")
    print(f"  {'Side':<12}: {data.get('side', '?')}")
    print(f"  {'Explicit':<12}: {explicit}")
    print(f"  {'Pinned':<12}: {pinned}")
    if dep_slugs:
        print(f"  {'Dependencies':<12}: {', '.join(dep_slugs)}")
    print(f"  {'URL':<12}: https://modrinth.com/project/{data['slug']}")
    print()


def pin_mod(slug):
    """Lock a mod to its current version, skipping it during updates."""
    p, _ = _resolve_installed(slug)
    if not p:
        return
    slug = p.stem
    data = json.loads(p.read_text())
    data["pinned"] = True
    save_json(p, data)
    log_ok(f"Pinned {slug} at {data.get('version_number', '?')}")


def unpin_mod(slug):
    """Remove the pin from a mod so it can be updated again."""
    p, _ = _resolve_installed(slug)
    if not p:
        return
    slug = p.stem
    data = json.loads(p.read_text())
    if not data.get("pinned"):
        log_info(f"{slug} is not pinned")
        return
    del data["pinned"]
    save_json(p, data)
    log_ok(f"Unpinned {slug}")


def list_installed():
    """List all installed mods, resource packs, and shaders."""
    rows = []
    for dir_path, type_name in _ALL_CONTENT_DIRS:
        if not dir_path.exists():
            continue
        for f in sorted(dir_path.glob("*.json")):
            try:
                d = json.loads(f.read_text())
            except Exception:
                continue
            flags = []
            if d.get("pinned"):
                flags.append("pinned")
            if not d.get("explicit", True):
                flags.append("dep")
            flag_str = f"  [{', '.join(flags)}]" if flags else ""
            rows.append(
                (
                    d.get("slug", f.stem),
                    type_name,
                    d.get("side", "?"),
                    d.get("version_number", "?"),
                    flag_str,
                )
            )

    if not rows:
        log_warn("Nothing installed")
        return

    for slug, type_name, side, version, flag_str in rows:
        print(
            f"  {Log.BOLD}{Log.CYAN}{slug}{Log.RESET}"
            f"  {Log.YELLOW}{version}{Log.RESET}"
            f"  [{type_name} · {side}]{flag_str}"
        )
