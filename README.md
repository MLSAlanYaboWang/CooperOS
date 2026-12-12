# CooperOS 1.1.0

CooperOS is the distribution baseline for CuKernel 1.1.0.  It composes the
kernel, the twenty-image standard-module bundle and the Cooper-Software CuPk
packages into bootable BIOS/UEFI media and two disk images:

| Artifact | Format | Contents |
|----------|--------|----------|
| `dist/CooperOS-bios.iso` | El Torito ISO | CuKernel BIOS boot path (kernel copy) |
| `dist/CooperOS-uefi.iso` | El Torito ISO | CuKernel UEFI boot path (kernel copy) |
| `dist/CooperOS-aarch64.img` | arm64 `Image` | AArch64 kernel copy |
| `dist/CooperOS-data.img` | partitioned FAT32, 64 MiB | staging tree, mounted as `/disk1` |
| `dist/CooperOS-system.cufs` | CuFS v1, 64 MiB | staging tree for installer targets |

The repository never copies kernel sources.  It drives the sibling
`CuKernel`, `CuKernel-Standard-Modules` and `Cooper-Software` checkouts and
copies only their build products.

## Layout

```
CooperOS/
  build.py                 distribution orchestrator and verifier
  profile/default.json     modules, packages, settings and image sizes
  system/settings.cfg      AutoRun/LegacyBuiltins/accounts settings
  system/users.tab         name:role:password-hash account database
  system/AutoRun.cush      shell startup banner, help and package list
  tools/installer.py       account files, manifest checks, CuFS image writer
  tools/fat32_tree.py      FAT32 image builder (formatted volume + tree)
  tests/test_layout.py     artifact/layout tests
  dist/                    build products (ignored)
```

## Requirements

* Python 3.10+ (tested with 3.14).
* The CuKernel toolchain: LLVM/Clang, lld, NASM, and the kernel's
  `tools/cuco`, `tools/mxa`, `tools/cufs`, `tools/linker`,
  `tools/images/fat32_put.py`.
* QEMU for `--test` (optional; located under
  `CuKernel/tools/vendor/QEMU` or on `PATH`).

Sibling discovery uses these environment variables, falling back to the
`..\CuKernel`, `..\CuKernel-Standard-Modules` and `..\Cooper-Software`
directories:

| Variable | Purpose |
|----------|---------|
| `CUKERNEL_ROOT` | CuKernel checkout |
| `MODULES_ROOT` | CuKernel-Standard-Modules checkout |
| `SOFTWARE_ROOT` | Cooper-Software checkout |
| `QEMU` | explicit `qemu-system-x86_64` path |
| `COOPEROS_DEFAULT_PASSWORD` | default host password used for account hashes |

## Build

```console
$ python build.py                     # full build, then verify
$ python build.py --check             # verify existing dist/ artifacts only
$ python build.py --test              # --check plus a headless QEMU BIOS boot
$ python build.py --no-kernel         # reuse existing kernel artifacts
$ python build.py --clean             # remove dist/ and build/staging
```

The full build performs these steps:

1. `CuKernel/build.py --modules <modules> --build-only` (AMD64: BIOS and UEFI
   ISOs).
2. `CuKernel/build.py --arch aarch64 --modules <modules> --build-only`
   (AArch64 `Image`).
3. `Cooper-Software/tools/build.py --check` and the package build.
4. Stage `/system`, `/AutoRun.cush`, `/packages/*.cupk`, and the
   `system`, `coreutils` and `editor` packages installed with
   `cuco.install_package` under
   `/software/application/<belonging>/`.
5. Generate a `/system/commands/<name>.cucm` front-end for every installed
   `.cuex` command (see Runtime layout).
6. Write `/system/manifest.json` (distribution version, kernel builds,
   19 module records, three package records and the command list).
7. Build `dist/CooperOS-data.img` with `tools/fat32_tree.py`.
8. Build `dist/CooperOS-system.cufs` with `cufs.format_image` + `CuFS`.
9. Copy the kernel ISOs (and the AArch64 image) into `dist/`.

The build is deterministic: package archives use the fixed 1980 epoch,
module and package records are sorted, and the FAT32 entry order is sorted.

## Distribution profile

`profile/default.json` lists the nineteen required slots 0..18:

```
cu.log cu.memory cu.console cu.time cu.thread cu.device cu.disk cu.fs
cu.net cu.process cu.loader cu.setting cu.power cu.monitor cu.locker
cu.snapshot cu.bridge cu.module cu.test
```

