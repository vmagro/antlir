#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

"""Configure the detached demo against an installed Antlir package."""

import argparse
import configparser
import subprocess
from pathlib import Path


def installed_commit(repo: Path) -> str:
    # A package owns these repos as root. Trust just the requested path for
    # this read, without changing the user's Git configuration.
    return subprocess.check_output(
        ["git", "-c", f"safe.directory={repo}", "-C", str(repo), "rev-parse", "HEAD"],
        text=True,
    ).strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", type=Path, default=Path("/usr"))
    args = parser.parse_args()
    prefix = args.prefix.expanduser().resolve()
    cell = prefix / "lib/antlir"
    shims = prefix / "lib/buck2-shims-meta.git"
    if not all(
        path.is_file()
        for path in (cell / ".buckroot", prefix / "libexec/antlir/antlir2", shims / "HEAD")
    ):
        parser.error(f"no complete Antlir package at {prefix}")

    root = Path(__file__).resolve().parent
    config = configparser.ConfigParser(interpolation=None)
    config.read(root / ".buckconfig.template")
    config["cells"]["toolchains"] = "prebuilt_toolchains"
    for name, repo in (("antlir", cell), ("gh_facebook_buck2_shims_meta", shims)):
        config[f"external_cell_{name}"] = {
            "git_origin": f"file://{repo}",
            "commit_hash": installed_commit(repo),
        }
    with (root / ".buckconfig").open("w") as file:
        config.write(file)


if __name__ == "__main__":
    main()
