#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.
"""Build antlir2 once, on its own, and package it for a build system.

Buck2 compiles the `antlir2` binary, all of its feature plugins and
every helper the image rules execute. It also builds the packager
appliances, which does mean building images here -- that's the whole
point, because a project that installs the package then doesn't have
to. This script stages all of it next to a git repository holding
only the bzl cell a project builds images with:

    usr/libexec/antlir/          antlir2, its plugins, its helpers
    usr/libexec/antlir/appliances/
                                 bootstrap and packager rootfs directories
    usr/lib/antlir/              the bzl cell, as a git working tree
    usr/lib/buck2-shims-meta.git the pinned buck2 shims
    usr/share/antlir/example/    a project that builds images with it

A project then reads antlir's bzl files as a `file://` external cell
and runs the installed binaries, so it never compiles antlir itself.
That's also what makes signing the binaries possible later: they're
built here, once, rather than by every image build.

    packaging/build_package.py --format rpm --format deb
    packaging/build_package.py --format tar --prefix ~/.local

Use `--buck2` when buck2 needs a wrapper to run on this machine, as it
does where dotslash is spelled `dotslash-oss buck2`.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Every compiled binary an image build executes, and the name it gets
# in libexec. These are the targets `antlir2_binary` rewrites when a
# project uses an installed antlir, so the two lists have to agree; the
# package check at the end of this script reads the BUCK files back and
# refuses to ship a package that's missing one.
#
# The Python helpers -- the dnf driver, the debuginfo splitter and
# friends -- aren't here on purpose. Nothing compiles them, they're
# versioned with the bzl files that call them, and the repo in the
# package already carries them.
BINARIES = {
    "antlir//antlir/antlir2/antlir2:antlir2": "antlir2",
    "antlir//antlir/antlir2/antlir2_depgraph_if:analyze": "analyze",
    "antlir//antlir/antlir2/antlir2_packager:antlir2-packager": "antlir2-packager",
    "antlir//antlir/antlir2/antlir2_packager/make_oci_layer:make-oci-layer": "make-oci-layer",
    "antlir//antlir/antlir2/antlir2_receive:antlir2-receive": "antlir2-receive",
    "antlir//antlir/antlir2/appliance_vm:runner": "appliance-vm-runner",
    "antlir//antlir/antlir2/container_subtarget:run": "container-run",
    "antlir//antlir/antlir2/features/apt:initial-facts": "apt-initial-facts",
    "antlir//antlir/antlir2/features/apt:plan": "apt-plan",
    "antlir//antlir/antlir2/features/extract:extract-analyze": "extract-analyze",
    "antlir//antlir/antlir2/features/rpm:initial-facts": "rpm-initial-facts",
    "antlir//antlir/antlir2/features/rpm:plan": "rpm-plan",
    "antlir//antlir/antlir2/genrule_in_image:genrule_in_image": "genrule-in-image",
    "antlir//antlir/antlir2/hoist:hoist": "hoist",
    "antlir//antlir/antlir2/image_command_alias:command_alias": "image-command-alias",
    "antlir//antlir/antlir2/package_managers/dnf/rules/makerepo:makerepo.rc": "makerepo",
    "antlir//antlir/antlir2/package_managers/rpm:rpm-manifest": "rpm-manifest",
    "antlir//antlir/antlir2/package_managers/snapshot:download.real": "snapshot-download",
    "antlir//antlir/antlir2/package_managers/snapshot:metadata.real": "snapshot-metadata",
    "antlir//antlir/btrfs_send_stream_upgrade:btrfs_send_stream_upgrade": "btrfs-send-stream-upgrade",
}

# Resources are shared between binaries, so libexec keeps one copy of
# each under a flat name and the .resources.json files point at it.
RESOURCE_NAMES = {
    "isolate_unshare_preexec": "isolate_unshare_preexec",
    "container-subtarget.service": "container-subtarget.service",
    "antlir2_image_test_shell.conf": "antlir2_image_test_shell.conf",
}


def run(cmd, **kwargs):
    print("+", shlex.join([str(c) for c in cmd]), file=sys.stderr)
    return subprocess.run(cmd, check=True, **kwargs)


def plugin_targets() -> list[str]:
    """The feature plugins, read from the toolchain that lists them."""
    text = (ROOT / "antlir/antlir2/toolchain/defs.bzl").read_text()
    block = re.search(r"_OSS_PLUGINS = \[(.*?)\]\n", text, re.S)
    if not block:
        sys.exit("couldn't find _OSS_PLUGINS in toolchain/defs.bzl")
    return re.findall(r'"(antlir//[^"]+)"', block.group(1))


def check_binary_list() -> None:
    """Refuse to package a toolchain that's missing a rewritten binary.

    `antlir2_binary` makes a target resolve to libexec, so adding one
    without adding it here would ship a package that only fails when
    somebody builds an image that happens to need it.
    """
    found = {}
    for buck in ROOT.glob("antlir/**/BUCK"):
        text = buck.read_text()
        for match in re.finditer(
            r'antlir2_binary\(\s*\n\s*name = "([^"]+)",(?:\s*\n\s*libexec_name = "([^"]+)",)?',
            text,
        ):
            package = buck.parent.relative_to(ROOT)
            found[f"antlir//{package}:{match.group(1)}"] = match.group(
                2
            ) or match.group(1)
    if found != BINARIES:
        missing = sorted(set(found) - set(BINARIES))
        extra = sorted(set(BINARIES) - set(found))
        renamed = sorted(
            t for t in set(found) & set(BINARIES) if found[t] != BINARIES[t]
        )
        sys.exit(
            "BINARIES here doesn't match antlir2_binary() in the BUCK files:\n"
            f"  missing: {missing}\n  extra: {extra}\n  renamed: {renamed}"
        )


def buck_build(buck2: list[str], targets: list[str]) -> dict[str, Path]:
    out = run(
        buck2 + ["build", "--show-json-output", *targets],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout
    return {target: ROOT / path for target, path in json.loads(out).items()}


def copy_file(src: Path, dst: Path, strip: bool = False) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    dst.chmod(0o755 if os.access(src, os.X_OK) else 0o644)
    if strip and shutil.which("strip"):
        subprocess.run(["strip", "--strip-debug", str(dst)], check=False)


def stage_binary(src: Path, libexec: Path, name: str, strip: bool) -> None:
    copy_file(src, libexec / name, strip=strip)
    resources = Path(str(src) + ".resources.json")
    if not resources.exists():
        return
    # Buck writes paths that walk back through buck-out. Rewrite them to
    # the flat names libexec uses, and bring the files along.
    rewritten = {}
    for key, rel in json.loads(resources.read_text()).items():
        resource = (src.parent / rel).resolve()
        flat = RESOURCE_NAMES.get(resource.name, resource.name)
        if not (libexec / flat).exists():
            copy_file(
                resource,
                libexec / flat,
                strip=strip and flat == "isolate_unshare_preexec",
            )
        rewritten[key] = flat
    (libexec / f"{name}.resources.json").write_text(
        json.dumps(rewritten, sort_keys=True) + "\n"
    )


# The appliances that ship as plain directories. Antlir2 bind-mounts
# them where the package installed them, so a project never downloads,
# unpacks or copies one into its buck-out.
#
# Ship the default flavor appliances as well as the two packagers.
# Consumers can share these while choosing their own image repositories.
APPLIANCES = {
    **{
        f"antlir//flavor/{flavor}:build-appliance.installed-dir": flavor
        for flavor in ("centos9", "centos10", "debian-trixie", "ubuntu-noble", "ubuntu-stonking")
    },
    "antlir//antlir/antlir2/antlir2_packager:packager-appliance.dir": "packager",
    "antlir//antlir/antlir2/antlir2_packager:packager-appliance-ubuntu-noble.dir": "packager-ubuntu-noble",
}


def check_appliance_list() -> None:
    """Refuse to package a toolchain that's missing an appliance.

    This is the same check the binaries get, for the same reason:
    `antlir2_appliance` makes a target resolve to libexec, so a new one
    that isn't staged here would only fail in somebody else's build.
    """
    found = set()
    for buck in [*ROOT.glob("antlir/**/BUCK"), *ROOT.glob("flavor/*/BUCK")]:
        found.update(
            re.findall(
                r'(?:antlir2_appliance|shipped_appliance)\([^)]*?libexec_name = "([^"]+)"',
                buck.read_text(),
                re.S,
            )
        )
    if found != set(APPLIANCES.values()):
        sys.exit(
            "APPLIANCES here doesn't match antlir2_appliance() in the BUCK files: "
            f"{sorted(found)} != {sorted(APPLIANCES.values())}"
        )


def stage_appliances(buck2: list[str], libexec: Path) -> None:
    outputs = buck_build(buck2, list(APPLIANCES))
    appliances = libexec / "appliances"
    appliances.mkdir(parents=True, exist_ok=True)
    for target, name in APPLIANCES.items():
        # cp -a rather than shutil, because a rootfs has hardlinks and
        # symlinks that mean something and copying them as separate
        # files would change both the size and the contents.
        appliance = appliances / name
        run(["cp", "-a", str(outputs[target]), str(appliance)])
        # These are mounted as image rootfses, but the package also puts
        # them directly on the host filesystem. Do not install image
        # executables with host setuid/setgid or writable-by-others bits,
        # and never preserve file capabilities from the image.
        run(["chmod", "-R", "a-s,go-w", str(appliance)])
        for path in appliance.rglob("*"):
            if not path.is_symlink() and path.is_file():
                if "security.capability" in os.listxattr(path):
                    os.removexattr(path, "security.capability")


def payload_digest(root: Path) -> str:
    """Include the contents of the package's tools and appliances in its pin."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        digest.update(os.fsencode(path.relative_to(root)) + b"\0")
        digest.update(f"{path.lstat().st_mode:o}\0".encode())
        if path.is_symlink():
            digest.update(os.fsencode(os.readlink(path)) + b"\0")
        elif path.is_file():
            with path.open("rb") as file:
                digest.update(hashlib.file_digest(file, "sha256").digest())
    return digest.hexdigest()


