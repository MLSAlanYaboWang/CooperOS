#!/usr/bin/env python3
"""CooperOS host installer.

The host installer is the authority for the account database and the CuFS
system image:

* ``create_account_files`` parses ``/system/settings.cfg`` and writes
  ``/system/users.tab`` (``name:role:password-hash``);
* ``validate_manifest`` checks ``/system/manifest.json`` against the
  distribution profile, the module manifests and the installed CuPk packages;
* ``write_system_image`` walks the staging tree and writes every directory and
  file into a CuFS v1 image built by ``CuKernel/tools/cufs``.

Password hashes are SHA-256 over ``salt + password`` with an 8-byte salt
derived deterministically from the account name, rendered as
``<salt-hex>$<digest-hex>``.  A deterministic salt keeps the distribution
image reproducible; it is not a secret.  The Guest account stores
``!nopassword``.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Iterable

DEFAULT_PASSWORD = os.environ.get("COOPEROS_DEFAULT_PASSWORD", "cooper")
SETTINGS_RELATIVE = Path("system") / "settings.cfg"
USERS_RELATIVE = Path("system") / "users.tab"
MANIFEST_RELATIVE = Path("system") / "manifest.json"

_CUFS_CACHE: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# CuKernel checkout and CuFS import
# ---------------------------------------------------------------------------


def find_kernel_root() -> Path:
    override = os.environ.get("CUKERNEL_ROOT")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    candidates.append(Path(__file__).resolve().parents[1].parent / "CuKernel")
    candidates.append(Path.cwd() / ".." / "CuKernel")
    for candidate in candidates:
        candidate = candidate.resolve()
        if (candidate / "tools" / "cufs" / "cufs.py").is_file():
            return candidate
    raise FileNotFoundError("cannot find CuKernel/tools/cufs; set CUKERNEL_ROOT")


def load_cufs(kernel_root: str | Path | None = None) -> Any:
    """Import the ``cufs`` package from the CuKernel checkout."""
    root = Path(kernel_root).resolve() if kernel_root else find_kernel_root()
    key = str(root)
    cached = _CUFS_CACHE.get(key)
    if cached is not None:
        return cached
    tools_dir = root / "tools"
    location = str(tools_dir)
    if location not in sys.path:
        sys.path.insert(0, location)
    import cufs as cufs_module  # type: ignore[import-not-found]

    _CUFS_CACHE[key] = cufs_module
    return cufs_module


# ---------------------------------------------------------------------------
# Settings and accounts
# ---------------------------------------------------------------------------


def parse_settings(text: str) -> dict[str, str]:
    """Parse the line-oriented ``KEY=VALUE`` settings file."""
    settings: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"settings line is not KEY=VALUE: {raw_line!r}")
        key, value = line.split("=", 1)
        settings[key.strip()] = value.strip()
    return settings


def read_settings(staging_root: str | Path) -> dict[str, str]:
    path = Path(staging_root) / SETTINGS_RELATIVE
    return parse_settings(path.read_text(encoding="utf-8"))


def password_hash(name: str, password: str | None = None) -> str:
    """Return ``<salt-hex>$<sha256-hex>`` with a deterministic salt."""
    if password is None:
        password = DEFAULT_PASSWORD
    salt = hashlib.sha256(f"CooperOS:{name}".encode("utf-8")).digest()[:8]
    digest = hashlib.sha256(salt + password.encode("utf-8")).hexdigest()
    return f"{salt.hex()}${digest}"


def account_rows(settings: dict[str, str]) -> list[tuple[str, str, str]]:
    """Return the ``(name, role, password-hash)`` rows for users.tab."""
    administrator = settings.get("Administrator", "admin").strip() or "admin"
    users = [
        item.strip()
        for item in settings.get("Users", "").split(",")
        if item.strip()
    ]
    guest = settings.get("Guest", "guest").strip() or "guest"
    if administrator == guest:
        raise ValueError("Administrator and Guest must be distinct accounts")
    if guest in users:
        raise ValueError("Guest must not appear in Users")
    rows = [(administrator, "Administrator", password_hash(administrator))]
    for user in users:
        if user == administrator:
            raise ValueError(f"duplicate account {user!r}")
        rows.append((user, "User", password_hash(user)))
    rows.append((guest, "Guest", "!nopassword"))
    names = [row[0] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError("duplicate account names in settings.cfg")
    return rows


def render_users_tab(settings: dict[str, str]) -> str:
    return "".join(
        f"{name}:{role}:{password}\n" for name, role, password in account_rows(settings)
    )


def create_account_files(staging_root: str | Path) -> list[Path]:
    """Write users.tab from settings.cfg; return the files touched."""
    root = Path(staging_root)
    settings_path = root / SETTINGS_RELATIVE
    settings = parse_settings(settings_path.read_text(encoding="utf-8"))
    users_path = root / USERS_RELATIVE
    users_path.parent.mkdir(parents=True, exist_ok=True)
    text = render_users_tab(settings)
    users_path.write_text(text, encoding="utf-8", newline="\n")
    return [settings_path, users_path]


def validate_accounts(staging_root: str | Path) -> list[str]:
    """Return every account/settings consistency problem."""
    problems: list[str] = []
    root = Path(staging_root)
    settings_path = root / SETTINGS_RELATIVE
    users_path = root / USERS_RELATIVE
    if not settings_path.is_file():
        return [f"missing {SETTINGS_RELATIVE.as_posix()}"]
    if not users_path.is_file():
        return [f"missing {USERS_RELATIVE.as_posix()}"]
    try:
        settings = parse_settings(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return [f"settings.cfg: {error}"]
    expected = render_users_tab(settings)
    actual = users_path.read_text(encoding="utf-8")
    if actual != expected:
        problems.append("users.tab does not match settings.cfg accounts")
    for key in ("AutoRun", "LegacyBuiltins", "Administrator", "Users", "Guest"):
        if key not in settings:
            problems.append(f"settings.cfg is missing {key}")
    return problems


# ---------------------------------------------------------------------------
# Manifest validation
# ---------------------------------------------------------------------------


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{path}: {error}") from error


def validate_module_manifests(
    modules_root: str | Path, profile_modules: Iterable[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Read the required module manifests and report missing/mismatched ones."""
    root = Path(modules_root)
    expected = list(profile_modules)
    discovered: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    modules_dir = root / "modules"
    if not modules_dir.is_dir():
        return [], [f"module directory not found: {modules_dir}"]
    for directory in sorted(modules_dir.iterdir(), key=lambda item: item.name.lower()):
        manifest_path = directory / "module.json"
        if not manifest_path.is_file():
            continue
        manifest = _load_json(manifest_path)
        if not manifest.get("required", True):
            continue
        name = manifest.get("name")
        if not isinstance(name, str) or not name:
            problems.append(f"{manifest_path}: missing module name")
            continue
        discovered[name] = manifest
    records: list[dict[str, Any]] = []
    for name in expected:
        manifest = discovered.pop(name, None)
        if manifest is None:
            problems.append(f"required module not found: {name}")
            continue
        records.append(
            {
                "name": name,
                "version": str(manifest.get("version", "")),
                "slot": int(manifest.get("slot", -1)),
                "arch": list(manifest.get("arch", [])),
            }
        )
    records.sort(key=lambda record: record["slot"])
    for name in sorted(discovered):
        problems.append(f"unexpected required module: {name}")
    return records, problems


