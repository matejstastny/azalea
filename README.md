<div align="center">

# ✿ azalea

**A minimal CLI for managing Minecraft modpacks - powered by Modrinth**

[![Python](https://img.shields.io/badge/python-3.10+-3776AB?logo=python&logoColor=white&style=flat-square)](https://python.org)
[![License](https://img.shields.io/badge/license-MIT-22c55e?style=flat-square)](LICENSE)
[![pipx](https://img.shields.io/badge/install-pipx-0ea5e9?style=flat-square)](https://pipx.pypa.io)
[![Modrinth](https://img.shields.io/badge/modrinth-api-1bd96a?logo=modrinth&logoColor=white&style=flat-square)](https://modrinth.com)

</div>

<img src="https://github.com/matejstastny/azalea/blob/main/assets/icon.png?raw=true" alt="Azalea icon" width="20%" align="right">

## Features

- Search and install mods, resource packs, and shaders directly from Modrinth
- Automatic dependency installation and uninstallation
- Check modpack compatibility before upgrading Minecraft
- Upgrade to a new Minecraft version with a single command
- Export to `.mrpack` for use with any Modrinth-compatible launcher
- Auto-generate mod tables in your project `README`
- Build and run a Minecraft server directly from a pack source
- Turn a resource pack on for everyone in one release without resetting their settings

## Install

```bash
pipx install git+https://github.com/matejstastny/azalea.git
```

## Quick start

```bash
azalea init                                      # interactive setup
azalea init --yes                                # non-interactive, all defaults
azalea init --mc 1.21.1 --loader neoforge        # non-interactive, specific values
azalea add sodium                                # install a mod by slug or search term
azalea add sodium lithium ferrite-core           # install several at once
azalea add fabric api                            # unquoted search phrase
azalea add https://modrinth.com/mod/sodium       # install from a Modrinth link
azalea list                                      # show all installed content
azalea export                                    # build a .mrpack archive in dist/
```

## Commands

| Command | Description |
|---------|-------------|
| `azalea init` | Initialise a new pack interactively |
| `azalea init --yes` | Non-interactive init with defaults (`--mc`, `--loader`, `--name`, `--author`, `--pack-version`, `--license` to override) |
| `azalea list` | List all installed mods, resource packs, and shaders |
| `azalea add <mod>...` | Add mods, resource packs, or shaders from Modrinth. Takes slugs, search terms, or Modrinth links, several at a time. Multiple words that don't all name a project are searched as one phrase, so `azalea add fabric api` works |
| `azalea add <link>` | Add from a Modrinth URL. A link to one specific version (`/mod/sodium/version/<id>`) installs exactly that version |
| `azalea add -f <file>` | Batch install from a text file (one slug per line) |
| `azalea remove <mod>...` | Remove one or more mods and prune unused dependencies. Names don't have to be exact: close matches are resolved, and ambiguous ones are listed to pick from |
| `azalea remove -f <file>` | Batch remove from a text file (one slug per line) |
| `azalea search <query>` | Browse Modrinth without installing |
| `azalea info <mod>` | Show details of an installed mod |
| `azalea pin <mod>` | Lock a mod to its current version (skip during updates) |
| `azalea unpin <mod>` | Remove a version lock |
| `azalea update` | Update all installed content to the latest compatible versions |
| `azalea update -f` | Force re-fetch metadata even if already on latest |
| `azalea upgrade [mc]` | Upgrade the pack to a new Minecraft version |
| `azalea check [mc]` | Check compatibility of all mods against a target MC version |
| `azalea export` | Export a `.mrpack` archive to `dist/`, running any [export hooks](#export-hooks) |
| `azalea export --client` | Export client-only content (skips server-side mods) |
| `azalea readme` | Regenerate the mod table in your project `README.md` |
| `azalea prism` | Export the pack and open it in Prism Launcher (detached, nothing is printed to your shell) |
| `azalea prism --client` | Export client-only and open in Prism Launcher |
| `azalea prism --group <name>` | Import into a different Prism group (default: `z.azalea`) |

### Export hooks

`azalea.json` can run commands around an export and pull extra files into it. That lets a
pack build something at export time and ship it without committing the result.

```json
{
    "name": "mypack",
    "minecraft_version": "1.21.1",
    "export": {
        "hooks": {
            "pre": ["./build-ui-pack.sh"],
            "post": ["echo done"]
        },
        "include": [
            { "from": "build/resourcepacks", "to": "resourcepacks" }
        ]
    }
}
```

`hooks.pre` runs before anything is built, `hooks.post` after the `.mrpack` is written.
Both take a list of commands, each either a string run through the shell or a list run
directly with no shell. The working directory is the pack root, and a non-zero exit stops
the export rather than shipping something half-built.

Hooks get the pack's details in the environment: `AZALEA_PACK_NAME`, `AZALEA_PACK_VERSION`,
`AZALEA_MC_VERSION`, `AZALEA_LOADER`, `AZALEA_LOADER_VERSION`, `AZALEA_ROOT`.

`include` copies paths into the export's `overrides/`. `from` is a file, directory, or glob
relative to the pack root; `to` is where it lands inside `overrides/`. Directories are
copied whole, keeping their inner structure. Includes are applied after `overrides/shared`
and `overrides/client`, so they win a path collision. An entry that matches nothing warns;
add `"optional": true` when that is expected.

Because `azalea prism` exports first, hooks and includes apply there too.

### Resource pack changes

`options.txt` keeps the enabled resource pack list in the same file as every keybind and
video setting. Ship that file and you overwrite the lot, so a pack that wants one new
resource pack on either resets everyone's settings or leaves the pack off for everyone who
already has the file.

`options.resourcepacks` is a list of changes to that pack list, each keyed by the release
it belongs to:

```json
{
    "name": "mypack",
    "version": "1.7.0",
    "options": {
        "resourcepacks": [
            {
                "version": "1.7.0",
                "enable": ["panorama.zip"],
                "disable": ["old-panorama.zip"],
                "position": "top"
            }
        ]
    }
}
```

- `version` is the release the change ships in, and the key it is remembered by. Write the
  version you are about to release; nothing compares it against the pack's own version, so
  it is only ever an id and a sort key. Entries stay in the list for good rather than being
  deleted after the release, so somebody updating from three versions back still gets every
  change they missed, in order.
- `enable` and `disable` take pack filenames as they land in `resourcepacks/`, zipped
  (`panorama.zip`) or not (`my-pack`), with or without the `file/` prefix the game writes.
  Built-in ids pass through as they are: Minecraft's own (`vanilla`, `mod_resources`) and
  namespaced ones from mods (`continuity:default`).
- `position` is `top`, the default, for the top of the pack screen where it beats every
  other pack, or `bottom` for just above vanilla assets where everything beats it. Packs
  are placed in the order you list them, so with `top` the last one ends up highest.

Azalea compiles the list into `config/azalea/options.json` in the export and stops if
anything in `enable` does not actually ship, since a typo is otherwise silent on the
player's machine. Nothing in a launcher runs code at install time, so applying the
manifest is a client mod's job. The contract is small:

- Replay each entry whose `version` the mod has not recorded, in file order, then record
  it. Azalea writes them oldest first.
- `top` means the end of the `resourcePacks` list and `bottom` means the start, after
  `vanilla`. Options.txt stores the list lowest priority first, which is the reverse of
  what the pack screen shows.
- A pack already in the list moves to the requested position, so an entry is worth
  shipping even when the pack is already there but buried.

[trickfirecraft](https://github.com/TrickfireRobotics/minecraft)'s `tfc-packcheck` is the
reference implementation.

### Prism Launcher

`azalea prism` finds Prism on Linux (PATH or Flatpak), Windows (PATH, the registry, or the
default install directories) and macOS (`Prism Launcher.app`), then hands the pack to it and
detaches, so nothing from Prism lands in your shell.

Portable copies and unusual install locations aren't discoverable, so point `AZALEA_PRISM` at the
binary yourself:

```bash
# linux / macos
export AZALEA_PRISM=~/apps/PrismLauncher/prismlauncher
```

```powershell
# windows
setx AZALEA_PRISM "D:\PrismLauncher\prismlauncher.exe"
```

Imported instances land in a `z.azalea` group, so your dev builds stay out of the way of your
real instances. Azalea does this by seeding Prism's "group for a new instance" setting, which
the import dialog picks up and shows preselected, so you can still change it there. Pass
`--group <name>` for a different group, or `--group ""` to leave the instance ungrouped.

Prism only reads that setting at startup, so if Prism is **already open** the group won't be
preselected on that first import. Pick it in the dialog once and Prism remembers it from then on.

If your Prism data directory isn't where Azalea expects it (portable installs again), point
`AZALEA_PRISM_DIR` at the directory holding `prismlauncher.cfg`.

## Server

`azalea server` builds and manages a Fabric server from any Azalea pack hosted on GitHub (or a local path). It downloads server-side mods, installs the Fabric server jar, and applies your pack's overrides automatically.

```bash
# Build a server from a GitHub release
azalea server init https://github.com/you/your-pack

# Pin to a specific release tag
azalea server init https://github.com/you/your-pack@v1.2.0

# Start, update, and inspect
azalea server run
azalea server update
azalea server diff       # preview changes before applying
azalea server info       # show version, mods, server IP
azalea server logs       # tail logs/latest.log
```

| Command | Description |
|---------|-------------|
| `azalea server init <source>` | Build a server from a GitHub URL or local pack path |
| `azalea server update` | Rebuild the server from its stored source |
| `azalea server diff` | Preview what `update` would change |
| `azalea server run` | Start the Minecraft server |
| `azalea server info` | Show current config, mod count, and LAN address |
| `azalea server logs [-n N]` | Tail `logs/latest.log` (default: last 50 lines) |
| `azalea server pin <tag>` | Lock the server to a specific release tag |
| `azalea server unpin` | Remove the pin and track the latest release |

The source URL accepts an optional `@tag` suffix to pin on first install. Run config (RAM, JVM flags, game args) is stored in `azalea-server.json` and survives updates.

You can add a `"post_build"` field to the `run` section to run a shell script at the end of every `init` and `update`. Useful for copying extra files, restarting a service, or sending a notification:

```json
"run": {
  "post_build": "./post-build.sh"
}
```

<details>
<summary>File format</summary>

**`azalea.json`** — pack manifest stored in the project root:
```json
{
  "name": "My Pack",
  "author": "you",
  "version": "1.0.0",
  "license": "MIT",
  "minecraft_version": "1.21.4",
  "loader": "fabric",
  "loader_version": "0.16.10"
}
```

**`mods/<slug>.json`** — one file per installed project:
```json
{
  "project_id": "AANobbMI",
  "slug": "sodium",
  "version_id": "mc1.21.4-0.6.5-fabric",
  "version_number": "mc1.21.4-0.6.5+build.1",
  "side": "client",
  "file": {
    "url": "https://cdn.modrinth.com/...",
    "filename": "sodium-fabric-0.6.5+mc1.21.4.jar",
    "sha512": "...",
    "sha1": "..."
  },
  "explicit": true,
  "dependencies": []
}
```

The same structure is used for resource packs (`resourcepacks/`) and shaders (`shaderpacks/`).

**`azalea-server.json`** — written by `azalea server init`, stores source info and run config:
```json
{
  "source": "https://github.com/you/your-pack",
  "pinned_tag": null,
  "installed_tag": "v1.2.0",
  "pack": { "name": "My Pack", "minecraft_version": "1.21.4", "loader": "fabric", "loader_version": "0.16.10" },
  "mods": { "sodium": "mc1.21.4-0.6.5-fabric" },
  "run": {
    "ram": "4G",
    "java_bin": "java",
    "jvm_args": [],
    "game_args": ["nogui"],
    "jar_name": "server.jar",
    "post_build": "./post-build.sh"
  }
}
```

</details>

<div align="center">
<sub>Used by: <a href="https://github.com/matejstastny/starlight">Starlight</a> <a href="https://github.com/matejstastny/velarium">Velarium</a></sub>
</div>
