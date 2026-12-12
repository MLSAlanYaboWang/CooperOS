"""CooperOS distribution layout and artifact tests.

Run after a distribution build::

    python build.py
    python -m unittest discover -s tests -v

The class-level check invokes ``python build.py --check`` exactly once; each
test then inspects the artifacts with the CuKernel host tools.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
STAGING = ROOT / "build" / "staging"

DATA_IMAGE = DIST / "CooperOS-data.img"
SYSTEM_IMAGE = DIST / "CooperOS-system.cufs"
BIOS_ISO = DIST / "CooperOS-bios.iso"
UEFI_ISO = DIST / "CooperOS-uefi.iso"


def _kernel_root() -> Path:
    override = os.environ.get("CUKERNEL_ROOT")
    if override:
        return Path(override)
    return ROOT.parent / "CuKernel"


KERNEL = _kernel_root()
TOOLS = ROOT / "tools"
for location in (str(ROOT), str(KERNEL / "tools")):
    if location not in sys.path:
        sys.path.insert(0, location)

from tools import fat32_tree, installer  # noqa: E402


class DistributionLayoutTests(unittest.TestCase):
    check: subprocess.CompletedProcess[str]

    @classmethod
    def setUpClass(cls) -> None:
        cls.check = subprocess.run(
            [sys.executable, str(ROOT / "build.py"), "--check"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )

    def test_build_check_passes(self) -> None:
        self.assertEqual(
            self.check.returncode,
            0,
            "build.py --check failed:\n" + self.check.stdout,
        )
        self.assertIn("[check] PASS", self.check.stdout)

    def test_artifacts_exist(self) -> None:
        for artifact, expected_size in (
            (DATA_IMAGE, 64 * 1024 * 1024),
            (SYSTEM_IMAGE, 64 * 1024 * 1024),
        ):
            with self.subTest(artifact=artifact.name):
                self.assertTrue(artifact.is_file(), f"missing {artifact}")
                self.assertEqual(artifact.stat().st_size, expected_size)
        for artifact in (BIOS_ISO, UEFI_ISO):
            with self.subTest(artifact=artifact.name):
                self.assertTrue(artifact.is_file(), f"missing {artifact}")
                self.assertGreater(artifact.stat().st_size, 0)

    def test_profile_manifest(self) -> None:
        profile = json.loads((ROOT / "profile" / "default.json").read_text())
        self.assertEqual(len(profile["modules"]), 19)
        self.assertEqual(len(profile["modules"]), len(set(profile["modules"])))
        self.assertEqual(
            [package["name"] for package in profile["packages"]],
            ["system", "coreutils", "editor"],
        )
        self.assertEqual(profile["version"], "1.1.0")
        self.assertFalse(profile["settings"]["LegacyBuiltins"])
        self.assertTrue(profile["settings"]["AutoRun"])

        manifest = json.loads(
            (STAGING / "system" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["version"], "1.1.0")
        self.assertEqual(
            [entry["name"] for entry in manifest["modules"]],
            profile["modules"],
        )
        self.assertEqual(
            [entry["name"] for entry in manifest["packages"]],
            ["system", "coreutils", "editor"],
        )

    def test_cupk_packages_parse(self) -> None:
        cuco = _load_cuco()
        expected = {name: "0.1.0" for name in ("system", "coreutils", "editor")}
        package_files = sorted((STAGING / "packages").glob("*.cupk"))
        self.assertEqual({path.stem for path in package_files}, set(expected))
        for path in package_files:
            with self.subTest(package=path.name):
                parsed = cuco.parse_cupk(path)
                self.assertEqual(parsed["version"], expected[path.stem])
                self.assertGreaterEqual(len(parsed["prog"]), 1)
                self.assertEqual(parsed["arch"], "x86_64")

        installed = sorted(
            (STAGING / "software" / "application").glob("*/installed.cupk")
        )
        self.assertEqual({path.parent.name for path in installed}, set(expected))
        for path in installed:
            with self.subTest(installed=path.parent.name):
                parsed = cuco.parse_cupk(path)
                self.assertEqual(parsed["name"], path.parent.name)
                self.assertGreaterEqual(len(parsed["prog"]), 1)

    def test_cufs_system_image(self) -> None:
        cufs = installer.load_cufs(KERNEL)
        filesystem = cufs.CuFS()
        filesystem.mount(str(SYSTEM_IMAGE), writable=False)
        try:
            self.assertEqual(filesystem.fsck(), [])
            self.assertEqual(
                filesystem.read_file("/system/settings.cfg"),
                (ROOT / "system" / "settings.cfg").read_bytes(),
            )
            self.assertEqual(
                filesystem.read_file("/AutoRun.cush"),
                (ROOT / "system" / "AutoRun.cush").read_bytes(),
            )
            names = {entry["name"] for entry in filesystem.listdir("/")}
            self.assertIn("system", names)
            self.assertIn("software", names)
            self.assertIn("packages", names)
        finally:
            filesystem.close()

    def test_fat32_tree_walk(self) -> None:
        fat32 = fat32_tree.load_fat32_put(KERNEL)
        volume = fat32.Volume(bytearray(DATA_IMAGE.read_bytes()))
        records = fat32_tree.walk_tree(fat32, volume)
        paths = {record["path"] for record in records}
        self.assertIn("/AutoRun.cush", paths)
        self.assertIn("/system/settings.cfg", paths)
        self.assertIn("/system/users.tab", paths)
        self.assertIn("/system/manifest.json", paths)
        self.assertIn("/packages/system.cupk", paths)
        self.assertIn("/software/application/coreutils/prog/ls.cuex", paths)
        self.assertIn("/software/application/system/prog/help.cuex", paths)
        self.assertIn("/software/application/editor/prog/edit.cuex", paths)
        self.assertIn("/system/commands", paths)
        self.assertIn("/system/commands/cup.cucm", paths)
        self.assertIn("/system/commands/ls.cucm", paths)
        self.assertIn("/system/commands/Help.cucm", paths)

        cuco = _load_cuco()
        wrapper = cuco.parse_cucm(
            fat32_tree.read_file(fat32, volume, "/system/commands/cup.cucm")
        )
        self.assertEqual(wrapper["name"], "cup")
        self.assertIn("x86_64", wrapper["members"])

        self.assertEqual(
            fat32_tree.read_file(fat32, volume, "/system/settings.cfg"),
            (ROOT / "system" / "settings.cfg").read_bytes(),
        )
        self.assertEqual(
            fat32_tree.read_file(fat32, volume, "/AutoRun.cush"),
            (ROOT / "system" / "AutoRun.cush").read_bytes(),
        )

    def test_accounts_file(self) -> None:
        lines = [
            line
            for line in (STAGING / "system" / "users.tab")
            .read_text(encoding="utf-8")
            .splitlines()
            if line
        ]
        self.assertEqual(len(lines), 4)
        rows = [line.split(":", 2) for line in lines]
        self.assertEqual([row[0] for row in rows], ["admin", "alice", "bob", "guest"])
        self.assertEqual([row[1] for row in rows], ["Administrator", "User", "User", "Guest"])
        self.assertEqual(rows[-1][2], "!nopassword")
        for row in rows[:-1]:
            self.assertIn("$", row[2])
            salt, digest = row[2].split("$", 1)
            self.assertEqual(len(salt), 16)
            self.assertEqual(len(digest), 64)


def _load_cuco():
    tools = str(KERNEL / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import cuco  # type: ignore[import-not-found]

    return cuco


if __name__ == "__main__":
    unittest.main()
