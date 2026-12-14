#!/usr/bin/env bash
set -euo pipefail

# Playwright invokes apt-get through sudo, which can discard APT_CONFIG.
# On hosted Ubuntu, use the image's signed Ubuntu archives without contacting
# unrelated feeds (e.g. packages.microsoft.com). Never edit the source files.
ubuntu=/etc/apt/sources.list.d/ubuntu.sources
if [[ ${RUNNER_ENVIRONMENT:-} == github-hosted && -s "$ubuntu" ]]; then
    config=$(sudo mktemp /etc/apt/apt.conf.d/99playwright-XXXXXXXX)
    trap 'sudo rm -f -- "$config"' EXIT
    printf 'Dir::Etc::sourcelist "%s";\nDir::Etc::sourceparts "-";\n' "$ubuntu" |
        sudo tee "$config" >/dev/null
else
    echo "Using the runner's default APT sources (no hosted Ubuntu source file)."
fi

playwright install --with-deps chromium
