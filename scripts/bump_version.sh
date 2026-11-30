#!/usr/bin/env bash
# 版本号自增：每次改动提交前跑一次，VERSION 文件末位 +1。
#   用法： ./scripts/bump_version.sh          # 2.0.1 -> 2.0.2
#          ./scripts/bump_version.sh minor    # 2.0.2 -> 2.1.0
#          ./scripts/bump_version.sh major    # 2.1.0 -> 3.0.0
# 约定：日常改动一律不带参数（patch +1），只有策略大改/架构调整才动 minor。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VF="$ROOT/VERSION"
[ -f "$VF" ] || { echo "缺少 VERSION 文件：$VF" >&2; exit 1; }

cur="$(tr -d ' \t\r\n' < "$VF")"
IFS='.' read -r major minor patch <<< "$cur"
major="${major:-0}"; minor="${minor:-0}"; patch="${patch:-0}"

case "${1:-patch}" in
  major) major=$((major + 1)); minor=0; patch=0 ;;
  minor) minor=$((minor + 1)); patch=0 ;;
  patch) patch=$((patch + 1)) ;;
  *) echo "未知参数：$1（可选 patch|minor|major）" >&2; exit 1 ;;
esac

new="$major.$minor.$patch"
printf '%s\n' "$new" > "$VF"
echo "版本号：$cur -> $new"