`cu.hello` (slot 19) is optional and is intentionally excluded.  `cu.memory`
is AMD64-only; the AArch64 kernel build embeds the other nineteen images.

## Runtime layout (`/disk1`)

```
/system/settings.cfg      AutoRun=True, LegacyBuiltins=False, Arch=x86_64,
                          Sys=cu, Administrator=admin, Users=alice,bob,
                          Guest=guest
/system/users.tab         admin:Administrator:<salt>$<sha256>
                          alice:User:<salt>$<sha256>
                          bob:User:<salt>$<sha256>
                          guest:Guest:!nopassword
/system/manifest.json     version, kernel builds, modules, packages, commands
/system/commands/*.cucm   CuCm front-ends for every installed CuEx command
/AutoRun.cush             prints "CooperOS 1.1.0" and help
/packages/*.cupk          installable package archives
/software/application/    installed packages (prog/, installed.cupk, ...)
```

With `LegacyBuiltins=False` the shell keeps only `Help`, `CuSh`, `cd`, `echo`
and `AutoStartup` intrinsic.  Bare command names resolve from
`/disk1/system/commands/<name>.cucm` first and then from
`/disk1/software/application/*/prog/<name>.cuex|.poex|.cucm`.

The build writes a CuCm front-end into `/system/commands` for every installed
`.cuex`.  This is required because the Beta 1.1.0 kernel shares one cluster
buffer between nested directory reads: its application scan can only descend
into the first package directory, so `cup` and `help` (in `system`) would
otherwise be invisible next to `coreutils`.  The front-ends are generated from
the installed package payloads; the package trees remain authoritative.  The
kernel special-cases `Help.cucm`, so that front-end keeps the canonical
capitalised name.

## Accounts

`tools/installer.py` parses `settings.cfg` and writes `users.tab`.  Password
hashes are `SHA-256(salt + password)` rendered as `<salt-hex>$<digest-hex>`.
The 8-byte salt is derived from the account name so repeated builds are
byte-identical; it provides no secrecy and should be replaced when accounts
are provisioned.  The default password is `cooper`; override it with
`COOPEROS_DEFAULT_PASSWORD` before building.  The Guest account stores
`!nopassword`.

## Verification

`--check` verifies that:

* all required artifacts exist and are non-empty;
* every `/packages/*.cupk` and `/software/application/*/installed.cupk`
  parses with `cuco.parse_cupk`;
* `/system/manifest.json` matches the profile, module manifests and package
  versions, and `users.tab` matches `settings.cfg`;
* the FAT32 image can be reopened with `fat32_put.Volume`, and every staged
  file and directory round-trips byte-for-byte through the on-disk FAT32
  tree;
* `CuFS.fsck()` reports no problems and every staged file reads back
  identically.

It prints an artifact table with sizes and SHA-256 hashes and exits nonzero
on any failure.

`--test` runs the same checks and then boots the kernel BIOS image with
`dist/CooperOS-data.img` as the second IDE disk (`-serial stdio -display none
-no-reboot`, 60 s).  It passes only when `CuShell ready`, `FAT32: /disk1` and
the AutoRun banner `CooperOS 1.1.0` appear and no kernel `EXCEPTION` is
observed.  No interactive input is used.  When QEMU is unavailable the test
is reported as **SKIPPED** (exit status 2) rather than passed.

```console
$ python -m unittest discover -s tests -v
```

## Limitations

* The BIOS/UEFI/AArch64 artifacts are copies of the kernel build products;
  CooperOS does not modify the kernel repository.
* The AArch64 build omits `cu.memory`, which is AMD64-only.
* Cooper-Software builds x86_64 programs only.  The AArch64 member of each
  generated CuCm front-end is a valid but empty CuHeader so the container is
  well formed; an AArch64 kernel cannot run these commands in 1.1.0.
* The Beta 1.1.0 kernel initialises the guest argument string to empty and
  never fills it, so guest programs (CuEx or CuCm) receive no command-line
  arguments.  `ls` therefore lists the current directory and `cup` prints its
  usage text; the commands exist and launch, but argument-taking behaviour
  needs a kernel update.
* The FAT32 image is the exchange/boot data volume; the CuFS image is the
  installer target and is not bootable in 1.1.0.
* Account password hashes use deterministic salts for reproducible images.

## License

Apache License 2.0; see `LICENSE` (copied from the CuKernel repository).
