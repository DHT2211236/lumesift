#!/bin/zsh
set -e
project_dir="${0:A:h:h}"
task_bundle="${1:-$project_dir/../outputs/LumeSift.app}"
"$project_dir/.venv/bin/python" -B "$project_dir/scripts/build_release.py" "$task_bundle"
plutil -lint "$task_bundle/Contents/Info.plist"
