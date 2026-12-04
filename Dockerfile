# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2025 The Linux Foundation

# Extended Gerrit image with uv and gerrit-to-platform
#
# This Dockerfile extends the official Gerrit image to include:
# - uv/uvx: Fast Python package installer and runner
# - gerrit-to-platform: Tool for Gerrit to GitHub/GitLab synchronization
# - the site export tool, scripts/gerrit-site-export.py, with rsync and zstd
#
# Build:
#   docker build --build-arg GERRIT_VERSION=3.13.10-ubuntu24 -t gerrit-extended .
#
# The GitHub Action builds this file at run time with its own
# gerrit_version. The chart image, Dockerfile.chart, starts from the
# image this file builds and adds the plugin catalogue.
#
# The following plugins are already bundled in the official Gerrit image:
# - commit-message-length-validator
# - delete-project
# - download-commands
# - hooks
# - replication (removed at runtime, replaced with pull-replication)
# - reviewnotes
# - replication-api
# - avatars-gravatar
# - codemirror-editor
# - gitiles
# - plugin-manager
# - singleusergroup
# - uploadvalidator
# - webhooks

ARG GERRIT_VERSION=3.13.10-ubuntu24

# The JDK that replaces the one the Gerrit base image bundles. Every
# official Gerrit image up to 3.13.11-2-ubuntu24 ships Temurin 21.0.8,
# which carries CVE-2026-114938; 21.0.13.1 fixes it. The full JDK is
# kept, as the base image ships one with jmods. The digest pins the
# multi-arch index; Dependabot's docker ecosystem proposes updates.
FROM eclipse-temurin:21.0.13.1_2-jdk-noble@sha256:4dea56dcfa1a89832caf1ffe082c49b3878388df3ce97b7f0a49f9c4372b718c AS jdk

FROM gerritcodereview/gerrit:${GERRIT_VERSION}

LABEL org.opencontainers.image.title="Gerrit Extended"
LABEL org.opencontainers.image.description="Gerrit Code Review with uv and gerrit-to-platform"
LABEL org.opencontainers.image.source="https://github.com/lfreleng-actions/gerrit-docker-k8s"
LABEL org.opencontainers.image.licenses="Apache-2.0"

# Install dependencies as root
USER root

# Replace the base image's JDK (JAVA_HOME, first on PATH) with the
# jdk stage's. The old directory goes first, so no file from the
# bundled 21.0.8 survives a COPY that would otherwise merge into it.
# The check fails the build unless the JDK on PATH is 21.0.13.1, so a
# base image bump cannot silently bring an older JDK back.
RUN rm -rf /opt/java/openjdk
COPY --from=jdk /opt/java/openjdk /opt/java/openjdk
ENV JAVA_VERSION=jdk-21.0.13.1+2
RUN set -eux; \
    version=$(java -version 2>&1); \
    printf '%s\n' "$version"; \
    if ! printf '%s\n' "$version" | grep -qF 'version "21.0.13.1"'; then \
        echo 'The JDK on PATH is not Temurin 21.0.13.1' >&2; \
        exit 1; \
    fi

# Install Python and required packages; rsync and zstd serve the site
# export tool below. The same layer removes
# emSign ECC Root CA - G3 (GHSA-6q48-6c7w-9gw2, compromised
# intermediate keys) from the JDK trust store: Temurin drops it from
# 21.0.13+9, so the JDK copied in above already lacks it. The
# delete is conditional so a JDK that already lacks the root, as
# this one does, still builds; the final check is what the build
# guarantees. The listing is captured before it is searched so a
# failing keytool fails the build under set -e instead of reading as
# "root absent".
#
# The base image ships GerritForge.list, a plain-HTTP apt source for
# Ubuntu 18.04 ("bionic"). Nothing below comes from it, and the
# release build's egress allow-list does not admit its mirrors, so
# apt-get update would fail there. Removing the source leaves the
# installed gerrit package alone; rm -f keeps a base image without
# the file building.
#
# The Ubuntu sources point at plain HTTP. The base image ships a CA
# bundle, so they are switched to HTTPS before the first fetch, and the
# build fails if any source is still on HTTP: a base image that moved
# its sources file would otherwise go back to HTTP without a word.
#
# apt-get upgrade applies the Ubuntu security updates published since
# the base image was built, so the release Grype gate does not fail on
# fixed Ubuntu packages. It runs after the GerritForge source is gone,
# so it cannot touch the image's Gerrit package.
#
# Acquire::Retries rides out short mirror outages on every apt fetch.
RUN set -eux; \
    rm -f /etc/apt/sources.list.d/GerritForge.list; \
    sed -i 's|^URIs: http://|URIs: https://|' \
        /etc/apt/sources.list.d/ubuntu.sources; \
    if grep -rs --include='*.list' --include='*.sources' \
        '^[^#]*http://' /etc/apt; then \
        echo 'An APT source still uses plain HTTP' >&2; \
        exit 1; \
    elif [ "$?" -ne 1 ]; then \
        echo 'The APT source check could not run' >&2; \
        exit 1; \
    fi; \
    apt-get -o Acquire::Retries=5 update; \
    DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 upgrade -y; \
    apt-get -o Acquire::Retries=5 install -y --no-install-recommends \
        curl \
        ca-certificates \
        python3 \
        python3-venv \
        rsync \
        zstd; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    alias='cn_emsign_ecc_root_ca__g3,o_emudhra_technologies_limited,ou_emsign_pki,c_in [jdk]'; \
    if keytool -list -cacerts -storepass changeit -alias "$alias" >/dev/null 2>&1; then \
        keytool -delete -cacerts -storepass changeit -alias "$alias"; \
    fi; \
    listing=$(keytool -list -cacerts -storepass changeit); \
    if printf '%s\n' "$listing" | grep -qi 'emsign_ecc_root_ca__g3'; then \
        echo 'emSign ECC Root CA - G3 is still in the JDK trust store' >&2; \
        exit 1; \
    fi

