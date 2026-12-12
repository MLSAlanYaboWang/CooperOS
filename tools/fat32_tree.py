#!/usr/bin/env python3
"""Create a partitioned FAT32 image from a host directory tree.

The image layout (MBR at LBA 0, FAT32 partition at LBA 2048) matches
``CuKernel/tools/images/fat32_put.py`` so the CuKernel FAT32 driver mounts it
as ``/disk1``.  This module reuses the reference implementation's formatting,
cluster allocation, short-name/LFN helpers and file injection instead of
duplicating the on-disk format.

Public API::

    from tools import fat32_tree
    fat32_tree.build_image("data.img", "staging", size_bytes=64 << 20)

    fat32 = fat32_tree.load_fat32_put()
    volume = fat32.Volume(bytearray(open("data.img", "rb").read()))
    for record in fat32_tree.walk_tree(fat32, volume):
        print(record["path"], record["size"])
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from typing import Any, Iterable

DEFAULT_SIZE_BYTES = 64 * 1024 * 1024

_FAT32_CACHE: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Locating the CuKernel checkout
# ---------------------------------------------------------------------------


def find_kernel_root() -> Path:
    """Return the CuKernel checkout that provides ``tools/images``."""
    override = os.environ.get("CUKERNEL_ROOT")
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    # CooperOS is a sibling of CuKernel: J:\CooperOS -> J:\CuKernel.
    candidates.append(Path(__file__).resolve().parents[1].parent / "CuKernel")
    candidates.append(Path.cwd() / ".." / "CuKernel")
    for candidate in candidates:
        candidate = candidate.resolve()
        if (candidate / "tools" / "images" / "fat32_put.py").is_file():
            return candidate
    raise FileNotFoundError(
        "cannot find CuKernel/tools/images/fat32_put.py; set CUKERNEL_ROOT"
    )


def load_fat32_put(kernel_root: str | Path | None = None) -> Any:
    """Import ``fat32_put.py`` by path (it is not an installable package)."""
    root = Path(kernel_root).resolve() if kernel_root else find_kernel_root()
    key = str(root)
    cached = _FAT32_CACHE.get(key)
    if cached is not None:
        return cached
    path = root / "tools" / "images" / "fat32_put.py"
    if not path.is_file():
        raise FileNotFoundError(f"fat32_put.py not found at {path}")
    module_name = "cu_fat32_put"
    specification = importlib.util.spec_from_file_location(module_name, path)
    if specification is None or specification.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(specification)
    sys.modules[module_name] = module
    specification.loader.exec_module(module)
    _FAT32_CACHE[key] = module
    return module


# ---------------------------------------------------------------------------
# Directory construction
# ---------------------------------------------------------------------------


def _directory_entries(fat32: Any, volume: Any, directory: int) -> tuple[list[int], bytearray]:
    return fat32.read_directory(volume, directory)


def _append_entries(
    fat32: Any, volume: Any, directory: int, entries: list[bytes]
) -> None:
    """Append contiguous 32-byte directory slots, growing the directory."""
    if not entries:
        return
    clusters, data = _directory_entries(fat32, volume, directory)
    if not clusters:
        raise fat32.FatError("destination directory has no clusters")
    slot = fat32.find_free_run(data, len(entries))
    while slot is None:
        new_cluster = volume.allocate(1)[0]
        volume.fat_set(clusters[-1], new_cluster)
        volume.fat_set(new_cluster, fat32.FAT_EOC)
        volume.write_cluster(new_cluster, b"")
        clusters.append(new_cluster)
        data += bytes(volume.bytes_per_cluster)
        slot = fat32.find_free_run(data, len(entries))
    for offset, entry in enumerate(entries):
        start = (slot + offset) * 32
        data[start : start + 32] = entry
    for index, cluster in enumerate(clusters):
        chunk = data[
            index * volume.bytes_per_cluster : (index + 1) * volume.bytes_per_cluster
        ]
        volume.write_cluster(cluster, chunk)


def _short_directory_entry(fat32: Any, short_name: bytes, cluster: int) -> bytes:
    entry = bytearray(fat32.build_short_entry(short_name, cluster, 0))
    entry[11] = fat32.ATTR_DIRECTORY
    return bytes(entry)


def create_directory(
    fat32: Any, volume: Any, parent_cluster: int, name: str
) -> int:
    """Create one directory and return its first cluster."""
    _, data = _directory_entries(fat32, volume, parent_cluster)
    existing = {
        entry.short_name
        for entry in fat32.parse_directory(data)
        if not (entry.attr & fat32.ATTR_VOLUME_ID)
    }
    short_name = fat32.make_short_name(name, existing)
    lfn_entries = (
        fat32.build_lfn_entries(name, short_name)
        if fat32.lfn_needed(name, short_name)
        else []
    )
    cluster = volume.allocate(1)[0]
    entries = lfn_entries + [
        _short_directory_entry(fat32, short_name, cluster)
    ]
    try:
        _append_entries(fat32, volume, parent_cluster, entries)
        dot = _short_directory_entry(fat32, b".          ", cluster)
        dotdot = _short_directory_entry(fat32, b"..         ", parent_cluster)
        volume.write_cluster(cluster, dot + dotdot)
    except Exception:
        volume.fat_set(cluster, fat32.FAT_FREE)
        raise
    return cluster


def _sorted_children(directory: Path) -> list[Path]:
    return sorted(
        (entry for entry in directory.iterdir()),
        key=lambda entry: (entry.name.lower(), entry.name),
    )


def inject_tree(
    fat32: Any, volume: Any, root_cluster: int, tree_root: str | Path
) -> list[Path]:
    """Inject every file and directory below *tree_root* into the volume."""
    written: list[Path] = []

    def recurse(host_directory: Path, cluster: int, relative: Path) -> None:
        children = _sorted_children(host_directory)
        directories = [entry for entry in children if entry.is_dir()]
        files = [entry for entry in children if entry.is_file()]
        unknown = [
            entry for entry in children if not entry.is_dir() and not entry.is_file()
        ]
        if unknown:
            names = ", ".join(str(entry) for entry in unknown)
            raise ValueError(f"unsupported filesystem entries: {names}")

        # Directories first so later files cannot collide with a directory
        # short name in the same parent.
        child_clusters: dict[str, int] = {}
        for child in directories:
            child_clusters[child.name] = create_directory(
                fat32, volume, cluster, child.name
            )
        for child in files:
            fat32.inject_file(volume, cluster, child, child.name)
            written.append(relative / child.name)
        for child in directories:
            recurse(child, child_clusters[child.name], relative / child.name)

    root = Path(tree_root)
    if not root.is_dir():
        raise NotADirectoryError(f"staging tree not found: {root}")
    recurse(root, root_cluster, Path())
    return written


# ---------------------------------------------------------------------------
# Reading back
# ---------------------------------------------------------------------------


def _entry_payload(fat32: Any, volume: Any, entry: Any) -> bytes:
    if entry.size == 0 or entry.first_cluster == 0:
        return b""
    clusters = volume.chain(entry.first_cluster)
    data = bytearray()
    for cluster in clusters:
        data += volume.read_cluster(cluster)
    return bytes(data[: entry.size])


def walk_tree(
    fat32: Any, volume: Any, start_cluster: int | None = None
) -> list[dict[str, Any]]:
    """Return a deterministic list of ``{path, directory, size, data}``."""
    records: list[dict[str, Any]] = []

    def recurse(cluster: int, prefix: str) -> None:
        _, data = _directory_entries(fat32, volume, cluster)
        for entry in fat32.parse_directory(data):
            if entry.attr & fat32.ATTR_VOLUME_ID:
                continue
            name = entry.long_name or fat32.short_name_display(entry.short_name)
            if name in (".", ".."):
                continue
            path = f"{prefix}/{name}"
            is_directory = bool(entry.attr & fat32.ATTR_DIRECTORY)
            record = {
                "path": path,
                "directory": is_directory,
                "size": 0 if is_directory else entry.size,
                "data": None if is_directory else _entry_payload(fat32, volume, entry),
            }
            records.append(record)
            if is_directory and entry.first_cluster >= 2:
                recurse(entry.first_cluster, path)

    recurse(volume.root_cluster if start_cluster is None else start_cluster, "")
    records.sort(key=lambda record: record["path"].lower())
    return records


def read_file(fat32: Any, volume: Any, path: str) -> bytes:
    """Read a file from a Volume by absolute path (``/system/settings.cfg``)."""
    cluster = volume.root_cluster
    components = [part for part in path.split("/") if part]
    if not components:
        raise fat32.FatError("empty path")
    for index, component in enumerate(components):
        _, data = _directory_entries(fat32, volume, cluster)
        match = None
        for entry in fat32.parse_directory(data):
            if fat32.names_match(entry, component):
                match = entry
                break
        if match is None:
            raise fat32.FatError(f"path component not found: {component}")
        last = index + 1 == len(components)
        if last:
            if match.attr & fat32.ATTR_DIRECTORY:
                raise fat32.FatError(f"path is a directory: {path}")
            return _entry_payload(fat32, volume, match)
        if not (match.attr & fat32.ATTR_DIRECTORY):
            raise fat32.FatError(f"path component is not a directory: {component}")
        cluster = match.first_cluster
    raise fat32.FatError(f"path not found: {path}")


# ---------------------------------------------------------------------------
# Image builder
# ---------------------------------------------------------------------------


def build_image(
    path: str | Path,
    tree_root: str | Path,
    size_bytes: int = DEFAULT_SIZE_BYTES,
    *,
    kernel_root: str | Path | None = None,
    fat32: Any | None = None,
) -> dict[str, Any]:
    """Format *path* as FAT32 and inject *tree_root* into it."""
    fat32 = fat32 or load_fat32_put(kernel_root)
    if size_bytes % fat32.SECTOR:
        raise fat32.FatError("image size must be a multiple of 512 bytes")
    raw = fat32.format_fat32(size_bytes)
    volume = fat32.Volume(raw)
    inject_tree(fat32, volume, volume.root_cluster, tree_root)
    volume.flush_fat()
    fat32.update_fsinfo(volume)
    fat32.save_image(Path(path), volume.raw)
    return {
        "path": str(path),
        "size": len(volume.raw),
        "clusters": volume.cluster_count,
        "free_clusters": volume.free_cluster_count(),
    }


def main(argv: Iterable[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Build a partitioned FAT32 image from a host tree."
    )
    parser.add_argument("image", type=Path)
    parser.add_argument("tree", type=Path)
    parser.add_argument("--size-mib", type=int, default=64)
    parser.add_argument("--kernel", type=Path, default=None)
    arguments = parser.parse_args(list(argv) if argv is not None else None)
    summary = build_image(
        arguments.image,
        arguments.tree,
        arguments.size_mib * 1024 * 1024,
        kernel_root=arguments.kernel,
    )
    print(
        f"wrote {summary['path']} ({summary['size']} bytes, "
        f"{summary['free_clusters']} free clusters)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