def stage_toolchain(buck2: list[str], libexec: Path, strip: bool) -> None:
    plugins = plugin_targets()
    targets = list(BINARIES) + plugins + [f"{t}[libs]" for t in plugins]
    outputs = buck_build(buck2, targets)
    libexec.mkdir(parents=True, exist_ok=True)
    for target, name in BINARIES.items():
        stage_binary(outputs[target], libexec, name, strip)
    for target in plugins:
        name = target.rsplit(":", 1)[1]
        copy_file(outputs[target], libexec / "plugins" / f"{name}.so", strip=strip)
        libs = outputs[f"{target}[libs]"]
        if libs.is_dir():
            for lib in libs.iterdir():
                # The plugin itself shows up in its own lib dir as a
                # symlink, and the $ORIGIN/lib runpath doesn't need it.
                if lib.name == f"{name}.so" or not lib.is_file():
                    continue
                copy_file(lib, libexec / "plugins" / "lib" / lib.name, strip=strip)
    (libexec / "plugins" / "lib").mkdir(parents=True, exist_ok=True)


# The packages an image build can reach. This is a seed list rather
# than an inventory: cell_files follows load() from here, so a bzl file
# that moves or a helper that appears doesn't silently fall out of the
# package, while Rust sources, tests, docs and the rest of the antlir
# repository never get in.
CELL_PACKAGES = [
    "antlir/antlir2/antlir2",
    "antlir/antlir2/antlir2_depgraph_if",
    "antlir/antlir2/antlir2_packager",
    "antlir/antlir2/antlir2_receive",
    "antlir/antlir2/appliance_vm",
    "antlir/antlir2/build_appliance",
    "antlir/antlir2/bzl",
    "antlir/antlir2/cfg",
    "antlir/antlir2/container_subtarget",
    "antlir/antlir2/features",
    "antlir/antlir2/flavor",
    "antlir/antlir2/genrule_in_image",
    "antlir/antlir2/hoist",
    "antlir/antlir2/image_command_alias",
    "antlir/antlir2/os",
    "antlir/antlir2/package_managers",
    "antlir/antlir2/toolchain",
    "antlir/antlir2/tools",
    "antlir/btrfs_send_stream_upgrade",
    "flavor",
    "platforms",
    "third-party/python",
]

