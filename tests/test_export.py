"""Regression tests for override precedence in exported packs."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"


class ExportOverrideTests(unittest.TestCase):
    def test_includes_replace_overrides_without_duplicate_zip_entries(self):
        for mode in ("full", "client", "presets"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                cfg = {
                    "name": "test",
                    "version": "1.0",
                    "minecraft_version": "1.21.1",
                    "loader": "fabric",
                    "loader_version": "0.16.10",
                    "export": {
                        "include": [
                            {"from": "generated/folder", "to": "config"},
                            {"from": "generated/single.txt", "to": "config/nested"},
                            {"from": "generated/root"},
                        ],
                    },
                }
                (root / "azalea.json").write_text(json.dumps(cfg), encoding="utf-8")

                def write(rel, contents):
                    path = root / rel
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(contents, encoding="utf-8")

                for prefix in ("overrides/shared", "overrides/client"):
                    write(f"{prefix}/config/nested/folder.txt", "old")
                    write(f"{prefix}/config/nested/single.txt", "old")
                    write(f"{prefix}/config/root.txt", "old")
                write("overrides/shared/config/untouched.txt", "shared")
                write("overrides/client/config/untouched.txt", "client")
                write("generated/folder/nested/folder.txt", "new folder")
                write("generated/single.txt", "new single")
                write("generated/root/config/root.txt", "new root")
                if mode == "presets":
                    write("overrides/presets/normal.txt", "test option")

                args = [sys.executable, "-m", "azalea.cli", "export"]
                if mode != "full":
                    args.append("--client")
                result = subprocess.run(
                    args,
                    cwd=root,
                    env={**os.environ, "PYTHONPATH": str(SRC), "PYTHONIOENCODING": "utf-8"},
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    check=True,
                )
                self.assertNotIn("Duplicate name", result.stderr)
                if mode == "presets":
                    with zipfile.ZipFile(next((root / "dist").glob("*.zip"))) as outer:
                        archive = io.BytesIO(outer.read("normal.mrpack"))
                else:
                    archive = next((root / "dist").glob("*.mrpack"))

                with zipfile.ZipFile(archive) as pack:
                    names = pack.namelist()
                    for path, content in {
                        "config/nested/folder.txt": "new folder",
                        "config/nested/single.txt": "new single",
                        "config/root.txt": "new root",
                        "config/untouched.txt": "client",
                    }.items():
                        member = f"overrides/{path}"
                        self.assertEqual(names.count(member), 1, names)
                        self.assertEqual(pack.read(member).decode("utf-8"), content)


if __name__ == "__main__":
    unittest.main()
