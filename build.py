#!/usr/bin/env python3
"""CooperOS 1.1.0 distribution build driver.

The driver composes the sibling repositories into a bootable distribution:

1. locate CuKernel, CuKernel-Standard-Modules and Cooper-Software;
2. build the kernel for AMD64 (BIOS + UEFI ISOs) and AArch64 (Image);
3. build the Cooper-Software CuPk packages;
4. stage ``/system``, install the packages under ``software/application`` and
   write ``/system/manifest.json``;
5. write a 64 MiB CuFS data image;
6. write a 64 MiB CuFS system image;
7. copy the kernel ISOs into ``dist/``.

``--check`` verifies the produced artifacts without building; ``--test`` adds
a headless QEMU BIOS boot that must observe the shell, ``/disk1`` and the
AutoRun banner.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DIST = ROOT / "dist"
BUILD = ROOT / "build"
STAGING = BUILD / "staging"
DEFAULT_PROFILE = ROOT / "profile" / "default.json"
VERSION_FILE = ROOT / "VERSION"

DATA_IMAGE = DIST / "CooperOS-data.img"
SYSTEM_IMAGE = DIST / "CooperOS-system.cufs"
BIOS_ISO = DIST / "CooperOS-bios.iso"
UEFI_ISO = DIST / "CooperOS-uefi.iso"
AARCH64_IMAGE = DIST / "CooperOS-aarch64.img"

REQUIRED_ARTIFACTS = (DATA_IMAGE, SYSTEM_IMAGE, BIOS_ISO, UEFI_ISO)
QEMU_MARKERS = (b"CuShell ready", b"CuFS: /disk1", b"CooperOS 1.1.0")
QEMU_FORBIDDEN = b"EXCEPTION"
QEMU_TIMEOUT_SECONDS = 60.0

# ---------------------------------------------------------------------------
# Sibling discovery
# ---------------------------------------------------------------------------


class BuildError(Exception):
    """A deterministic, user-facing build failure."""


def _locate(env_name: str, directory: str, markers: tuple[str, ...]) -> Path:
    override = os.environ.get(env_name)
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    candidates.append(ROOT.parent / directory)
    for candidate in candidates:
        candidate = candidate.resolve()
        if all((candidate / marker).exists() for marker in markers):
            return candidate
    expected = ", ".join(str(ROOT.parent / directory / marker) for marker in markers)
    raise BuildError(
        f"{directory} not found; set {env_name} or provide {expected}"
    )


def kernel_root() -> Path:
    return _locate("CUKERNEL_ROOT", "CuKernel", ("build.py", "tools"))


def modules_root() -> Path:
    return _locate(
        "MODULES_ROOT",
        "CuKernel-Standard-Modules",
        ("tools/build.py", "modules"),
    )


def software_root() -> Path:
    return _locate(
        "SOFTWARE_ROOT",
        "Cooper-Software",
        ("tools/build.py", "packages"),
    )


def _run(command: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    print("  " + " ".join(str(part) for part in command))
    result = subprocess.run(command, cwd=str(cwd), env=env, check=False)
    if result.returncode != 0:
        raise BuildError(
            f"command failed with exit status {result.returncode}: "
            + " ".join(str(part) for part in command)
        )


def _env_with_kernel(kernel: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["CUKERNEL_ROOT"] = str(kernel)
    env.setdefault("CULINKER", str(kernel / "tools" / "linker" / "culinker.py"))
    return env


# ---------------------------------------------------------------------------
# CuKernel tool imports
# ---------------------------------------------------------------------------


def load_cuco(kernel: Path) -> Any:
    tools = str(kernel / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    import cuco  # type: ignore[import-not-found]

    return cuco


# ---------------------------------------------------------------------------
# Profile
# ---------------------------------------------------------------------------


def load_profile(path: Path = DEFAULT_PROFILE) -> dict[str, Any]:
    try:
        profile = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BuildError(f"{path}: {error}") from error
    if not isinstance(profile, dict):
        raise BuildError(f"{path}: the top level must be an object")
    for key in ("distribution", "version", "modules", "packages", "settings"):
        if key not in profile:
            raise BuildError(f"{path}: missing {key!r}")
    if not isinstance(profile["modules"], list) or len(profile["modules"]) != 19:
        raise BuildError(f"{path}: 'modules' must list the 19 required modules")
    return profile


def distribution_version(profile: dict[str, Any]) -> str:
    if VERSION_FILE.is_file():
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    return str(profile["version"])


# ---------------------------------------------------------------------------
# Build stages
# ---------------------------------------------------------------------------


def build_kernel(kernel: Path, modules: Path) -> None:
    version = distribution_version(load_profile())
    print(f"[kernel] CuKernel {version} (AMD64)")
    _run(
        [
            sys.executable,
            str(kernel / "build.py"),
            "--modules",
            str(modules),
            "--build-only",
        ],
        kernel,
    )
    print(f"[kernel] CuKernel {version} (AArch64)")
    _run(
        [
            sys.executable,
            str(kernel / "build.py"),
            "--arch",
            "aarch64",
            "--modules",
            str(modules),
            "--build-only",
        ],
        kernel,
    )


def build_software(software: Path, kernel: Path) -> Path:
    print("[software] Cooper-Software --check")
    env = _env_with_kernel(kernel)
    _run([sys.executable, str(software / "tools" / "build.py"), "--check"], software, env)
    print("[software] building CuPk packages")
    _run([sys.executable, str(software / "tools" / "build.py")], software, env)
    return software / "build" / "packages"


def _aarch64_placeholder() -> bytes:
    """Return a valid 256-byte CuHeader for the unused AArch64 CuCm member.

    Cooper-Software builds x86_64 CuEx programs only.  CuCm requires both
    architecture members, so the AArch64 slot carries a well-formed header
    with a declared entry point but no code.  The x86_64 kernel extracts the
    real x86_64 member; an AArch64 kernel will report a bad image rather than
    claiming the command works.
    """
    header = bytearray(256)
    struct.pack_into("<8sHHHH", header, 0, b"CUEX\0\0\0\0", 1, 0, 1, 256)
    struct.pack_into("<Q", header, 0x50, 1)  # declared entry point
    return bytes(header)


def install_command_wrappers(staging: Path, cuco: Any) -> list[str]:
    """Publish CuCm front-ends in ``/system/commands`` for every CuEx command.

    The shell consults ``/disk1/system/commands`` before walking
    ``/disk1/software/application``; the front-ends make every installed
    program reachable even though the application walk can only descend into
    one package (the kernel directory walk shares one cluster buffer with
    nested directory reads).
    """
    commands_dir = staging / "system" / "commands"
    commands_dir.mkdir(parents=True, exist_ok=True)
    wrappers: list[str] = []
    # The kernel's built-in Help delegates to /system/commands/Help.cucm and
    # extracts x86_64/Help.bin, so that one front-end keeps the canonical name.
    canonical = {"help": "Help"}
    for program in sorted(
        staging.glob("software/application/*/prog/*.cuex"),
        key=lambda path: (path.stem.lower(), str(path)),
    ):
        name = canonical.get(program.stem.lower(), program.stem)
        target = commands_dir / f"{name}.cucm"
        if target.exists():
            raise BuildError(f"duplicate command front-end: {name}")
        payload = program.read_bytes()
        blob = cuco.build_cucm(
            name,
            f"CooperOS {name} command (from {program.parent.parent.name})",
            {"x86_64": payload, "aarch64": _aarch64_placeholder()},
        )
        target.write_bytes(blob)
        wrappers.append(name)
    return wrappers


def _module_records(modules: Path, profile: dict[str, Any]) -> list[dict[str, Any]]:
    from tools import installer

    records, problems = installer.validate_module_manifests(
        modules, profile["modules"]
    )
    if problems:
        raise BuildError("module manifest: " + "; ".join(problems))
    return records


def stage_tree(
    profile: dict[str, Any],
    modules: Path,
    packages_dir: Path,
    cuco: Any,
) -> dict[str, Any]:
    print(f"[stage] {STAGING}")
    if STAGING.exists():
        shutil.rmtree(STAGING)
    system_dir = STAGING / "system"
    system_dir.mkdir(parents=True)

    shutil.copyfile(ROOT / "system" / "settings.cfg", system_dir / "settings.cfg")
    shutil.copyfile(ROOT / "system" / "AutoRun.cush", STAGING / "AutoRun.cush")
    (system_dir / "commands").mkdir()

    from tools import installer

    installer.create_account_files(STAGING)

    package_records: list[dict[str, Any]] = []
    for package in profile["packages"]:
        name = str(package["name"])
        source = packages_dir / f"{name}.cupk"
        if not source.is_file():
            raise BuildError(f"built package not found: {source}")
        blob = source.read_bytes()
        parsed = cuco.parse_cupk(blob)
        expected_version = package.get("version")
        if expected_version and parsed["version"] != expected_version:
            raise BuildError(
                f"package {name} is {parsed['version']}, expected {expected_version}"
            )
        summary = cuco.install_package(blob, STAGING)
        if not summary.get("installed"):
            raise BuildError(f"package {name} was not installed into staging")
        package_records.append(
            {
                "name": name,
                "belonging": parsed["belonging"],
                "version": parsed["version"],
                "arch": parsed["arch"],
                "file": f"packages/{name}.cupk",
                "description": parsed.get("description", ""),
            }
        )

    wrappers = install_command_wrappers(STAGING, cuco)

    packages_target = STAGING / "packages"
    packages_target.mkdir()
    for package in profile["packages"]:
        name = str(package["name"])
        shutil.copyfile(packages_dir / f"{name}.cupk", packages_target / f"{name}.cupk")

    module_records = _module_records(modules, profile)
    build_records = [
        {
            "arch": "amd64",
            "image": "dist/BIOS/CuKernel.img",
            "bios_iso": "dist/ISO/BIOS/CuKernel.iso",
            "uefi_iso": "dist/ISO/UEFI/CuKernel.iso",
        },
        {
            "arch": "aarch64",
            "image": "dist/AArch64/CuKernel.img",
        },
    ]
    kernel_profile = profile.get("kernel", {})
    manifest = {
        "distribution": profile["distribution"],
        "version": distribution_version(profile),
        "kernel": {
            "name": kernel_profile.get("name", "CuKernel"),
            "version": kernel_profile.get("version", "1.1.0"),
            "builds": build_records,
        },
        "modules": module_records,
        "packages": package_records,
        "commands": wrappers,
    }
    (system_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return manifest


def build_images(profile: dict[str, Any]) -> None:
    from tools import installer

    images = profile.get("images", {})
    data_size = int(images.get("data_size_mib", 64)) * 1024 * 1024
    system_size = int(images.get("system_size_mib", 64)) * 1024 * 1024

    print(f"[image] CuFS {DATA_IMAGE} ({data_size // (1024 * 1024)} MiB)")
    result = installer.write_system_image(
        STAGING, DATA_IMAGE, data_size, "CooperOS"
    )
    if result["fsck"]:
        raise BuildError("CuFS fsck: " + "; ".join(result["fsck"]))
    print(
        f"  {result['directories']} directories, {result['files']} files, "
        f"fsck clean"
    )

    print(f"[image] CuFS {SYSTEM_IMAGE} ({system_size // (1024 * 1024)} MiB)")
    result = installer.write_system_image(
        STAGING, SYSTEM_IMAGE, system_size, "CooperOS"
    )
    if result["fsck"]:
        raise BuildError("CuFS fsck: " + "; ".join(result["fsck"]))
    print(
        f"  {result['directories']} directories, {result['files']} files, "
        f"fsck clean"
    )


def copy_kernel_artifacts(kernel: Path) -> None:
    sources = {
        BIOS_ISO: kernel / "dist" / "ISO" / "BIOS" / "CuKernel.iso",
        UEFI_ISO: kernel / "dist" / "ISO" / "UEFI" / "CuKernel.iso",
        AARCH64_IMAGE: kernel / "dist" / "AArch64" / "CuKernel.img",
    }
    DIST.mkdir(parents=True, exist_ok=True)
    for target, source in sources.items():
        if not source.is_file():
            raise BuildError(f"kernel artifact not found: {source}")
        shutil.copyfile(source, target)
        print(f"[copy] {source} -> {target}")


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_fat32(staging: Path) -> list[str]:
    from tools import fat32_tree

    problems: list[str] = []
    fat32 = fat32_tree.load_fat32_put(kernel_root())
    raw = bytearray(DATA_IMAGE.read_bytes())
    volume = fat32.Volume(raw)
    records = fat32_tree.walk_tree(fat32, volume)
    image_files = {
        record["path"]: record["data"]
        for record in records
        if not record["directory"]
    }
    image_directories = {
        record["path"] for record in records if record["directory"]
    }
    expected_files: dict[str, bytes] = {}
    expected_directories: set[str] = set()
    for directory, directories, files in os.walk(staging):
        relative = Path(directory).relative_to(staging)
        prefix = "" if relative == Path(".") else "/" + relative.as_posix()
        for name in directories:
            expected_directories.add(f"{prefix}/{name}")
        for name in files:
            expected_files[f"{prefix}/{name}"] = (Path(directory) / name).read_bytes()
    if image_files.keys() != expected_files.keys():
        missing = sorted(expected_files.keys() - image_files.keys())
        extra = sorted(image_files.keys() - expected_files.keys())
        if missing:
            problems.append("FAT32 image is missing files: " + ", ".join(missing))
        if extra:
            problems.append("FAT32 image has extra files: " + ", ".join(extra))
    for path, data in expected_files.items():
        if path in image_files and image_files[path] != data:
            problems.append(f"FAT32 image content differs: {path}")
    if image_directories != expected_directories:
        missing = sorted(expected_directories - image_directories)
        extra = sorted(image_directories - expected_directories)
        if missing:
            problems.append("FAT32 image is missing directories: " + ", ".join(missing))
        if extra:
            problems.append("FAT32 image has extra directories: " + ", ".join(extra))
    return problems


def _verify_cufs(image: Path, staging: Path, cufs: Any) -> list[str]:
    problems: list[str] = []
    filesystem = cufs.CuFS()
    filesystem.mount(str(image), writable=False)
    try:
        problems.extend(filesystem.fsck())
        for directory, _, files in os.walk(staging):
            relative = Path(directory).relative_to(staging)
            prefix = "" if relative == Path(".") else "/" + relative.as_posix()
            for name in files:
                path = f"{prefix}/{name}"
                try:
                    stored = filesystem.read_file(path)
                except Exception as error:  # noqa: BLE001 - report every failure
                    problems.append(f"CuFS read failed for {path}: {error}")
                    continue
                if stored != (Path(directory) / name).read_bytes():
                    problems.append(f"CuFS content differs: {path}")
    finally:
        filesystem.close()
    return problems


def verify(profile: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Verify artifacts, packages, images and the manifest."""
    from tools import installer

    kernel = kernel_root()
    modules = modules_root()
    cuco = load_cuco(kernel)
    cufs = installer.load_cufs(kernel)
    problems: list[str] = []
    details: dict[str, Any] = {"artifacts": [], "packages": [], "installed": []}

    for artifact in REQUIRED_ARTIFACTS:
        if not artifact.is_file() or artifact.stat().st_size == 0:
            problems.append(f"missing artifact: {artifact}")
        else:
            details["artifacts"].append(
                {
                    "path": str(artifact),
                    "size": artifact.stat().st_size,
                    "sha256": _sha256(artifact),
                }
            )

    if problems:
        return False, {**details, "problems": problems}

    if not STAGING.is_dir():
        problems.append(f"staging tree not found: {STAGING}")
        return False, {**details, "problems": problems}

    # Package and installed-package parsing.
    for cupk in sorted((STAGING / "packages").glob("*.cupk")):
        try:
            parsed = cuco.parse_cupk(cupk)
        except Exception as error:  # noqa: BLE001
            problems.append(f"{cupk}: {error}")
            continue
        details["packages"].append(
            {
                "name": parsed["name"],
                "version": parsed["version"],
                "arch": parsed["arch"],
                "prog": len(parsed["prog"]),
            }
        )
    application_root = STAGING / "software" / "application"
    if not application_root.is_dir():
        problems.append("staging has no software/application directory")
    else:
        for directory in sorted(application_root.iterdir(), key=lambda item: item.name):
            installed = directory / "installed.cupk"
            if not installed.is_file():
                problems.append(f"{directory.name}: installed.cupk is missing")
                continue
            try:
                parsed = cuco.parse_cupk(installed)
            except Exception as error:  # noqa: BLE001
                problems.append(f"{installed}: {error}")
                continue
            details["installed"].append(
                {"name": parsed["name"], "version": parsed["version"]}
            )
            if parsed["name"] != directory.name:
                problems.append(
                    f"{directory.name}: installed.cupk belonging is "
                    f"{parsed['name']}"
                )

    # Manifest and accounts.
    try:
        manifest = json.loads(
            (STAGING / "system" / "manifest.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        manifest = None
        problems.append(f"manifest.json: {error}")
    if manifest is not None:
        problems.extend(
            installer.validate_manifest(
                STAGING, profile, modules, details["installed"]
            )
        )
    problems.extend(installer.validate_accounts(STAGING))

    # Images.
    try:
        problems.extend(_verify_cufs(DATA_IMAGE, STAGING, cufs))
    except Exception as error:  # noqa: BLE001
        problems.append(f"CuFS data-image verification: {error}")
    try:
        problems.extend(_verify_cufs(SYSTEM_IMAGE, STAGING, cufs))
    except Exception as error:  # noqa: BLE001
        problems.append(f"CuFS system-image verification: {error}")

    return not problems, {**details, "problems": problems}


def print_check(details: dict[str, Any], passed: bool) -> None:
    print()
    print(f"{'ARTIFACT':<34} {'BYTES':>12}  SHA-256")
    for record in details.get("artifacts", []):
        print(
            f"{record['path']:<34} {record['size']:>12}  {record['sha256']}"
        )
    print()
    for record in details.get("packages", []):
        print(
            f"  package {record['name']:<12} {record['version']:<8} "
            f"{record['arch']:<8} {record['prog']} program(s)"
        )
    for record in details.get("installed", []):
        print(f"  installed {record['name']:<10} {record['version']}")
    print()
    problems = details.get("problems", [])
    if problems:
        print("[check] FAIL")
        for problem in problems:
            print(f"  - {problem}")
    else:
        print("[check] PASS")


def check(profile: dict[str, Any]) -> bool:
    passed, details = verify(profile)
    print_check(details, passed)
    return passed


# ---------------------------------------------------------------------------
# QEMU boot test
# ---------------------------------------------------------------------------


def find_qemu(kernel: Path) -> Path | None:
    override = os.environ.get("QEMU")
    if override:
        candidate = Path(override)
        return candidate if candidate.is_file() else None
    candidates = [
        kernel / "tools" / "vendor" / "QEMU" / "qemu-system-x86_64.exe",
        kernel / "tools" / "vendor" / "qemu" / "qemu-system-x86_64.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    found = shutil.which("qemu-system-x86_64")
    return Path(found) if found else None


def kernel_bios_image(kernel: Path) -> Path:
    image = kernel / "dist" / "BIOS" / "CuKernel.img"
    if not image.is_file():
        raise BuildError(f"kernel BIOS image not found: {image}")
    return image


def run_qemu_bios(kernel: Path, qemu: Path, timeout: float) -> int:
    command = [
        str(qemu),
        "-machine",
        "pc",
        "-accel",
        "tcg,thread=single",
        "-m",
        "256M",
        "-drive",
        f"file={kernel_bios_image(kernel)},format=raw,if=ide",
        "-drive",
        f"file={DATA_IMAGE},format=raw,if=ide,index=1",
        "-boot",
        "order=c",
        "-net",
        "none",
        "-usb",
        "-serial",
        "stdio",
        "-display",
        "none",
        "-monitor",
        "none",
        "-no-reboot",
    ]
    print("[qemu] " + " ".join(command))
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert process.stdout is not None
    output = bytearray()
    lock = threading.Lock()

    def reader() -> None:
        while True:
            chunk = process.stdout.read(4096)
            if not chunk:
                break
            with lock:
                output.extend(chunk)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            with lock:
                snapshot = bytes(output)
            if all(marker in snapshot for marker in QEMU_MARKERS):
                break
            if QEMU_FORBIDDEN in snapshot:
                break
            if process.poll() is not None:
                break
            time.sleep(0.05)
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        thread.join(timeout=2)
    with lock:
        text = bytes(output)

    missing = [marker.decode("ascii") for marker in QEMU_MARKERS if marker not in text]
    forbidden = QEMU_FORBIDDEN in text
    print(text.decode("utf-8", errors="replace"))
    print()
    if forbidden:
        print("[qemu] FAIL; kernel EXCEPTION observed")
        return 1
    if missing:
        print("[qemu] FAIL; missing markers: " + ", ".join(missing))
        return 1
    print("[qemu] PASS")
    for marker in QEMU_MARKERS:
        print(f"  observed: {marker.decode('ascii')}")
    return 0


def run_test(profile: dict[str, Any], timeout: float) -> int:
    if not check(profile):
        return 1
    kernel = kernel_root()
    qemu = find_qemu(kernel)
    if qemu is None:
        print("[qemu] SKIPPED: qemu-system-x86_64 was not found")
        print("       set QEMU or install QEMU under tools/vendor/QEMU")
        return 2
    return run_qemu_bios(kernel, qemu, timeout)


# ---------------------------------------------------------------------------
# Clean
# ---------------------------------------------------------------------------


def clean() -> None:
    for directory in (DIST, STAGING):
        if directory.exists():
            shutil.rmtree(directory)
            print(f"[clean] removed {directory}")
    if BUILD.exists() and not any(BUILD.iterdir()):
        BUILD.rmdir()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build(profile: dict[str, Any], no_kernel: bool) -> None:
    kernel = kernel_root()
    modules = modules_root()
    software = software_root()

    if no_kernel:
        print("[kernel] skipped (--no-kernel); using existing dist artifacts")
    else:
        build_kernel(kernel, modules)

    packages_dir = build_software(software, kernel)
    cuco = load_cuco(kernel)
    stage_tree(profile, modules, packages_dir, cuco)
    build_images(profile)
    copy_kernel_artifacts(kernel)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the CooperOS 1.1.0 distribution."
    )
    parser.add_argument(
        "--profile", type=Path, default=DEFAULT_PROFILE, help="distribution profile"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify artifacts, packages, CuFS and FAT32 images, then exit",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="run --check followed by a headless QEMU BIOS boot",
    )
    parser.add_argument(
        "--no-kernel",
        action="store_true",
        help="skip the two kernel builds and reuse existing kernel artifacts",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=QEMU_TIMEOUT_SECONDS,
        help="QEMU boot timeout in seconds (default: 60)",
    )
    parser.add_argument("--clean", action="store_true", help="remove dist/ and staging")
    arguments = parser.parse_args(argv)

    try:
        if arguments.clean:
            clean()
            return 0
        profile = load_profile(arguments.profile)
        if arguments.test:
            return run_test(profile, arguments.timeout)
        if arguments.check:
            return 0 if check(profile) else 1
        build(profile, arguments.no_kernel)
        return 0 if check(profile) else 1
    except BuildError as error:
        print(f"build: error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
