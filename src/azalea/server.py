"""Server management: build, update, diff, start, info, logs, pin, unpin."""

import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen

from azalea.config import API, BASE, SERVER_OVERRIDES, SHARED_OVERRIDES
from azalea.log import Log, log_err, log_info, log_ok, log_warn, spinning
from azalea.minecraft import get_latest_fabric_installer_version, neoforge_installer_url
from azalea.modrinth import download_content, find_best_version
from azalea.util import download_file, http_json, save_json

GITHUB_API = "https://api.github.com"
SERVER_CONFIG_FILE = "azalea-server.json"
SERVER_LOADERS = ("fabric", "neoforge")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_server_config():
    """Load azalea-server.json from the current working directory."""
    server_config_path = Path(".") / SERVER_CONFIG_FILE
    if not server_config_path.exists():
        log_err("Not an azalea server. Run `azalea server init <source>`")
        sys.exit(1)
    return json.loads(server_config_path.read_text())


def _parse_source(source):
    """Return ("github", {owner, repo, tag}) or ("local", {path}).

    GitHub URL format: https://github.com/owner/repo[@tag]
    """
    if "github.com" in source:
        tag = None
        clean = source.strip()
        if clean.startswith("https://"):
            path_part = clean[len("https://") :]
            if "@" in path_part:
                idx = path_part.index("@")
                tag = path_part[idx + 1 :] or None
                path_part = path_part[:idx]
            clean = "https://" + path_part
        clean = clean.rstrip("/").removesuffix(".git")
        if "github.com/" in clean:
            repo_part = clean.split("github.com/", 1)[1]
        else:
            repo_part = clean.split("github.com:", 1)[1]
        parts = repo_part.split("/")
        if len(parts) < 2:
            log_err(f"Cannot parse owner/repo from: {source}")
            sys.exit(1)
        return "github", {"owner": parts[0], "repo": parts[1], "tag": tag}
    else:
        return "local", {"path": Path(source).resolve()}


def _github_release(owner, repo, tag):
    """Fetch release JSON from GitHub API. tag=None means latest."""
    if tag:
        url = f"{GITHUB_API}/repos/{owner}/{repo}/releases/tags/{tag}"
    else:
        url = f"{GITHUB_API}/repos/{owner}/{repo}/releases/latest"
    req = Request(
        url,
        headers={"User-Agent": "azalea/0.1", "Accept": "application/vnd.github.v3+json"},
    )
    try:
        with urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode())
    except Exception as e:
        log_err(f"Failed to fetch release from GitHub: {e}")
        sys.exit(1)


def _latest_release_tag(owner, repo):
    """Latest release tag for a repo, or None if it cannot be resolved."""
    try:
        req = Request(
            f"{GITHUB_API}/repos/{owner}/{repo}/releases/latest",
            headers={"User-Agent": "azalea/0.1", "Accept": "application/vnd.github.v3+json"},
        )
        with urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode()).get("tag_name")
    except Exception:
        return None


def _extract_preserving_mode(zip_file, dest):
    """Extract a zip, keeping the Unix permission bits.

    zipfile.extractall() drops them, which silently strips the executable bit
    off anything a pack ships in overrides (post-build hooks, for one).
    """
    for info in zip_file.infolist():
        path = zip_file.extract(info, dest)
        mode = info.external_attr >> 16
        if mode and not info.is_dir():
            os.chmod(path, mode & 0o7777)


def _ensure_executable(path):
    """Add the executable bit wherever the file is already readable.

    Belt and braces for _extract_preserving_mode. A zip built on Windows, or by
    anything that writes entries with writestr, carries no Unix mode at all, so
    the mode-preserving extract has nothing to restore and a hook lands 0644.
    """
    mode = path.stat().st_mode
    path.chmod(mode | ((mode & 0o444) >> 2))


