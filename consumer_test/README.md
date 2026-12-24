# Mocked Antlir2 consumer

This is a standalone Buck2 project. It defines Fedora 45 and its RPM repository without making Antlir core aware of Fedora. The test checks the configured Fedora, CentOS and `none` flavors, then builds a Fedora image and reads its `/etc/os-release`.

## Use a release package (no Antlir compilation)

Install the Antlir RPM or DEB from a [GitHub release](https://github.com/facebookincubator/antlir/releases). On a host with Btrfs, DotSlash, subordinate UID/GID mappings and a delegated cgroup:

```bash
cp -a /usr/share/antlir/example ~/antlir-example
cd ~/antlir-example
python3 configure.py
mkdir -p antlir2-out
bash verify.sh --prebuilt
```

`configure.py` pins the installed Antlir and shim cells by their local Git revisions and uses a toolchain cell without Rust or C++. The build uses the binaries, plugins and CentOS appliance from the package. It still downloads Fedora packages to build the new image. If testing an extracted or staged package outside `/usr`, pass its prefix (the directory containing `lib/` and `libexec/`) to `configure.py --prefix`.

## Test from source

The source CI job copies this directory out of the checkout, renders `.buckconfig.template` with the exact Antlir Git revision under test, and copies the checkout's `buck2` launcher. From there it runs `bash verify.sh`. Both modes use the same image targets and assertions.
