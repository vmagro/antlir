# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

load("//antlir/antlir2/bzl/image:defs.bzl", "image")
load("//antlir/antlir2/bzl/package:defs.bzl", "package")

def build_appliance_from_repos(*, name: str, bootstrap: str, visibility: list[str]):
    """Build this flavor's appliance without depending on its own appliance."""
    image.layer(
        name = name + ".layer",
        build_appliance = bootstrap,
        default_flavor = name,
        features = ["antlir//antlir/antlir2/build_appliance:features"],
        visibility = [],
    )
    package.unprivileged_dir(
        name = name + ".dir",
        default_flavor = name,
        dot_meta = False,
        layer = ":" + name + ".layer",
        visibility = visibility,
    )