def _download_pack_github(owner, repo, tag, tmp):
    """Download + extract the pack source from GitHub. Returns (pack_root, release_tag)."""
    release = _github_release(owner, repo, tag)
    release_tag = release.get("tag_name", tag or "latest")
    zipball_url = release.get("zipball_url") or (
        f"https://github.com/{owner}/{repo}/archive/refs/tags/{release_tag}.zip"
    )

    with spinning(f"Downloading {owner}/{repo} @ {release_tag}"):
        req = Request(zipball_url, headers={"User-Agent": "azalea/0.1"})
        with urlopen(req, timeout=60) as r:
            content = r.read()

    extract_dir = Path(tmp) / "pack_source"
    extract_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        _extract_preserving_mode(z, extract_dir)

    # GitHub zipball has one top-level dir like "owner-repo-abc1234/"
    subdirs = [d for d in extract_dir.iterdir() if d.is_dir()]
    if len(subdirs) == 1:
        pack_root = subdirs[0]
    else:
        pack_root = next((d for d in subdirs if (d / "azalea.json").exists()), extract_dir)

    return pack_root, release_tag


def _required_dependency_ids(version_id, dependency_entries=None):
    if dependency_entries is None:
        try:
            dependency_entries = http_json(f"{API}/version/{version_id}").get("dependencies", [])
        except Exception:
            return []
    return [
        dep["project_id"]
        for dep in dependency_entries
        if dep.get("dependency_type") == "required" and dep.get("project_id")
    ]


def _collect_server_mods(pack_root):
    """Return {slug: version_number} for server-side mods plus required deps."""
    cfg_path = pack_root / "azalea.json"
    if not cfg_path.exists():
        return {}

    try:
        cfg = json.loads(cfg_path.read_text())
    except Exception:
        return {}

    mc = cfg.get("minecraft_version")
    loader = cfg.get("loader")
    mods = {}
    seen_projects = set()
    processing_projects = set()

    def _collect_project(project_id, version_id=None):
        if project_id in seen_projects or project_id in processing_projects:
            return

        processing_projects.add(project_id)
        try:
            try:
                project = http_json(f"{API}/project/{project_id}")
            except Exception:
                return

            slug = project.get("slug", project_id)

            if version_id:
                try:
                    version = http_json(f"{API}/version/{version_id}")
                except Exception:
                    return
            else:
                with spinning(f"Checking {slug}"):
                    version = find_best_version(project_id, mc, loader)
                if not version:
                    return

            seen_projects.add(project_id)
            mods[slug] = version.get("version_number", "?")

            for dep_project_id in _required_dependency_ids(
                version["id"], version.get("dependencies")
            ):
                _collect_project(dep_project_id)
        finally:
            processing_projects.discard(project_id)

    mods_dir = pack_root / "mods"
    if mods_dir.exists():
        for f in mods_dir.glob("*.json"):
            try:
                data = json.loads(f.read_text())
                if data.get("side") not in ("server", "both"):
                    continue
                _collect_project(data["project_id"], data.get("version_id"))
            except Exception:
                pass
    return mods


def _required_java_major(jar_path):
    """Infer required Java major from class file versions inside a jar."""
    max_class_major = None
    try:
        with zipfile.ZipFile(jar_path) as jar:
            for name in jar.namelist():
                if not name.endswith(".class"):
                    continue
                with jar.open(name) as f:
                    header = f.read(8)
                if len(header) < 8 or header[:4] != b"\xca\xfe\xba\xbe":
                    continue
                class_major = int.from_bytes(header[6:8], "big")
                if max_class_major is None or class_major > max_class_major:
                    max_class_major = class_major
    except Exception:
        return None

    if max_class_major is None:
        return None

    return max_class_major - 44


def _required_java_major_from_minecraft_version(mc_version):
    """Resolve required Java major from Mojang version metadata."""
    if not mc_version:
        return None

    manifest_urls = [
        "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json",
        "https://launchermeta.mojang.com/mc/game/version_manifest_v2.json",
    ]

    for manifest_url in manifest_urls:
        try:
            req = Request(manifest_url, headers={"User-Agent": "azalea/0.1"})
            with urlopen(req) as r:
                manifest = json.loads(r.read().decode())

            versions = manifest.get("versions", [])
            entry = next((v for v in versions if str(v.get("id")) == str(mc_version)), None)
            if not entry or not entry.get("url"):
                continue

            req2 = Request(entry["url"], headers={"User-Agent": "azalea/0.1"})
            with urlopen(req2) as r:
                version_meta = json.loads(r.read().decode())

            java_version = version_meta.get("javaVersion", {})
            major = java_version.get("majorVersion")
            if isinstance(major, int):
                return major
        except Exception:
            continue

    return None