def validate_manifest(
    staging_root: str | Path,
    profile: dict[str, Any],
    modules_root: str | Path,
    package_records: Iterable[dict[str, Any]],
) -> list[str]:
    """Validate ``/system/manifest.json`` against the profile and tree."""
    root = Path(staging_root)
    manifest_path = root / MANIFEST_RELATIVE
    problems: list[str] = []
    if not manifest_path.is_file():
        return [f"missing {MANIFEST_RELATIVE.as_posix()}"]
    try:
        manifest = _load_json(manifest_path)
    except ValueError as error:
        return [str(error)]

    if manifest.get("distribution") != profile.get("distribution"):
        problems.append("manifest distribution does not match the profile")
    if manifest.get("version") != profile.get("version"):
        problems.append("manifest version does not match the profile")

    expected_modules, module_problems = validate_module_manifests(
        modules_root, profile.get("modules", [])
    )
    problems.extend(module_problems)
    manifest_modules = manifest.get("modules", [])
    if not isinstance(manifest_modules, list):
        problems.append("manifest modules must be a list")
    else:
        actual_names = [entry.get("name") for entry in manifest_modules]
        expected_names = [entry["name"] for entry in expected_modules]
        if actual_names != expected_names:
            problems.append(
                "manifest module list does not match the distribution profile"
            )
        for entry in manifest_modules:
            if not isinstance(entry, dict):
                problems.append("manifest module entry is not an object")
                continue
            if not entry.get("version"):
                problems.append(
                    f"manifest module {entry.get('name')!r} has no version"
                )

    expected_packages = {
        package["name"]: package.get("version")
        for package in profile.get("packages", [])
    }
    manifest_packages = manifest.get("packages", [])
    if not isinstance(manifest_packages, list):
        problems.append("manifest packages must be a list")
    else:
        actual_packages = {}
        for entry in manifest_packages:
            if not isinstance(entry, dict) or not entry.get("name"):
                problems.append("manifest package entry is malformed")
                continue
            actual_packages[entry["name"]] = entry.get("version")
        if set(actual_packages) != set(expected_packages):
            problems.append(
                "manifest packages "
                f"{sorted(actual_packages)} do not match the profile "
                f"{sorted(expected_packages)}"
            )
        for name, version in expected_packages.items():
            if actual_packages.get(name) is None:
                problems.append(f"manifest package {name!r} has no version")
            elif version and actual_packages[name] != version:
                problems.append(
                    f"manifest package {name!r} version is "
                    f"{actual_packages[name]!r}, expected {version!r}"
                )
        built = {record["name"] for record in package_records}
        missing = sorted(set(expected_packages) - built)
        if missing:
            problems.append("installed packages are missing: " + ", ".join(missing))
        for record in package_records:
            name = record["name"]
            if name not in expected_packages:
                problems.append(f"unexpected installed package: {name}")
                continue
            expected_version = expected_packages[name]
            if expected_version and record["version"] != expected_version:
                problems.append(
                    f"installed package {name!r} version is "
                    f"{record['version']!r}, expected {expected_version!r}"
                )
    return problems


