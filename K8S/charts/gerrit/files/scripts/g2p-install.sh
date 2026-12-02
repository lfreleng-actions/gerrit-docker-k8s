#!/bin/sh
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation

# Install the gerrit-to-platform hooks.g2p names in place of the
# image's: GERRIT_G2P_VERSION, a release from PyPI, or
# GERRIT_G2P_COMMIT, a commit in GERRIT_G2P_REPOSITORY. The venv goes
# to GERRIT_G2P_VENV, /opt/gerrit-tools by default, an emptyDir that
# shadows the image's venv at the same path, so the hook links
# site-init makes and the entry points' shebangs stay valid. Any
# failure exits non-zero, so the pod never starts on a missing or
# half-installed copy, nor falls back to the image's silently.

set -eu

venv=${GERRIT_G2P_VENV:-/opt/gerrit-tools}
version=${GERRIT_G2P_VERSION:-}
commit=${GERRIT_G2P_COMMIT:-}
repository=${GERRIT_G2P_REPOSITORY:-}

if [ -n "$version" ] && [ -n "$commit" ]; then
  echo "ERROR: set GERRIT_G2P_VERSION or GERRIT_G2P_COMMIT, not both" >&2
  exit 1
fi
if [ -n "$version" ]; then
  requirement="gerrit-to-platform==$version"
elif [ -n "$commit" ]; then
  if [ -z "$repository" ]; then
    echo "ERROR: GERRIT_G2P_COMMIT needs GERRIT_G2P_REPOSITORY" >&2
    exit 1
  fi
  # A repository at the host root needs a path before @<commit>, or
  # the URL reads the host as credentials and the commit as the host
  case ${repository#https://} in
    */*) ;;
    *) repository="$repository/" ;;
  esac
  requirement="gerrit-to-platform @ git+$repository@$commit"
else
  echo "ERROR: set GERRIT_G2P_VERSION or GERRIT_G2P_COMMIT" >&2
  exit 1
fi

# The volume outlives a restart of this container: empty it, so uv
# creates the venv afresh rather than refuse an existing one
find "$venv" -mindepth 1 -maxdepth 1 -exec rm -rf {} +

# The image's python3, never one uv would download
export UV_PYTHON_DOWNLOADS=never
uv venv --python python3 "$venv"
uv pip install --python "$venv/bin/python" "$requirement"

for name in change-merged comment-added patchset-created; do
  if [ ! -f "$venv/bin/$name" ] || [ ! -x "$venv/bin/$name" ]; then
    echo "ERROR: gerrit-to-platform installed no $venv/bin/$name" >&2
    exit 1
  fi
done

installed=$("$venv/bin/python" -c \
  'import importlib.metadata as m; print(m.version("gerrit-to-platform"))')
if [ -n "$commit" ]; then
  echo "Installed gerrit-to-platform $installed from $repository at $commit"
else
  echo "Installed gerrit-to-platform $installed from PyPI"
fi
echo "Packages in $venv:"
uv pip freeze --python "$venv/bin/python"