def _current_java_major(java_bin):
    """Return installed Java major version for the selected java executable."""
    try:
        proc = subprocess.run([java_bin, "-version"], capture_output=True, text=True, check=False)
    except Exception:
        return None

    output = (proc.stderr or "") + "\n" + (proc.stdout or "")
    m = re.search(r'"([0-9][0-9._+]*)"', output)
    if not m:
        return None

    v = m.group(1)
    first = v.split(".")[0]
    if first == "1":
        parts = v.split(".")
        if len(parts) > 1 and parts[1].isdigit():
            return int(parts[1])
        return None
    if first.isdigit():
        return int(first)
    return None


_DEFAULT_RUN = {
    "ram": "4G",
    "java_bin": "java",
    "jvm_args": [],
    "game_args": ["nogui"],
    "jar_name": "server.jar",
}


def _pack_relative_path(config_path):
    try:
        return config_path.resolve().relative_to(BASE.resolve())
    except Exception:
        return config_path


def _apply_overrides(pack_root, server_dir):
    """Copy configured shared/server overrides into server_dir."""
    for src_path in (_pack_relative_path(SHARED_OVERRIDES), _pack_relative_path(SERVER_OVERRIDES)):
        src = pack_root / src_path
        if src.exists():
            for file in src.rglob("*"):
                if file.is_file():
                    rel = file.relative_to(src)
                    dest = server_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file, dest)
                    if dest.suffix == ".sh":
                        _ensure_executable(dest)


def _ensure_fabric_api(mod_versions, mods_dir, mc, loader):
    """Ensure a compatible Fabric API is present in the server mods directory."""
    if "fabric-api" in mod_versions:
        return

    log_info("Fabric API missing from pack mods; installing it for server compatibility")
    try:
        project = http_json(f"{API}/project/fabric-api")
    except Exception as e:
        log_err(f"Failed to resolve fabric-api project: {e}")
        sys.exit(1)

    with spinning("Resolving fabric-api version"):
        version = find_best_version(project["id"], mc, loader)
    if not version:
        log_err(f"No compatible fabric-api version for Minecraft {mc} / {loader}")
        sys.exit(1)

    if not download_content(version["id"], mods_dir):
        log_err("Failed to download required fabric-api")
        sys.exit(1)

    mod_versions["fabric-api"] = version.get("version_number", "?")


def _download_server_mods(pack_root, mods_dir, mc, loader):
    """Download server-side mods declared in the pack and their required deps."""
    mod_versions = {}
    seen_projects = set()
    processing_projects = set()

    def _download_project(project_id, version_id=None):
        if project_id in seen_projects or project_id in processing_projects:
            return

        processing_projects.add(project_id)
        try:
            try:
                project = http_json(f"{API}/project/{project_id}")
            except Exception as e:
                log_warn(f"Skipped dependency {project_id}: {e}")
                return

            slug = project.get("slug", project_id)

            if version_id:
                try:
                    version = http_json(f"{API}/version/{version_id}")
                except Exception as e:
                    log_warn(f"Skipped {slug}: {e}")
                    return
            else:
                with spinning(f"Resolving {slug}"):
                    version = find_best_version(project_id, mc, loader)
                if not version:
                    log_warn(f"No compatible version for dependency {slug}")
                    return

            if not download_content(version["id"], mods_dir):
                return

            seen_projects.add(project_id)
            mod_versions[slug] = version.get("version_number", "?")

            for dep_project_id in _required_dependency_ids(
                version["id"], version.get("dependencies")
            ):
                _download_project(dep_project_id)
        finally:
            processing_projects.discard(project_id)

    mods_src = pack_root / "mods"
    if mods_src.exists():
        for f in mods_src.glob("*.json"):
            try:
                data = json.loads(f.read_text())
                if data.get("side") not in ("server", "both"):
                    continue
                _download_project(data["project_id"], data.get("version_id"))
            except Exception as e:
                log_warn(f"Skipped {f.stem}: {e}")

    return mod_versions


def _neoforge_args_file(server_dir, loader_version):
    """Path to the arg file the NeoForge installer generates for launching."""
    return (
        server_dir
        / "libraries"
        / "net"
        / "neoforged"
        / "neoforge"
        / loader_version
        / "unix_args.txt"
    )


