#!/usr/bin/env bash
# Install the pinned scanners on a Linux x86_64 CI runner, checking each download.
# To update one, change its version and its SHA-256 together.
set -euo pipefail
dir="${RUNNER_TEMP:-/tmp}/harness-tools"
mkdir -p "$dir"
get() { # name url sha256
  curl -fsSL --retry 3 -o "$dir/$1.tar.gz" "$2"
  echo "$3  $dir/$1.tar.gz" | sha256sum --check --quiet -
  tar -xzf "$dir/$1.tar.gz" -C "$dir" "$1"
  echo "installed $1"
}
get gitleaks https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz \
  551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
get actionlint https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz \
  8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
get trivy https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz \
  c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
if [[ -n "${GITHUB_PATH:-}" ]]; then echo "$dir" >>"$GITHUB_PATH"; fi
