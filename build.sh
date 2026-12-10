#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

here=$(cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd)
parent=$(dirname -- "$here")
if [[ -d "$parent/kernel-7.3" ]]; then
    workspace=$(dirname -- "$parent")
else
    workspace="$parent"
fi

exec python3 "$here/build_kernel.py" --workspace "$workspace" "${@:-FOGOS}"
