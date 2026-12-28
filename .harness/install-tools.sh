#!/usr/bin/env bash
# Install pinned tools on a Linux x86_64 CI runner, checking each download.
#   install-tools.sh guards|python|java|javascript|rust
# To update a tool, change its version and its SHA-256 together.
set -euo pipefail
dir="${RUNNER_TEMP:-/tmp}/harness-tools"
mkdir -p "$dir"
fetch() { # url sha256 file
  curl -fsSL --retry 3 -o "$3" "$1"
  echo "$2  $3" | sha256sum --check --quiet -
}
unpack() { # name url sha256
  fetch "$2" "$3" "$dir/$1.tar.gz"
  tar -xzf "$dir/$1.tar.gz" -C "$dir" "$1"
  echo "installed $1"
}
gitleaks() {
  unpack gitleaks https://github.com/gitleaks/gitleaks/releases/download/v8.30.1/gitleaks_8.30.1_linux_x64.tar.gz \
    551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
}
actionlint() {
  unpack actionlint https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz \
    8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
}
trivy() {
  unpack trivy https://github.com/aquasecurity/trivy/releases/download/v0.77.0/trivy_0.77.0_Linux-64bit.tar.gz \
    c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6
}
cargo_llvm_cov() {
  unpack cargo-llvm-cov https://github.com/taiki-e/cargo-llvm-cov/releases/download/v0.9.4/cargo-llvm-cov-x86_64-unknown-linux-gnu.tar.gz \
    d01fe75620737e7319bedcee93cd3a44d312ed0c0702cff6d4ea3e1a1f98b482
}
google_java_format() {
  fetch https://github.com/google/google-java-format/releases/download/v2.0.0/google-java-format-2.0.0-all-deps.jar \
    c78feb48c549fa7114b7ea11db3b456808f7b371ffe84e6643a44dd2f9588639 "$dir/google-java-format.jar"
  printf '#!/bin/sh\nexec java -jar "%s" "$@"\n' "$dir/google-java-format.jar" >"$dir/google-java-format"
  chmod +x "$dir/google-java-format"
  echo "installed google-java-format"
}
case "${1:-}" in
  guards) gitleaks; actionlint ;;
  python | javascript) trivy ;;
  java) trivy; google_java_format ;;
  rust) trivy; cargo_llvm_cov ;;
  *) echo "usage: $0 guards|python|java|javascript|rust" >&2; exit 2 ;;
esac
if [[ -n "${GITHUB_PATH:-}" ]]; then echo "$dir" >>"$GITHUB_PATH"; fi