_CELL_EXCLUDED = {
    "tests",
    "test_images",
    "testdata",
    "test_only_features",
    "test_align",
    "demo",
    "docs",
    "facebook",
    "src",
}


def _cell_candidate(path: Path) -> bool:
    relative = path.relative_to(ROOT)
    if _CELL_EXCLUDED & set(relative.parts):
        return False
    # Compiled code is in libexec. Shipping its source would invite a
    # project to build antlir again, which is the thing this package
    # exists to stop.
    if path.name in {"github_bootstrap.py", "build-prebuilt-archive.sh", ".gitignore"}:
        return False
    return path.suffix not in {".rs", ".c", ".h", ".md", ".toml", ".bxl"}


def _loaded_files(path: Path) -> list[Path]:
    loaded = []
    for line in path.read_text().splitlines():
        match = re.match(r'\s*load\("([^"]+)"', line)
        if not match:
            continue
        label = match.group(1)
        if label.startswith(":"):
            loaded.append(path.parent / label[1:])
        elif label.startswith(("//", "@antlir//")):
            package, _, name = (
                label.removeprefix("@antlir").removeprefix("//").partition(":")
            )
            loaded.append(ROOT / package / name)
    return [f for f in loaded if f.is_file()]


def cell_files() -> list[Path]:
    """The bzl cell a project builds images with, and nothing else.

    This isn't the antlir repository. It's the BUCK and PACKAGE files
    for the packages an image build can reach, every bzl file those
    load, and the Python helpers and data files that sit beside them.
    There are no tests, no docs and no Rust, because the binaries are
    already in libexec and a cell that could rebuild them would defeat
    the point of installing them.

    Loads are followed rather than listed, since antlir/bzl and friends
    are an implementation detail of the rules above them. PACKAGE files
    come along for every directory that ends up in the cell, or the
    default operating system a package set would quietly change.
    """
    files = {ROOT / name for name in (".buckconfig", ".buckroot", "LICENSE")}
    for package in CELL_PACKAGES:
        for path in (ROOT / package).rglob("*"):
            if path.is_file() and _cell_candidate(path):
                files.add(path)
    queue = [f for f in files if f.name in ("BUCK", "PACKAGE") or f.suffix == ".bzl"]
    while queue:
        path = queue.pop()
        for loaded in _loaded_files(path):
            # A load is proof something needs the file, even when it
            # lives in a package the cell otherwise leaves out -- the
            # feature rules load the test-only features, for instance.
            if loaded not in files and loaded.suffix == ".bzl":
                files.add(loaded)
                queue.append(loaded)
        if path.suffix != ".bzl":
            continue
        # Rules also name their default dependencies as labels in bzl,
        # the rootless configuration and the uid maps among them, so
        # those packages have to come along with the rules that mention
        # them. Labels in BUCK files don't get this treatment: most of
        # them are Rust dependencies of binaries that are already built.
        for package in re.findall(r'"(?:antlir)?//([^":{}]+):', path.read_text()):
            if package == "third-party/rust" or "facebook" in package.split("/"):
                continue
            buck = ROOT / package / "BUCK"
            if not buck.is_file() or buck in files:
                continue
            for candidate in buck.parent.iterdir():
                if candidate.is_file() and _cell_candidate(candidate):
                    files.add(candidate)
                    queue.append(candidate)
    for path in list(files):
        for parent in path.parents:
            if parent == ROOT:
                break
            if (parent / "PACKAGE").is_file():
                files.add(parent / "PACKAGE")
    return sorted(files)


