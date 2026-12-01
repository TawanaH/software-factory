#!/usr/bin/env bash
set -euo pipefail

src="$(cd "$(dirname "$0")/.." && pwd)/skills"
dest="$HOME/.claude/skills"
mkdir -p "$dest"

for dir in "$src"/*/; do
  name=$(basename "$dir")
  link="$dest/$name"
  if [[ -e "$link" && ! -L "$link" ]]; then
    echo "$link exists and is not a symlink; leaving it alone" >&2
    exit 1
  fi
  ln -sfn "${dir%/}" "$link"
  test -f "$link/SKILL.md" || { echo "$link/SKILL.md is not readable" >&2; exit 1; }
  echo "installed $name -> ${dir%/}"
done
