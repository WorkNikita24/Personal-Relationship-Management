#!/usr/bin/env bash
set +x
set -euo pipefail
project_dir="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec bash "$project_dir/scripts/launch.sh" --stop