def stage_repo(lib: Path, version: str, toolchain_digest: str) -> str:
    """The bzl cell at lib/antlir, and the commit it holds.

    Buck2's external cells understand git and nothing else local, so
    the cell is a git working tree: buck2 clones it by commit, and a
    person can still read the bzl files where the package put them. The
    commit uses a fixed identity and date. Its tree includes the digest of
    the installed toolchain, so the pin changes when tools or appliances
    change even if the cell files stay the same.
    """
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp) / "antlir"
        for src in cell_files():
            dst = work / src.relative_to(ROOT)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        (work / ".antlir-toolchain-sha256").write_text(toolchain_digest + "\n")
        env = dict(
            os.environ,
            GIT_AUTHOR_NAME="Antlir",
            GIT_AUTHOR_EMAIL="antlir@meta.com",
            GIT_AUTHOR_DATE="2000-01-01T00:00:00Z",
            GIT_COMMITTER_NAME="Antlir",
            GIT_COMMITTER_EMAIL="antlir@meta.com",
            GIT_COMMITTER_DATE="2000-01-01T00:00:00Z",
            GIT_CONFIG_NOSYSTEM="1",
            HOME=tmp,
        )
        run(["git", "init", "--quiet", "--initial-branch=main", str(work)], env=env)
        run(["git", "-C", str(work), "add", "--all"], env=env)
        run(
            ["git", "-C", str(work), "commit", "--quiet", "-m", f"antlir {version}"],
            env=env,
        )
        commit = subprocess.run(
            ["git", "-C", str(work), "rev-parse", "HEAD"],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        ).stdout.strip()
        lib.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(work / ".git" / "hooks", ignore_errors=True)
        run(["cp", "-a", str(work), str(lib / "antlir")])
        return commit


