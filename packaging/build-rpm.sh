#!/usr/bin/bash
# Build the Capture RPM and source RPM from the current commit.
#
#   packaging/build-rpm.sh [OUTPUT_FOLDER]        default: dist/rpm
#
# Environment:
#   CAPTURE_RELEASE     the RPM release number (default 1)
#   CAPTURE_BUILD_DIR   scratch folder (default /var/tmp/capture-rpmbuild); it is emptied first
#
# Needs: git rpm-build python3-devel python3-pip python3-setuptools python3-wheel
#        python3-numpy desktop-file-utils appstream
#
# The source archive is made from the committed files only (git archive), so the result
# depends on the commit and nothing else: file times, the build time and the build host
# name are all pinned to the commit. Building the same commit twice gives identical
# packages, which the Package workflow checks.
set -euo pipefail

root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
cd "$root"
output=$(realpath -m "${1:-dist/rpm}")
release=${CAPTURE_RELEASE:-1}

py_version=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' src/capture/__init__.py)
[ -n "$py_version" ] || { echo "Could not read the version from src/capture/__init__.py" >&2; exit 1; }
rpm_version=$(python3 packaging/release_tools.py rpm-version "$py_version")

SOURCE_DATE_EPOCH=$(git log -1 --format=%ct)
export SOURCE_DATE_EPOCH

# A fixed build folder: RPM records its path inside the packages, so a random temporary
# folder would make every build differ.
top=${CAPTURE_BUILD_DIR:-/var/tmp/capture-rpmbuild}
rm -rf "$top"
trap 'rm -rf "$top"' EXIT
mkdir -p "$top/SOURCES" "$output"
git archive --format=tar --prefix="capture-vhs-$py_version/" HEAD \
    | gzip -n > "$top/SOURCES/capture-vhs-$py_version.tar.gz"

rpmbuild -ba packaging/capture-vhs.spec \
    --define "_topdir $top" \
    --define "capture_version $rpm_version" \
    --define "capture_pyversion $py_version" \
    --define "capture_release $release" \
    --define "_buildhost capture-build" \
    --define "source_date_epoch_from_changelog 0" \
    --define "use_source_date_epoch_as_buildtime 1" \
    --define "clamp_mtime_to_source_date_epoch 1" \
    --define "build_mtime_policy clamp_to_source_date_epoch"

find "$top/RPMS" "$top/SRPMS" -name '*.rpm' -exec cp -t "$output" {} +
(cd "$output" && sha256sum -- *.rpm > SHA256SUMS)
echo "Built Capture $py_version (RPM $rpm_version-$release) in $output:"
ls -1 "$output"
