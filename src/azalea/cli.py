"""Azalea CLI entry point - argument parsing and dispatch only."""

import argparse
import sys

from azalea.commands import (
    check,
    export,
    info,
    init,
    install_from_file,
    install_modpack,
    install_mods,
    list_installed,
    pin_mod,
    readme,
    remove_from_file,
    remove_mods,
    search,
    unpin_mod,
    update_all,
    upgrade,
)
from azalea.log import log_err, print_version
from azalea.minecraft import SUPPORTED_LOADERS
from azalea.prism import prism_import
from azalea.server import (
    server_diff,
    server_info,
    server_init,
    server_logs,
    server_pin,
    server_run,
    server_unpin,
    server_update,
)


def main():
    p = argparse.ArgumentParser(prog="azalea")
    sub = p.add_subparsers(dest="cmd")

    p.add_argument(
        "-v",
        "--version",
        action="store_true",
        help="Show version information and exit",
    )

    ini = sub.add_parser("init", help="Initialise a new pack in the current directory")
    ini.add_argument("-y", "--yes", action="store_true", help="Non-interactive, use defaults")
    ini.add_argument("--name", help="Pack name (default: My Pack)")
    ini.add_argument("--author", help="Author")
    ini.add_argument(
        "--pack-version", dest="pack_version", default=None, help="Pack version (default: 0.1.0)"
    )
    ini.add_argument("--license", dest="pack_license", help="License")
    ini.add_argument("--mc", help="Minecraft version or 'latest' (default: latest)")
    ini.add_argument("--loader", choices=SUPPORTED_LOADERS, help="Mod loader (default: fabric)")

    sub.add_parser("list", help="List installed mods, resource packs, and shaders")

    a = sub.add_parser("add", help="Add a Modrinth mod")
    a.add_argument(
        "mods",
        nargs="*",
        metavar="MOD",
        help=(
            "Mod name, slug, or Modrinth link. Several can be given at once; "
            "if they don't all name a project they are searched as one phrase"
        ),
    )
    a.add_argument(
        "-f",
        "--file",
        help="Install mods from file (one per line)",
    )
    a.add_argument(
        "-m",
        "--modpack",
        help="Install every mod, resourcepack, and shader from a Modrinth modpack",
    )

    r = sub.add_parser("remove", help="Remove installed mods")
    r.add_argument(
        "mods",
        nargs="*",
        metavar="MOD",
        help="Mod name or slug; several can be given at once, and close matches are accepted",
    )
    r.add_argument(
        "-f",
        "--file",
        help="Remove mods listed in file (one per line)",
    )

    c = sub.add_parser("check", help="Check if the modpack is compatible with a Minecraft version")
    c.add_argument(
        "mc", nargs="?", help="Target Minecraft version (defaults to current pack version)"
    )

    exp = sub.add_parser(
        "export",
        help="Export a .mrpack to dist/ (presets: overrides/presets/*.txt -> overrides/options.txt)",
    )
    exp.add_argument(
        "-c",
        "--client",
        action="store_true",
        help=(
            "Export client-side content only (skip server-side mods). "
            "When using presets: place <preset-name>.txt files in overrides/presets; "
            "their contents will be used as overrides/options.txt inside each preset .mrpack."
        ),
    )
    sub.add_parser("readme", help="Update README.md mod table")

    upd = sub.add_parser("update", help="Update all installed content to latest versions")
    upd.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Force refresh metadata even if already on latest version",
    )

    u = sub.add_parser(
        "upgrade",
        help="Upgrade the modpack to latest or specified Minecraft version",
    )
    u.add_argument(
        "mc",
        nargs="?",
        help="Target Minecraft version (defaults to latest release)",
    )
    u.add_argument(
        "--loader",
        action="store_true",
        help="Only upgrade the mod loader version, keep the current Minecraft version",
    )

    s = sub.add_parser("search", help="Search Modrinth for mods, resourcepacks, or shaders")
    s.add_argument("query", nargs="+", help="Search query")

    i = sub.add_parser("info", help="Display details of an installed mod")
    i.add_argument("slug", help="Mod name or slug")

    pin = sub.add_parser("pin", help="Lock a mod to its current version (skip during updates)")
    pin.add_argument("slug", help="Mod name or slug")

    unpin = sub.add_parser("unpin", help="Remove a pin from a mod")
    unpin.add_argument("slug", help="Mod name or slug")

    prism = sub.add_parser("prism", help="Export the pack and open it in Prism Launcher")
    prism.add_argument(
        "-c",
        "--client",
        action="store_true",
        help="Export client-side content only (skips server-side mods)",
    )
    prism.add_argument(
        "--tag",
        default="azalea-dev",
        metavar="TAG",
        help="Label appended to the instance name in Prism (default: azalea-dev)",
    )
    prism.add_argument(
        "--group",
        default="z.azalea",
        metavar="GROUP",
        help=(
            "Prism instance group to import into, created if missing "
            "(default: z.azalea; pass an empty string to leave it ungrouped)"
        ),
    )

    sv = sub.add_parser("server", help="Manage a Minecraft server built from an Azalea pack")
    sv_sub = sv.add_subparsers(dest="server_cmd")

    si = sv_sub.add_parser("init", help="Init a server from a pack source")
    si.add_argument(
        "source",
        help="GitHub URL (https://github.com/owner/repo[@tag]) or local path",
    )

    sv_sub.add_parser("update", help="Update the server from its stored source")
    sv_sub.add_parser("diff", help="Preview changes without applying them")
    sv_sub.add_parser("run", help="Run the server")
    sv_sub.add_parser("info", help="Show current server config")

    slogs = sv_sub.add_parser("logs", help="Tail the server log")
    slogs.add_argument(
        "-n",
        "--lines",
        type=int,
        default=50,
        help="Number of lines to show (default: 50)",
    )

    spin = sv_sub.add_parser("pin", help="Pin the server to a specific release tag")
    spin.add_argument("tag", help="Release tag to pin to (e.g. v1.2.0)")

    sv_sub.add_parser("unpin", help="Remove the release pin, track latest")

    args = p.parse_args()

    try:
        if args.version:
            print_version()
        elif args.cmd == "init":
            init(
                yes=args.yes,
                name=args.name,
                author=args.author,
                pack_version=args.pack_version,
                pack_license=args.pack_license,
                mc=args.mc,
                loader=args.loader,
            )
        elif args.cmd == "list":
            list_installed()
        elif args.cmd == "add":
            if args.file:
                install_from_file(args.file)
            elif args.modpack:
                install_modpack(args.modpack)
            elif args.mods:
                install_mods(args.mods)
            else:
                log_err("Provide a mod name, link, -f <file>, or --modpack <slug>")
                sys.exit(1)
        elif args.cmd == "remove":
            if args.file:
                remove_from_file(args.file)
            elif args.mods:
                remove_mods(args.mods)
            else:
                log_err("Provide one or more mod slugs, or use -f <file>")
                sys.exit(1)
        elif args.cmd == "check":
            check(args.mc)
        elif args.cmd == "export":
            export(client_only=args.client)
        elif args.cmd == "readme":
            readme()
        elif args.cmd == "update":
            update_all(force=getattr(args, "force", False))
        elif args.cmd == "upgrade":
            upgrade(args.mc, loader_only=args.loader)
        elif args.cmd == "search":
            search(" ".join(args.query))
        elif args.cmd == "info":
            info(args.slug)
        elif args.cmd == "pin":
            pin_mod(args.slug)
        elif args.cmd == "unpin":
            unpin_mod(args.slug)
        elif args.cmd == "prism":
            prism_import(client_only=args.client, tag=args.tag, group=args.group)
        elif args.cmd == "server":
            if args.server_cmd == "init":
                server_init(args.source)
            elif args.server_cmd == "update":
                server_update()
            elif args.server_cmd == "diff":
                server_diff()
            elif args.server_cmd == "run":
                server_run()
            elif args.server_cmd == "info":
                server_info()
            elif args.server_cmd == "logs":
                server_logs(args.lines)
            elif args.server_cmd == "pin":
                server_pin(args.tag)
            elif args.server_cmd == "unpin":
                server_unpin()
            else:
                sv.print_help()
        else:
            p.print_help()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