def stage_shims(lib: Path) -> str:
    """The pinned buck2 shims, so a consumer needs no network for code."""
    config = (ROOT / ".buckconfig").read_text()
    origin = re.search(r"git_origin = (\S+)", config).group(1)
    commit = re.search(r"commit_hash = (\S+)", config).group(1)
    run(
        [
            "git",
            "clone",
            "--quiet",
            "--bare",
            origin,
            str(lib / "buck2-shims-meta.git"),
        ]
    )
    # A bare clone carries the branches it saw, which is where the
    # pinned commit lives, but say so out loud rather than shipping a
    # package that can't resolve its own .buckconfig.
    run(["git", "-C", str(lib / "buck2-shims-meta.git"), "cat-file", "-e", commit])
    # HEAD is the pinned commit, so a consumer can read it back out of
    # the installed package instead of being told it separately.
    run(["git", "-C", str(lib / "buck2-shims-meta.git"), "update-ref", "HEAD", commit])
    shutil.rmtree(lib / "buck2-shims-meta.git" / "hooks", ignore_errors=True)
    return commit


def stage_example(share: Path, version: str) -> None:
    example = share / "example"
    # Ship the same consumer inputs that the release workflow verifies, not
    # a second example or any build outputs from a previous local run.
    shutil.copytree(
        ROOT / "consumer_test",
        example,
        ignore=shutil.ignore_patterns(".buckconfig", "antlir2-out", "buck-out", "__pycache__"),
    )
    shutil.copy2(ROOT / "buck2", example / "buck2")
    (share / "version").write_text(version + "\n")
    for name in ("LICENSE", "LICENSE-MIT", "LICENSE-APACHE"):
        if (ROOT / name).exists():
            shutil.copy2(ROOT / name, share / name)


def stage(
    buck2: list[str], destdir: Path, prefix: Path, version: str, strip: bool
) -> dict[str, str]:
    """Stage the whole package under destdir, as it will be installed."""
    installed = destdir / prefix.relative_to("/")
    libexec = installed / "libexec" / "antlir"
    lib = installed / "lib"
    share = installed / "share" / "antlir"
    stage_toolchain(buck2, libexec, strip)
    stage_appliances(buck2, libexec)
    commits = {
        "antlir": stage_repo(lib, version, payload_digest(libexec)),
        "shims": stage_shims(lib),
    }
    # The rules use a versioned symlink so the action changes on upgrade.
    for name in APPLIANCES.values():
        for suffix in {version, commits["antlir"]}:
            (libexec / "appliances" / f"{name}-{suffix}").symlink_to(name)
    stage_example(share, version)
    return commits


def files_under(destdir: Path):
    for path in sorted(destdir.rglob("*")):
        yield path, "/" + str(path.relative_to(destdir))


def make_tar(destdir: Path, out: Path, version: str, arch: str) -> Path:
    name = out / f"antlir-{version}-{arch}.tar.gz"
    with tarfile.open(name, "w:gz") as tar:
        for path, installed in files_under(destdir):
            tar.add(path, arcname=installed.lstrip("/"), recursive=False)
    return name


