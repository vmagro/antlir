#!/usr/bin/env bash
# Run from the detached consumer project (not the Antlir checkout).
set -euo pipefail
cd -- "$(dirname -- "$0")"

if [[ ${1:-} == --prebuilt ]]; then
  # Check the configured graph before executing it. The installed cell ships
  # no Rust/C++ sources, and the compiler toolchains need not exist in this
  # project. The shipped appliance may be a dependency, but its source and
  # the targets that prepare or build it may not be.
  deps=$(./buck2 cquery 'deps(//images:fedora.dir)')
  if grep -E '//third-party/rust(/|:)|^toolchains//:(rust|cxx)|:build-appliance\.tar\.zst |\.installed-dir |/build_appliance:.*\.(layer|dir) |:packager-appliance[^ ]*\.(layer|dir) ' <<< "$deps"; then
    echo 'The installed consumer graph must not compile Antlir or fetch/build its appliances.' >&2
    exit 1
  fi
  grep -q '^antlir//flavor/centos9:build-appliance ' <<< "$deps"
  echo PREBUILT_GRAPH_PASSED
elif [[ $# != 0 ]]; then
  echo "Usage: $0 [--prebuilt]" >&2
  exit 2
fi

assert_flavor() {
  local output
  output=$(./buck2 build "$1" --show-simple-output)
  cat "$output"
  grep -qxF "$2" "$output"
  grep -qxF "$3" "$output"
}

# A consumer-only flavor via the new transition, a standard flavor via the
# old default_os transition, and the implicit none from the registry.
assert_flavor //images:fedora45 fedora45 'root//flavor:fedora45'
assert_flavor //images:centos9 centos9 'antlir//flavor/centos9:centos9'
assert_flavor //images:flavor none 'antlir//antlir/antlir2/flavor:none'
dir=$(./buck2 build //images:fedora.dir --show-simple-output)
cat "$dir/etc/os-release"
grep -qxF 'ID=fedora' "$dir/etc/os-release"
grep -qxF 'VERSION_ID=45' "$dir/etc/os-release"
echo CONSUMER_CI_PASSED
