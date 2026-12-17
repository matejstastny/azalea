"""Modrinth API: project search, resolution, and version finding."""

import sys
from urllib.error import HTTPError
from urllib.parse import quote, unquote, urlparse
from urllib.request import urlopen

from azalea.config import API, MODS
from azalea.log import Log, clear_lines, log_err, log_info, log_ok, log_warn, spinning
from azalea.minecraft import mc_version_matches
from azalea.util import http_json

# Maps installed mod slugs → the Modrinth loader name they provide for shaders.
# Only loaders whose corresponding mod is actually installed will be accepted.
_SHADER_LOADER_MODS = {
    "iris": "iris",
    "oculus": "iris",  # Forge port of Iris, exposes the same "iris" loader tag
    "optifabric": "optifine",
}

# path segments modrinth.com uses before a project slug
_PROJECT_PATH_TYPES = {
    "mod",
    "mods",
    "plugin",
    "plugins",
    "datapack",
    "datapacks",
    "resourcepack",
    "resourcepacks",
    "shader",
    "shaders",
    "modpack",
    "modpacks",
    "project",
}

_MODRINTH_HOSTS = {"modrinth.com", "api.modrinth.com"}


def _installed_shader_loaders() -> set:
    """Return the set of shader loader names present in the pack's mods/ directory."""
    active = set()
    for slug, loader_name in _SHADER_LOADER_MODS.items():
        if (MODS / f"{slug}.json").exists():
            active.add(loader_name)
    return active


def parse_modrinth_url(value: str) -> tuple[str, str | None] | None:
    """Parse a Modrinth link into (slug, version).

    Returns None when the input is not a Modrinth project link. `version` is the version
    id or number when the link points at one specific version, otherwise None. Handles
    links with or without a scheme, with trailing pages (/gallery, /versions) and with
    query strings or fragments.
    """
    text = value.strip()
    if "modrinth.com" not in text.lower():
        return None

    if "://" not in text:
        text = f"https://{text}"

    parsed = urlparse(text)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host not in _MODRINTH_HOSTS:
        return None

    parts = [p for p in parsed.path.split("/") if p]
    # api.modrinth.com links carry an API version first, e.g. /v2/project/sodium
    if parts and len(parts[0]) > 1 and parts[0][0] == "v" and parts[0][1:].isdigit():
        parts = parts[1:]

    if len(parts) < 2 or parts[0].lower() not in _PROJECT_PATH_TYPES:
        return None

    slug = unquote(parts[1])
    version = None
    if len(parts) >= 4 and parts[2].lower() in ("version", "versions"):
        version = unquote(parts[3])

    return slug, version


def lookup_project(slug):
    """Fetch a project by slug or id. Returns None when it does not exist."""
    try:
        return http_json(f"{API}/project/{quote(slug, safe='')}")
    except HTTPError as e:
        if e.code == 404:
            return None
        raise


def find_project(identifier):
    """Resolve a slug, project id, or Modrinth link to a project. None when not found.

    Never prompts, so it is safe to use for probing whether an argument names a project.
    """
    parsed = parse_modrinth_url(identifier)
    return lookup_project(parsed[0] if parsed else identifier)


def search_hits(query, limit=10):
    """Return raw Modrinth search hits for an installable project query."""
    facets = quote(
        '[["project_type:mod","project_type:resourcepack","project_type:shader","project_type:datapack"]]'
    )
    with spinning("Searching Modrinth"):
        data = http_json(f"{API}/search?query={quote(query)}&limit={limit}&facets={facets}")
    return data.get("hits", [])


def prompt_select(hits):
    """Ask the user to pick one of the search hits. Returns None if cancelled."""
    log_info("Select a project:")
    printed_lines = 1
    for i, h in enumerate(hits, 1):
        title = h.get("title") or h.get("slug")
        desc = (h.get("description", "") or "")[:80]
        downloads = h.get("downloads", 0)
        print(f"  {Log.BOLD}{i}){Log.RESET} {Log.CYAN}{title}{Log.RESET}")
        printed_lines += 1
        if desc:
            print(f"     {desc}")
            printed_lines += 1
        print(f"     {Log.GREEN}{downloads:,} downloads{Log.RESET}")
        printed_lines += 1

    while True:
        choice = input("Enter number (or press Enter to cancel): ").strip()
        if not choice:
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(hits):
            selected = hits[int(choice) - 1]
            title = selected.get("title") or selected.get("slug")

            clear_lines(printed_lines + 1)

            log_ok(f"Selected: {title}")
            return selected
        log_warn("Invalid selection.")


def search_projects(query):
    """Search Modrinth and interactively ask the user to choose."""
    hits = search_hits(query)

    if not hits:
        log_warn("No matching projects found")
        return None

    return prompt_select(hits)


def resolve_project(user_input):
    parsed = parse_modrinth_url(user_input)
    slug = parsed[0] if parsed else user_input

    project = lookup_project(slug)
    if project:
        return project

    if parsed:
        log_err(f"No Modrinth project named '{slug}'")
        sys.exit(1)

    result = search_projects(slug)
    if not result:
        log_err("No project selected")
        sys.exit(1)

    return http_json(f"{API}/project/{result['project_id']}")


def find_version(project_id, ref):
    """Fetch one specific version by id or version number. None when it does not exist."""
    try:
        return http_json(f"{API}/project/{project_id}/version/{quote(ref, safe='')}")
    except HTTPError as e:
        if e.code == 404:
            return None
        raise


def find_best_version(project_id, mc, loader):
    versions = http_json(f"{API}/project/{project_id}/version")
    shader_loaders = _installed_shader_loaders()
    matches = [
        v
        for v in versions
        if mc_version_matches(mc, v.get("game_versions", []))
        and (
            not v.get("loaders")
            or loader in v.get("loaders", [])
            or "minecraft" in v.get("loaders", [])
            or "datapack" in v.get("loaders", [])
            or bool(shader_loaders & set(v.get("loaders", [])))
        )
    ]
    if not matches:
        return None
    return matches[0]


def download_content(version_id, directory):
    """Download a mod/resourcepack/shader from Modrinth and save it."""
    data = http_json(f"{API}/version/{version_id}")
    files = data.get("files", [])

    if not files:
        log_warn("No files found in version")
        return None

    f = next((item for item in files if item.get("primary")), files[0])
    filename = f.get("filename") or f"{version_id}.bin"
    url = f.get("url")

    if url:
        try:
            with spinning(f"Downloading {filename}"):
                with urlopen(url) as response:
                    content = response.read()

            directory.mkdir(parents=True, exist_ok=True)
            save_path = directory / filename
            save_path.write_bytes(content)
            log_ok(f"Downloaded: {filename}")
            return str(save_path)
        except HTTPError as e:
            log_err(f"Download failed: HTTP {e.code}")
            return None
        except Exception as e:
            log_err(f"Download failed: {e}")
            return None

    log_warn("Download URL not found")
    return None
