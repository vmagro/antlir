# Installable Antlir2

GitHub releases ship native `antlir` RPM and DEB packages, alongside the standalone build appliance rootfs tarballs. Install the package and architecture for your build host (not for the image you intend to build). Buck2 itself is still a separate tool; the demo includes the launcher pinned by this release and uses [DotSlash](https://dotslash-cli.com/).

```bash
# Fedora
sudo dnf install ./antlir-*.rpm

# Ubuntu
sudo apt install ./antlir_*.deb
```

The package supplies:

| Path | Contents |
| --- | --- |
| `/usr/lib/antlir/` | The source-free Buck cell as a local Git repository |
| `/usr/lib/buck2-shims-meta.git` | The pinned Buck2 shims, also local |
| `/usr/libexec/antlir/` | Prebuilt Antlir2 binaries, feature plugins and runtime resources |
| `/usr/libexec/antlir/appliances/` | Ready-to-use flavor and packager rootfs directories |
| `/usr/share/antlir/example/` | The same detached Fedora consumer used by release CI |

Copy the demo to a writable directory on Btrfs and follow its README. The build host also needs working subordinate UID/GID mappings and a delegated cgroup. None of the demo's Buck toolchains can compile Antlir. Buck still runs the prebuilt tools to download Fedora RPMs and build the Fedora image; the image itself is not prebuilt.

## Using the installed cell in another project

In the consumer's `.buckconfig`, make `antlir` a Git external cell:

```ini
[cells]
    antlir = antlir
[external_cells]
    antlir = git
[external_cell_antlir]
    git_origin = file:///usr/lib/antlir
    commit_hash = <commit in /usr/lib/antlir>
```

See `consumer_test/.buckconfig.template` for the remaining cell, shim and platform settings. `consumer_test/configure.py` reads both packaged Git revisions from the installation and writes the demo's `.buckconfig`. Use `[antlir2] flavors = root//flavor:flavors` (with the appropriate cell name) if the project defines its own registry. A consumer can define its own repositories independent of the appliance it uses, as the Fedora demo does.

The installed cell locates its prebuilt tools and appliances in the sibling `libexec/antlir` directory. A GitHub source cell instead builds the tools from source. Installed appliances are local paths; the demo runs its image actions on the local host.

## Building packages locally

On a Linux build host with the normal Antlir build dependencies plus `rpmbuild` and `ar`:

```bash
python3 packaging/build_package.py --format rpm --format deb --out /path/to/output
```

This compiles the tools once, builds the packager appliances, and stages the default flavor appliances. It packages the resulting payload in both formats. Standalone release tarballs are built by the release workflow's bootstrap matrix; package builds use pinned bootstrap inputs so they don't depend on an already-published asset from their own release.

Use `--format stage --prefix /path/to/isolated/prefix` to test a staged installation without changing `/usr`. The same `--prefix` option on the demo's configure script will use that tree. The staging command replaces Antlir's directories within that prefix.