def _install_fabric_server(server_dir, mc, loader_version):
    """Download the Fabric launch jar as server.jar."""
    installer_version = get_latest_fabric_installer_version()
    if not installer_version:
        log_err("Could not resolve Fabric installer version")
        sys.exit(1)

    fabric_url = (
        f"https://meta.fabricmc.net/v2/versions/loader"
        f"/{mc}/{loader_version}/{installer_version}/server/jar"
    )
    with spinning(f"Downloading Fabric {loader_version} server jar"):
        result = download_file(fabric_url, server_dir / "server.jar")
    if not result:
        log_err("Failed to download server jar")
        sys.exit(1)
    log_ok("Downloaded server.jar")


def _install_neoforge_server(server_dir, loader_version):
    """Run the NeoForge installer, which lays down libraries/ and the launch arg files.

    NeoForge has no single server jar, it is started from an arg file instead.
    """
    installer = server_dir / f"neoforge-{loader_version}-installer.jar"

    with spinning(f"Downloading NeoForge {loader_version} installer"):
        result = download_file(neoforge_installer_url(loader_version), installer)
    if not result:
        log_err(f"Failed to download the NeoForge {loader_version} installer")
        sys.exit(1)

    with spinning(f"Installing NeoForge {loader_version} server"):
        proc = subprocess.run(
            ["java", "-jar", installer.name, "--installServer"],
            cwd=server_dir,
            capture_output=True,
            text=True,
        )

    installer.unlink(missing_ok=True)
    (server_dir / f"{installer.name}.log").unlink(missing_ok=True)

    if proc.returncode != 0:
        log_err(f"NeoForge installer failed (exit {proc.returncode})")
        for line in (proc.stdout + proc.stderr).strip().splitlines()[-10:]:
            log_err(f"  {line}")
        sys.exit(1)

    if not _neoforge_args_file(server_dir, loader_version).exists():
        log_err("NeoForge installer finished but left no unix_args.txt behind")
        sys.exit(1)

    log_ok(f"Installed NeoForge {loader_version} server")


def _build(pack_root, source, installed_tag, accept_eula):
    """Core build: download mods + jar, apply overrides, write server config."""
    cfg_path = pack_root / "azalea.json"
    if not cfg_path.exists():
        log_err("azalea.json not found in source")
        sys.exit(1)
    cfg = json.loads(cfg_path.read_text())
    mc = cfg["minecraft_version"]
    loader = cfg["loader"]
    loader_version = cfg["loader_version"]

    log_info(f"MC {mc}  ·  {loader} {loader_version}")

    # checked up front: everything below this deletes and rewrites the server dir
    if loader not in SERVER_LOADERS:
        log_err(f"Server build does not support the {loader} loader yet")
        log_info(f"Supported loaders: {', '.join(SERVER_LOADERS)}")
        sys.exit(1)

    server_dir = Path(".")
    server_dir.mkdir(parents=True, exist_ok=True)
    mods_dir = server_dir / "mods"
    if mods_dir.exists():
        shutil.rmtree(mods_dir)
    mods_dir.mkdir()

    # Download server-side mods
    mod_versions = _download_server_mods(pack_root, mods_dir, mc, loader)

    if loader == "fabric":
        _ensure_fabric_api(mod_versions, mods_dir, mc, loader)
    log_ok(f"Downloaded {len(mod_versions)} server mods")

    if loader == "fabric":
        _install_fabric_server(server_dir, mc, loader_version)
    else:
        _install_neoforge_server(server_dir, loader_version)

    # Overrides from pack
    _apply_overrides(pack_root, server_dir)

    # EULA
    if accept_eula:
        (server_dir / "eula.txt").write_text("eula=true\n")
        log_info("eula.txt written (EULA accepted)")

    # Preserve existing run config so user edits survive updates
    existing_run = {}
    existing_server_config_path = server_dir / SERVER_CONFIG_FILE
    if existing_server_config_path.exists():
        try:
            existing_run = json.loads(existing_server_config_path.read_text()).get("run", {})
        except Exception:
            pass

    # Server config file
    server_config = {
        "source": source,
        "pinned_tag": None,
        "installed_tag": installed_tag,
        "pack": {
            "name": cfg.get("name", ""),
            "version": cfg.get("version", ""),
            "minecraft_version": mc,
            "loader": loader,
            "loader_version": loader_version,
        },
        "mods": mod_versions,
        "run": existing_run if existing_run else dict(_DEFAULT_RUN),
    }
    save_json(server_dir / SERVER_CONFIG_FILE, server_config)
    log_ok(f"Server built → {server_dir}")

    post_build = server_config["run"].get("post_build")
    if post_build:
        log_info(f"Running post-build script: {post_build}")
        result = subprocess.run(post_build, shell=True, cwd=server_dir)
        if result.returncode == 126:
            log_err(f"Post-build script is not executable: {post_build}")
        elif result.returncode == 127:
            log_err(f"Post-build script not found: {post_build}")
        elif result.returncode != 0:
            log_warn(f"Post-build script exited with code {result.returncode}")
        else:
            log_ok("Post-build script completed")


