#!/bin/bash
# Inspects a built B image, offline in a container of it. One line per finding: NOGIT (no repository at /testbed),
# UNTRACKED <path> (untracked or ignored, outside dependency directories and lockfiles), COPY <dist-info> (the project
# installed as a copy of /testbed), NODECOPY <path> (a package of this repository copied into node_modules).
cd /testbed 2>/dev/null || { echo NOGIT; exit 0; }
git config --global --add safe.directory /testbed 2>/dev/null
git rev-parse --git-dir >/dev/null 2>&1 || { echo NOGIT; exit 0; }
DEPS='(^|/)(node_modules|\.pnpm-store|\.yarn|bower_components|\.venv|venv|\.tox|\.nox|vendor|\.bundle|\.gradle|[^/]*\.egg-info)(/|$)'
LOCKS='(^|/)(package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|Cargo\.lock|go\.sum|composer\.lock|Gemfile\.lock|poetry\.lock|uv\.lock|Pipfile\.lock|\.pnp\.c?js|\.pnp\.loader\.mjs)$'
git status --porcelain --ignored --untracked-files=all -z 2>/dev/null | tr '\0' '\n' | sed -n 's/^\(??\|!!\) //p' \
    | grep -Ev "$DEPS" | grep -Ev "$LOCKS" | head -50 | sed 's/^/UNTRACKED /'
find / -xdev \( -path /proc -o -path /sys \) -prune -o -type f -name direct_url.json -path '*-info/*' -print 2>/dev/null \
    | while read -r f; do
        grep -q '"file:///testbed' "$f" && ! grep -Eq '"editable" *: *true' "$f" && echo "COPY ${f%/direct_url.json}"
    done | head -20
git ls-files -z -- '*package.json' 2>/dev/null | tr '\0' '\n' | grep -v '/node_modules/' | while read -r manifest; do
    sed -n 's/^[[:space:]]*"name"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$manifest" | head -1
done | sort -u | while read -r name; do
    [ -n "$name" ] || continue
    find /testbed -maxdepth 8 -path "*/node_modules/$name" -not -path "*/node_modules/*/node_modules/$name" 2>/dev/null \
        | while read -r dir; do [ -L "$dir" ] || echo "NODECOPY ${dir#/testbed/}"; done
done | head -20