def make_rpm(destdir: Path, out: Path, version: str, release: str, arch: str) -> Path:
    with tempfile.TemporaryDirectory() as tmp:
        top = Path(tmp)
        for sub in ("BUILD", "RPMS", "SOURCES", "SPECS", "SRPMS"):
            (top / sub).mkdir()
        spec = top / "SPECS" / "antlir.spec"
        spec.write_text(
            f"""Name:           antlir
Version:        {version}
Release:        {release}
Summary:        Prebuilt antlir2 and the bzl files that drive it
License:        MIT
URL:            https://github.com/facebookincubator/antlir
# The binaries arrive already built and stripped, and rpm's own
# debuginfo pass would go looking for sources that aren't here.
%global debug_package %{{nil}}
# No shebang mangling or bytecompiling either: the example and the git
# repositories have to arrive exactly as staged.
%global __os_install_post %{{nil}}
%global _build_id_links none
# The plugins are antlir2's own, not libraries anything links against.
%global __provides_exclude_from ^/usr/libexec/antlir/.*
# Appliance rootfses carry their own libraries and interpreters, and
# none of them are dependencies of this package.
%global __requires_exclude_from ^/usr/libexec/antlir/appliances/.*
# The shipped DNF scripts also use this interpreter, but only inside
# the appliance. Fedora hosts don't provide it (CentOS does).
%global __requires_exclude ^/usr/libexec/platform-python$
# Image builds run rootlessly and need btrfs-progs and the subordinate
# id helpers on the host, whatever distribution the image itself is.
Requires:       btrfs-progs, shadow-utils, util-linux, python3, git

%description
Antlir builds operating system images with buck2. This package holds
antlir2 built once, on its own -- the binary, its feature plugins and
the helpers the image rules execute -- next to a git repository of the
bzl files they came from.

A project reads those bzl files as a file:// external cell and runs
the installed binaries from /usr/libexec/antlir, so building an image
never compiles antlir itself. /usr/share/antlir/example is a project
that does exactly that.

%install
mkdir -p %{{buildroot}}
cp -a {destdir}/. %{{buildroot}}/

%files
/usr/lib/antlir
/usr/lib/buck2-shims-meta.git
/usr/libexec/antlir
/usr/share/antlir
"""
        )
        run(
            [
                "rpmbuild",
                "-bb",
                "--define",
                f"_topdir {top}",
                "--define",
                f"_rpmdir {out}",
                "--define",
                "_rpmfilename %%{NAME}-%%{VERSION}-%%{RELEASE}.%%{ARCH}.rpm",
                "--define",
                "_binary_payload w6.zstdio",
                "--target",
                arch,
                str(spec),
            ]
        )
    return out / f"antlir-{version}-{release}.{arch}.rpm"


def _root_owner(info: tarfile.TarInfo) -> tarfile.TarInfo:
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def _deb_tar(path: Path, root: Path, entries) -> None:
    # Stream to disk: the appliance rootfses are large. The Debian payload
    # must install as root, not as whichever runner built the packages.
    with tarfile.open(path, "w:gz", format=tarfile.GNU_FORMAT, compresslevel=6) as tar:
        for entry in entries:
            tar.add(
                entry,
                arcname=f"./{entry.relative_to(root)}",
                recursive=False,
                filter=_root_owner,
            )