# ---------------------------------------------------------------------------
# Public commands
# ---------------------------------------------------------------------------


def server_init(source):
    """Build a server from a GitHub URL or local pack directory."""
    s_type, s_data = _parse_source(source)

    # Normalize stored source: strip @tag from URL, tag goes into pinned_tag if specified
    if s_type == "github":
        stored_source = f"https://github.com/{s_data['owner']}/{s_data['repo']}"
        url_tag = s_data.get("tag")
    else:
        stored_source = str(s_data["path"])
        url_tag = None

    with tempfile.TemporaryDirectory() as tmp:
        if s_type == "github":
            pack_root, release_tag = _download_pack_github(
                s_data["owner"], s_data["repo"], url_tag, tmp
            )
        else:
            pack_root = s_data["path"]
            release_tag = None

        _build(pack_root, stored_source, release_tag, accept_eula=True)

    # Auto-pin when a specific tag was given in the URL
    if url_tag:
        server_config_path = Path(".") / SERVER_CONFIG_FILE
        server_config = json.loads(server_config_path.read_text())
        server_config["pinned_tag"] = url_tag
        save_json(server_config_path, server_config)
        log_info(f"Pinned to {url_tag}")


def server_update():
    """Re-build the server using the stored source (respects pinned_tag)."""
    server_config = _load_server_config()
    source = server_config["source"]
    pinned_tag = server_config.get("pinned_tag")

    s_type, s_data = _parse_source(source)
    if pinned_tag:
        s_data["tag"] = pinned_tag

    with tempfile.TemporaryDirectory() as tmp:
        if s_type == "github":
            pack_root, release_tag = _download_pack_github(
                s_data["owner"], s_data["repo"], s_data.get("tag"), tmp
            )
        else:
            pack_root = s_data["path"]
            release_tag = None

        if release_tag and release_tag == server_config.get("installed_tag"):
            if not pinned_tag:
                log_ok(f"Already on latest ({release_tag})")
                return

            log_ok(f"Already built at pinned tag ({pinned_tag})")
            latest = (
                _latest_release_tag(s_data["owner"], s_data["repo"]) if s_type == "github" else None
            )
            if latest and latest != pinned_tag:
                log_warn(f"Newer release available: {latest}")
                log_info("Run `azalea server unpin` to follow the latest release")
            return

        _build(pack_root, source, release_tag, accept_eula=False)

    # Restore pinned_tag (overwritten by _build)
    if pinned_tag:
        server_config_path = Path(".") / SERVER_CONFIG_FILE
        updated_server_config = json.loads(server_config_path.read_text())
        updated_server_config["pinned_tag"] = pinned_tag
        save_json(server_config_path, updated_server_config)