# --- uv: direct binary install with SHA-256 integrity verification ----------
# Version and checksum are kept in sync by the pre-commit hook
# scripts/check-uv-checksum.sh (which also runs in CI).
#
# To update manually:
#   1. Set UV_VERSION to the desired release tag
#   2. Fetch the checksum:
#        curl -sSfL https://github.com/astral-sh/uv/releases/download/<VERSION>/uv-x86_64-unknown-linux-gnu.tar.gz.sha256
#   3. Paste the hex digest into UV_CHECKSUM below
#
# renovate: datasource=github-releases depName=astral-sh/uv
ARG UV_VERSION=0.13.4
ARG UV_CHECKSUM=2b428396f12572d4429cf210ca234dd599a33b3af0958a4d5ed569d63e3f344f

RUN set -eux; \
    UV_TARBALL="uv-x86_64-unknown-linux-gnu.tar.gz"; \
    curl -fsSL --retry 5 --retry-delay 3 --retry-connrefused \
      --retry-max-time 120 \
      "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${UV_TARBALL}" \
      -o "/tmp/${UV_TARBALL}"; \
    echo "${UV_CHECKSUM}  /tmp/${UV_TARBALL}" | sha256sum -c -; \
    tar -xzf "/tmp/${UV_TARBALL}" -C /usr/local/bin --strip-components=1; \
    rm "/tmp/${UV_TARBALL}"; \
    uv --version
ENV PATH="/usr/local/bin:${PATH}"

# Create a shared tools directory accessible by all users
ENV UV_TOOL_DIR=/opt/uv-tools
ENV UV_TOOL_BIN_DIR=/opt/uv-tools/bin
RUN mkdir -p /opt/uv-tools/bin && chmod 755 /opt/uv-tools

# --- gerrit-to-platform: top-level hash-pinned install from requirements -----
# The pinned gerrit-to-platform version (with hash) lives in
# docker/requirements.txt and is kept up-to-date automatically by Dependabot
# (pip ecosystem, directory: /docker).
#
# Installed via uv into an isolated venv to avoid PEP 668
# "externally managed environment" errors on Ubuntu 24.04+.
#
# Note: uv verifies hashes by default for any entry that includes a --hash
# line. We intentionally omit --require-hashes here, so only the explicitly
# pinned top-level package is hash-verified; transitive dependencies are not
# fully hash-locked, which matches Dependabot's single-package pin workflow.
ENV GERRIT_TOOLS_VENV=/opt/gerrit-tools
COPY docker/requirements.txt /tmp/docker-requirements.txt

RUN set -eux; \
    uv venv "$GERRIT_TOOLS_VENV"; \
    uv pip install --no-cache \
        --python "$GERRIT_TOOLS_VENV/bin/python" \
        -r /tmp/docker-requirements.txt; \
    rm /tmp/docker-requirements.txt

# --- Gerrit API scripts venv: hash-pinned requests + transitive deps ---------
# The full lock file lives in docker/requirements-scripts.txt and is
# kept up-to-date automatically by Dependabot (pip ecosystem, directory: /docker).
ENV GERRIT_SCRIPTS_VENV=/opt/gerrit-scripts
COPY docker/requirements-scripts.txt /tmp/docker-requirements-scripts.txt

RUN set -eux; \
    uv venv "$GERRIT_SCRIPTS_VENV"; \
    uv pip install --no-cache \
        --python "$GERRIT_SCRIPTS_VENV/bin/python" \
        -r /tmp/docker-requirements-scripts.txt; \
    rm /tmp/docker-requirements-scripts.txt

# --- Site export tool: standard library only, run with python3 -----------------
# The chart's admin toolbox wraps it as gerrit-site-export; backup mode
# and --exclude load gerrit_export_git.py from beside it.
COPY scripts/gerrit-site-export.py /opt/gerrit-site-export/gerrit-site-export.py
COPY scripts/gerrit_export_git.py /opt/gerrit-site-export/gerrit_export_git.py
COPY scripts/gerrit_export_host.py /opt/gerrit-site-export/gerrit_export_host.py
COPY scripts/gerrit_export_start.py /opt/gerrit-site-export/gerrit_export_start.py

# Verify installations work as root
RUN set -eux; \
    echo "=== Verifying as root ===" && \
    uv --version && \
    uvx --version && \
    test -x "$GERRIT_TOOLS_VENV/bin/change-merged" && \
    "$GERRIT_SCRIPTS_VENV/bin/python" -c "import requests; print('requests:', requests.__version__)" && \
    python3 /opt/gerrit-site-export/gerrit-site-export.py --help >/dev/null && \
    PYTHONPATH=/opt/gerrit-site-export python3 -c 'import gerrit_export_git, gerrit_export_host, gerrit_export_start' && \
    echo "=== Root verification complete ==="

# Switch back to gerrit user for normal operation
USER gerrit

# Set PATH to include uv tools and scripts venv for gerrit user
ENV PATH="$GERRIT_TOOLS_VENV/bin:$GERRIT_SCRIPTS_VENV/bin:/opt/uv-tools/bin:/usr/local/bin:${PATH}"

# Verify tools are accessible as gerrit user
RUN set -eux; \
    echo "=== Verifying as gerrit user ===" && \
    uv --version && \
    which change-merged && \
    echo "=== Gerrit user verification complete ==="

# The entrypoint and command are inherited from the base image
# No need to override them