def make_deb(destdir: Path, out: Path, version: str, arch: str) -> Path:
    """A .deb written directly, because rpm machines rarely have dpkg."""
    deb_arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(arch, arch)
    size = (
        sum(
            p.lstat().st_size
            for p, _ in files_under(destdir)
            if p.is_file() and not p.is_symlink()
        )
        // 1024
    )
    control = f"""Package: antlir
Version: {version}
Architecture: {deb_arch}
Maintainer: Antlir <antlir@meta.com>
Installed-Size: {size}
Depends: btrfs-progs, uidmap, util-linux, python3, git, libc6, libcap2, libgcc-s1, libstdc++6
Section: devel
Priority: optional
Homepage: https://github.com/facebookincubator/antlir
Description: Prebuilt antlir2 and the bzl files that drive it
 Antlir builds operating system images with buck2. This package holds
 antlir2 built once, on its own -- the binary, its feature plugins and
 the helpers the image rules execute -- next to a git repository of the
 bzl files they came from.
 .
 A project reads those bzl files as a file:// external cell and runs
 the installed binaries from /usr/libexec/antlir, so building an image
 never compiles antlir itself. /usr/share/antlir/example is a project
 that does exactly that.
"""
    name = out / f"antlir_{version}_{deb_arch}.deb"
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        work = Path(tmp)
        (work / "debian-binary").write_text("2.0\n")
        (work / "control").write_text(control)
        with (work / "md5sums").open("w") as manifest:
            for path, installed in files_under(destdir):
                if not path.is_symlink() and path.is_file():
                    # Debian expects MD5 here as a file checksum, not for trust.
                    with path.open("rb") as file:
                        checksum = hashlib.file_digest(
                            file, lambda: hashlib.md5(usedforsecurity=False)
                        ).hexdigest()
                    print(f"{checksum}  {installed.lstrip('/')}", file=manifest)
        _deb_tar(work / "control.tar.gz", work, [work / "control", work / "md5sums"])
        _deb_tar(work / "data.tar.gz", destdir, (p for p, _ in files_under(destdir)))
        run(["ar", "qcD", "package.deb", "debian-binary", "control.tar.gz", "data.tar.gz"], cwd=work)
        (work / "package.deb").replace(name)
    return name


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--format",
        action="append",
        choices=["rpm", "deb", "tar", "stage"],
        help="what to produce, repeatable (default: tar)",
    )
    parser.add_argument(
        "--out", type=Path, default=ROOT / "buck-out" / "antlir-package"
    )
    parser.add_argument(
        "--prefix",
        type=Path,
        default=Path("/usr"),
        help="where the package will live (default: /usr)",
    )
    parser.add_argument("--version", default="0.1.0")
    parser.add_argument("--release", default="1")
    parser.add_argument(
        "--buck2",
        default="./buck2",
        help="how to run buck2 here, e.g. 'dotslash-oss buck2'",
    )
    parser.add_argument(
        "--no-strip", action="store_true", help="keep debug info in the binaries"
    )
    args = parser.parse_args()
    formats = args.format or ["tar"]
    prefix = args.prefix.expanduser()
    if not prefix.is_absolute():
        sys.exit("--prefix has to be absolute, because the example names it")
    if any(f in formats for f in ("rpm", "deb")) and prefix != Path("/usr"):
        sys.exit(
            "rpm and deb packages install under /usr; use --format stage for another prefix"
        )
    check_binary_list()
    check_appliance_list()
    args.out.mkdir(parents=True, exist_ok=True)
    arch = platform.machine()

    with tempfile.TemporaryDirectory(prefix="antlir-stage-") as tmp:
        destdir = Path(tmp) / "destdir"
        destdir.mkdir()
        commits = stage(
            shlex.split(args.buck2),
            destdir,
            prefix,
            args.version,
            strip=not args.no_strip,
        )
        produced = []
        for fmt in formats:
            if fmt == "stage":
                # Install it where --prefix says, for a machine that
                # isn't taking a package yet.
                # Replace antlir's own directories wholesale: git
                # objects are read-only, and a stale plugin from an
                # older stage shouldn't outlive the rest of it.
                staged = destdir / prefix.relative_to("/")
                for sub in (
                    "lib/antlir",
                    "lib/buck2-shims-meta.git",
                    "libexec/antlir",
                    "share/antlir",
                ):
                    old = prefix / sub
                    if old.exists():
                        for path in old.rglob("*"):
                            # Rootfs symlinks point at absolute paths in
                            # the image, not at anything here.
                            if not path.is_symlink():
                                path.chmod(0o755 if path.is_dir() else 0o644)
                        shutil.rmtree(old)
                    old.parent.mkdir(parents=True, exist_ok=True)
                    run(["cp", "-a", str(staged / sub), str(old)])
                produced.append(prefix / "libexec" / "antlir")
            elif fmt == "tar":
                produced.append(make_tar(destdir, args.out, args.version, arch))
            elif fmt == "rpm":
                produced.append(
                    make_rpm(destdir, args.out, args.version, args.release, arch)
                )
            elif fmt == "deb":
                produced.append(make_deb(destdir, args.out, args.version, arch))
    print(f"antlir {args.version} ({commits['antlir']})")
    for path in produced:
        print(path)


if __name__ == "__main__":
    main()