def server_diff():
    """Preview what server_update would change, without applying it."""
    server_config = _load_server_config()
    source = server_config["source"]
    pinned_tag = server_config.get("pinned_tag")

    s_type, s_data = _parse_source(source)
    if pinned_tag:
        s_data["tag"] = pinned_tag

    with tempfile.TemporaryDirectory() as tmp:
        if s_type == "github":
            pack_root, release_tag = _download_pack_github(
                s_data["owner"], s_data["repo"], s_data.get("tag"), tmp
            )
        else:
            pack_root = s_data["path"]
            release_tag = None

        cfg_path = pack_root / "azalea.json"
        if not cfg_path.exists():
            log_err("azalea.json not found in source")
            return
        new_cfg = json.loads(cfg_path.read_text())
        new_mods = _collect_server_mods(pack_root)

    cur = server_config.get("pack", {})
    cur_mods = server_config.get("mods", {})

    ignored_mods = {"fabric-api"}
    new_mods_filtered = {k: v for k, v in new_mods.items() if k not in ignored_mods}
    cur_mods_filtered = {k: v for k, v in cur_mods.items() if k not in ignored_mods}

    title = f"{Log.BOLD}{Log.CYAN}Server diff{Log.RESET}"
    lines = [title]
    any_change = False

    def _row(label, old, new):
        nonlocal any_change
        if old != new:
            lines.append(
                f"{Log.BOLD}{label:<10}{Log.RESET}: "
                f"{Log.YELLOW}{old}{Log.RESET} → {Log.GREEN}{new}{Log.RESET}"
            )
            any_change = True

    if release_tag:
        _row("Tag", server_config.get("installed_tag", "?"), release_tag)
    _row("Pack", cur.get("version", "?"), new_cfg.get("version", "?"))
    _row("MC", cur.get("minecraft_version", "?"), new_cfg.get("minecraft_version", "?"))
    _row("Loader", cur.get("loader_version", "?"), new_cfg.get("loader_version", "?"))

    added = set(new_mods_filtered) - set(cur_mods_filtered)
    removed = set(cur_mods_filtered) - set(new_mods_filtered)
    changed = {
        s
        for s in new_mods_filtered
        if s in cur_mods_filtered and new_mods_filtered[s] != cur_mods_filtered[s]
    }

    for slug in sorted(added):
        lines.append(f"{Log.GREEN}+ {slug} {new_mods_filtered[slug]}{Log.RESET}")
        any_change = True
    for slug in sorted(removed):
        lines.append(f"{Log.RED}- {slug}{Log.RESET}")
        any_change = True
    for slug in sorted(changed):
        lines.append(
            f"{Log.CYAN}~ {slug}  {cur_mods_filtered[slug]} → {new_mods_filtered[slug]}{Log.RESET}"
        )
        any_change = True

    if not any_change:
        log_ok("Already up to date")
        return

    print("\n".join(lines))


def server_info():
    """Show current server config."""
    server_config = _load_server_config()
    pack = server_config.get("pack", {})
    pinned = server_config.get("pinned_tag")

    title = f"{Log.BOLD}{Log.CYAN}{pack.get('name', '(unnamed)')}{Log.RESET}"
    pack_version = f"{Log.GREEN}{pack.get('version', '?')}{Log.RESET}"

    tag_val = server_config.get("installed_tag") or "local"
    tag_str = f"{Log.BLUE}{tag_val}{Log.RESET}"
    if pinned:
        tag_str += f"  {Log.YELLOW}(pinned at {pinned}){Log.RESET}"

    server_dir = Path(".")
    if pack.get("loader") == "neoforge":
        launch_ok = _neoforge_args_file(server_dir, pack.get("loader_version", "")).exists()
    else:
        launch_ok = (server_dir / "server.jar").exists()
    jar_str = f"{Log.GREEN}present{Log.RESET}" if launch_ok else f"{Log.YELLOW}missing{Log.RESET}"

    source_str = f"{Log.CYAN}{server_config.get('source', '?')}{Log.RESET}"
    mc_str = f"{Log.YELLOW}{pack.get('minecraft_version', '?')}{Log.RESET}"
    loader_str = f"{Log.BLUE}{pack.get('loader', '?')} {pack.get('loader_version', '?')}{Log.RESET}"
    mods_str = f"{Log.GREEN}{len(server_config.get('mods', {}))}{Log.RESET} server mods"

    server_port = None
    props_path = server_dir / "server.properties"
    if props_path.exists():
        try:
            for raw in props_path.read_text().splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                if key.strip() == "server-port":
                    parsed_port = val.strip()
                    if parsed_port:
                        server_port = parsed_port
                    break
        except Exception:
            pass

    lan_ip = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            lan_ip = s.getsockname()[0]
    except Exception:
        pass

    if lan_ip and server_port:
        ip_value = f"{lan_ip}:{server_port}"
    elif lan_ip:
        ip_value = f"{lan_ip}:Unknown"
    elif server_port:
        ip_value = f"Unknown:{server_port}"
    else:
        ip_value = "Unknown"

    ip_str = f"{Log.CYAN}{ip_value}{Log.RESET}"

    block = (
        f"{title}  v{pack_version}\n"
        f"{Log.BOLD}Source    {Log.RESET}: {source_str}\n"
        f"{Log.BOLD}Tag       {Log.RESET}: {tag_str}\n"
        f"{Log.BOLD}MC        {Log.RESET}: {mc_str}\n"
        f"{Log.BOLD}Loader    {Log.RESET}: {loader_str}\n"
        f"{Log.BOLD}Server IP {Log.RESET}: {ip_str}\n"
        f"{Log.BOLD}Mods      {Log.RESET}: {mods_str}\n"
        f"{Log.BOLD}Jar       {Log.RESET}: {jar_str}"
    )

    print(block)