# ---------------------------------------------------------------------------
# CuFS system image
# ---------------------------------------------------------------------------


def _walk_staging(root: Path) -> Iterable[tuple[Path, list[Path], list[Path]]]:
    """Yield ``(directory, child_directories, files)`` parent first."""
    for directory, directories, files in os.walk(root):
        directories.sort(key=lambda name: (name.lower(), name))
        files.sort(key=lambda name: (name.lower(), name))
        yield Path(directory), directories, files


def write_system_image(
    staging_root: str | Path,
    image_path: str | Path,
    size_bytes: int = 64 * 1024 * 1024,
    label: str = "CooperOS",
    *,
    kernel_root: str | Path | None = None,
    cufs: Any | None = None,
) -> dict[str, Any]:
    """Format *image_path* as CuFS and copy the whole staging tree into it."""
    cufs = cufs or load_cufs(kernel_root)
    staging = Path(staging_root)
    if not staging.is_dir():
        raise NotADirectoryError(f"staging tree not found: {staging}")
    image = Path(image_path)
    image.parent.mkdir(parents=True, exist_ok=True)
    cufs.format_image(str(image), size_bytes, label)

    files_written = 0
    directories_written = 0
    filesystem = cufs.CuFS()
    filesystem.mount(str(image), writable=True)
    try:
        for directory, directories, files in _walk_staging(staging):
            relative = directory.relative_to(staging)
            prefix = "" if relative == Path(".") else "/" + relative.as_posix()
            for name in directories:
                filesystem.mkdir(f"{prefix}/{name}")
                directories_written += 1
            for name in files:
                filesystem.write_file(f"{prefix}/{name}", (directory / name).read_bytes())
                files_written += 1
    finally:
        filesystem.close()

    filesystem = cufs.CuFS()
    filesystem.mount(str(image), writable=False)
    try:
        problems = filesystem.fsck()
        free_blocks = filesystem.free_blocks
        total_blocks = filesystem.total_blocks
    finally:
        filesystem.close()
    return {
        "path": str(image),
        "size": size_bytes,
        "directories": directories_written,
        "files": files_written,
        "free_blocks": free_blocks,
        "total_blocks": total_blocks,
        "fsck": problems,
    }


def main(argv: Iterable[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Write a CuFS system image and account files."
    )
    parser.add_argument("staging", type=Path)
    parser.add_argument("image", type=Path, nargs="?")
    parser.add_argument("--size-mib", type=int, default=64)
    parser.add_argument("--label", default="CooperOS")
    parser.add_argument("--kernel", type=Path, default=None)
    parser.add_argument("--accounts-only", action="store_true")
    arguments = parser.parse_args(list(argv) if argv is not None else None)

    create_account_files(arguments.staging)
    print(f"wrote {USERS_RELATIVE.as_posix()}")
    if arguments.accounts_only:
        return 0
    if arguments.image is None:
        parser.error("IMAGE is required unless --accounts-only is used")
    summary = write_system_image(
        arguments.staging,
        arguments.image,
        arguments.size_mib * 1024 * 1024,
        arguments.label,
        kernel_root=arguments.kernel,
    )
    print(
        f"wrote {summary['path']} ({summary['directories']} directories, "
        f"{summary['files']} files, fsck {summary['fsck'] or 'clean'})"
    )
    return 0 if not summary["fsck"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
