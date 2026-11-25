# ClickHouse dev/build image (Ubuntu 24.04, LLVM/clang, Rust nightly, ccache, nested Docker, gh, nvim); build from this directory.
#
# == Samples ==
# a. Root-only image
#   docker build -t ch-dev-rsrctl .
#
# b. Image with a user matching the host uid/gid (bind-mounted files keep host ownership)
#   docker build -t ch-dev-rsrctl --build-arg DEVUSER="$USER" --build-arg DEVUSER_UID="$(id -u)" --build-arg DEVUSER_GID="$(id -g)" .
#
# c. Another LLVM / Rust toolchain
#   docker build -t ch-dev-rsrctl --build-arg LLVM_VERSION=21 --build-arg RUST_TOOLCHAIN=nightly-2026-01-01 .
#
# d. Root shell in a throwaway container with the current dir mounted
#   docker run --rm -it -v "$PWD:$PWD" -w "$PWD" ch-dev-rsrctl bash

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -yq --no-install-recommends \
    ca-certificates curl wget gnupg lsb-release software-properties-common \
    cmake ninja-build ccache git rsync openssh-client python3 python3-pip \
    python3-venv perl nasm yasm gawk procps sudo zsh vim npm bat fd-find \
    htop lsof net-tools ripgrep tmux unzip \
    && rm -rf /var/lib/apt/lists/*

# Toolchains are system-wide; each ARG sits right before its step, so changing it rebuilds only from there.

# LLVM: clang-22 etc. symlinked to generic names in /usr/local/bin; cc/c++ -> clang (no gcc; rustc links via cc).
ARG LLVM_VERSION=22
RUN wget -qO /tmp/llvm.sh https://apt.llvm.org/llvm.sh \
    && bash /tmp/llvm.sh "${LLVM_VERSION}" \
    && rm -rf /tmp/llvm.sh /var/lib/apt/lists/* \
    && for f in /usr/bin/*-"${LLVM_VERSION}"; do \
         ln -sf "$f" "/usr/local/bin/$(basename "${f%-"${LLVM_VERSION}"}")"; \
       done \
    && update-alternatives --install /usr/bin/cc cc "/usr/bin/clang-${LLVM_VERSION}" 100 \
    && update-alternatives --install /usr/bin/c++ c++ "/usr/bin/clang++-${LLVM_VERSION}" 100 \
    && clang --version | grep -q "clang version ${LLVM_VERSION}\." \
    && clang++ --version | grep -q "clang version ${LLVM_VERSION}\." \
    && ld.lld --version | grep -q "LLD ${LLVM_VERSION}\."

RUN install -m 0755 -d /etc/apt/keyrings \
    && curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc \
    && . /etc/os-release \
    && echo "deb [signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" > /etc/apt/sources.list.d/docker.list \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo 'deb [signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main' > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -yq --no-install-recommends docker-ce docker-ce-cli docker-compose-plugin gh \
    && rm -rf /var/lib/apt/lists/*

RUN python3 -m pip install --break-system-packages --no-cache-dir \
    'requests>=2.25.0' 'boto3>=1.18.0' 'PyJWT>=2.4.0'

RUN arch="$(dpkg --print-architecture)" \
    && case "$arch" in amd64) suffix=x86_64;; arm64) suffix=arm64;; *) echo "unsupported arch: $arch" >&2; exit 1;; esac \
    && wget -q "https://github.com/neovim/neovim/releases/download/v0.11.4/nvim-linux-${suffix}.appimage" -O /usr/local/bin/nvim.appimage \
    && chmod +x /usr/local/bin/nvim.appimage \
    && printf '#!/bin/sh\nexec /usr/local/bin/nvim.appimage --appimage-extract-and-run "$@"\n' > /usr/local/bin/nvim \
    && chmod +x /usr/local/bin/nvim

# Rust: read-only rustup install in /opt/rust + /usr/local/bin wrappers defaulting RUSTUP_HOME; cargo cache stays in ~/.cargo.
# + the musl std for this arch: ClickHouse links Linux binaries against musl (as its CI image, ci/docker/fasttest).
ARG RUST_TOOLCHAIN=nightly-2026-11-02
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
      | RUSTUP_HOME=/opt/rust/rustup CARGO_HOME=/opt/rust/cargo \
        sh -s -- -y --no-modify-path --default-toolchain "$RUST_TOOLCHAIN" --component rust-src \
    && for p in /opt/rust/cargo/bin/*; do \
         printf '#!/bin/sh\nexport RUSTUP_HOME="${RUSTUP_HOME:-/opt/rust/rustup}"\nexec %s "$@"\n' "$p" \
           > "/usr/local/bin/$(basename "$p")"; \
         chmod 0755 "/usr/local/bin/$(basename "$p")"; \
       done \
    && case "$(dpkg --print-architecture)" in amd64) musl=x86_64-unknown-linux-musl;; arm64) musl=aarch64-unknown-linux-musl;; \
         *) echo "unsupported arch" >&2; exit 1;; esac \
    && rustup target add --toolchain "$RUST_TOOLCHAIN" "$musl" \
    && chmod -R go-w /opt/rust \
    && rustup show active-toolchain | grep -q -- "$RUST_TOOLCHAIN" \
    && rustup component list --installed | grep -q '^rust-src' \
    && rustup target list --installed | grep -qx -- "$musl" \
    && rustc --version && cargo --version

# Optional user with the host uid/gid (replaces whoever holds them); skipped without the 3 args. Image user stays root.
ARG DEVUSER
ARG DEVUSER_UID
ARG DEVUSER_GID
RUN set -e; \
    if [ -z "$DEVUSER$DEVUSER_UID$DEVUSER_GID" ]; then echo "no DEVUSER/DEVUSER_UID/DEVUSER_GID: root-only image"; exit 0; fi; \
    case "$DEVUSER" in ''|root|*[!a-zA-Z0-9_-]*) echo "invalid DEVUSER: '$DEVUSER'" >&2; exit 1;; esac; \
    case "$DEVUSER_UID" in ''|0|*[!0-9]*) echo "invalid DEVUSER_UID: '$DEVUSER_UID'" >&2; exit 1;; esac; \
    case "$DEVUSER_GID" in ''|0|*[!0-9]*) echo "invalid DEVUSER_GID: '$DEVUSER_GID'" >&2; exit 1;; esac; \
    getent passwd "$DEVUSER_UID" | cut -d: -f1 | xargs -r userdel -f || true; \
    getent group "$DEVUSER_GID" | cut -d: -f1 | xargs -r groupdel -f || true; \
    groupadd -g "$DEVUSER_GID" "$DEVUSER"; \
    useradd -m -s /bin/bash -u "$DEVUSER_UID" -g "$DEVUSER_GID" -G docker "$DEVUSER"; \
    echo "$DEVUSER ALL=(ALL) NOPASSWD:ALL" > "/etc/sudoers.d/$DEVUSER"; \
    chmod 0440 "/etc/sudoers.d/$DEVUSER"