def server_status():
    """Backward-compatible alias for `server info`."""
    server_info()


def server_run():
    """Start the Minecraft server."""
    server_dir = Path(".")
    server_config = _load_server_config()
    run = {**_DEFAULT_RUN, **server_config.get("run", {})}

    pack = server_config.get("pack", {})
    loader = pack.get("loader", "fabric")

    if loader == "neoforge":
        # NeoForge ships no server jar, java reads the launch args from a file
        args_file = _neoforge_args_file(server_dir, pack.get("loader_version", ""))
        if not args_file.exists():
            log_err(f"{args_file} not found - run `azalea server update` first")
            sys.exit(1)
        launch_args = [f"@{args_file.as_posix()}"]
        launch_label = f"NeoForge {pack.get('loader_version', '?')}"
        jar = None
    else:
        jar = server_dir / run["jar_name"]
        if not jar.exists():
            log_err(f"{run['jar_name']} not found - run `azalea server build` first")
            sys.exit(1)
        launch_args = ["-jar", run["jar_name"]]
        launch_label = run["jar_name"]

    ram = run["ram"]
    java_bin = run["java_bin"]
    jvm_args = run["jvm_args"] if isinstance(run["jvm_args"], list) else run["jvm_args"].split()
    game_args = run["game_args"] if isinstance(run["game_args"], list) else run["game_args"].split()

    required_java = _required_java_major_from_minecraft_version(pack.get("minecraft_version"))
    required_source = "minecraft metadata"
    if required_java is None and jar is not None:
        required_java = _required_java_major(jar)
        required_source = "jar scan"

    current_java = _current_java_major(java_bin)

    log_info(
        "Current Java version: "
        f"{current_java if current_java is not None else 'unknown'}, "
        f"Required: {required_java if required_java is not None else 'unknown'} ({required_source})"
    )

    if required_java is not None and current_java is not None and current_java < required_java:
        log_err(f"Java {required_java}+ is required for {launch_label} (found Java {current_java})")
        sys.exit(1)
    elif required_java is None:
        log_warn("Could not detect required Java version; starting anyway")
    elif current_java is None:
        log_warn("Could not detect current Java version; starting anyway")

    cmd = [java_bin, f"-Xms{ram}", f"-Xmx{ram}"] + jvm_args + launch_args + game_args
    log_info(f"Starting {server_config.get('pack', {}).get('name', 'server')}…")
    log_info(" ".join(cmd))
    subprocess.run(cmd, cwd=server_dir)


def server_logs(lines=50):
    """Tail the server log."""
    server_dir = Path(".")
    _load_server_config()  # validate it's a server dir

    log_file = server_dir / "logs" / "latest.log"
    if not log_file.exists():
        log_warn("logs/latest.log not found - server may not have run yet")
        return

    try:
        subprocess.run(["tail", "-f", "-n", str(lines), str(log_file)])
    except KeyboardInterrupt:
        pass


def server_pin(tag):
    """Pin the server to a specific release tag."""
    server_config = _load_server_config()
    server_config["pinned_tag"] = tag
    save_json(Path(".") / SERVER_CONFIG_FILE, server_config)
    log_ok(f"Pinned to {tag}  (run `azalea server update` to apply)")


def server_unpin():
    """Remove the release pin - update will use the latest release."""
    server_config = _load_server_config()
    if not server_config.get("pinned_tag"):
        log_info("Not pinned")
        return
    old = server_config.pop("pinned_tag")
    save_json(Path(".") / SERVER_CONFIG_FILE, server_config)
    log_ok(f"Unpinned (was {old}) - will track latest release")
