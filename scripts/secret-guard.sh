#!/usr/bin/env bash
# Pre-commit secret guard for the PUBLIC WatchDogsGo NG repo.
# Blocks a commit that would introduce a secret. This script itself is public,
# so it carries NO literal secret: device-specific values (a fleet-key
# fingerprint, a prox secret, an account path) live in
# scripts/.secret-patterns.local (gitignored), one extended-regex per line.
#
# Install as the repo hook:  ln -sf ../../scripts/secret-guard.sh .git/hooks/pre-commit
# Run manually:              bash scripts/secret-guard.sh
set -euo pipefail

# a guard that cannot read the index must stop the commit, never wave it through
if ! git rev-parse --git-dir >/dev/null 2>&1; then
    echo "secret-guard: not inside a git repository - commit blocked"; exit 1
fi
names_file=$(mktemp) || { echo "secret-guard: cannot create a temp file - commit blocked"; exit 1; }
trap 'rm -f "$names_file"' EXIT
if ! git diff --cached --name-only -z --diff-filter=ACMR > "$names_file"; then
    echo "secret-guard: cannot list the staged files - commit blocked"; exit 1
fi
[ -s "$names_file" ] || exit 0
staged=$(tr '\0' '\n' < "$names_file")
fail=0

# 1) Secret FILES that must never be tracked (NUL-separated names: real paths,
#    never git's quoted display form).
while IFS= read -r -d '' f; do
    [ -z "$f" ] && continue
    case "$f" in
        secrets.conf.example|*/secrets.conf.example) ;;          # the public template
        secrets.conf|*/secrets.conf|secrets.conf.*|*/secrets.conf.*|secrets.conf~|*/secrets.conf~|\
        *.key|*.key.*|*.key~|fleet.key|*/fleet.key|prox.txt|*/prox.txt|prox_keys.json|*/prox_keys.json|\
        .watchdogs_meshcore_key*|*/.watchdogs_meshcore_key*|.watchdogs_meshcore.json*|*/.watchdogs_meshcore.json*|\
        .janos_meshcore*|*/.janos_meshcore*|.watchdogs_reticulum*|*/.watchdogs_reticulum*|\
        prox_keys.json*|*/prox_keys.json*|fleet.key*|*/fleet.key*|\
        wpasec_cracked.json*|*/wpasec_cracked.json*|*.potfile|.env|.env.*|*/.env|*/.env.*|\
        .wdgo/*|*/.wdgo/*|*.secret-patterns.local)
            echo "BLOCKED file: $f  (secret file — keep it gitignored)"; fail=1 ;;
    esac
done < "$names_file"

# 2) Secret CONTENT: the FULL staged blob of every staged file (binary ones too),
#    not only the added diff lines. Placeholder TOKENS are cut out (never the whole
#    line, so a real value next to an example on the same line is still caught).
scan_file=$(mktemp) || { echo "secret-guard: cannot create a temp file - commit blocked"; exit 1; }
trap 'rm -f "$names_file" "$scan_file"' EXIT
while IFS= read -r -d '' f; do
    [ -z "$f" ] && continue
    if ! git cat-file -p ":$f" >> "$scan_file"; then
        echo "secret-guard: cannot read the staged $f - commit blocked"; exit 1
    fi
    printf '\n' >> "$scan_file"
done < "$names_file"
if ! LC_ALL=C sed -E -i.bak \
        -e 's/your-[a-z0-9-]*(key|token|name|pass)[a-z0-9_-]*//g' \
        -e 's/<[a-z0-9_-]+>//g' -e 's/[xX]{4,}//g' -e 's/0{16,}//g' \
        -e 's/[Pp][Ll][Aa][Cc][Ee][Hh][Oo][Ll][Dd][Ee][Rr]//g' -e 's/[a-z0-9_-]*-here//g' \
        "$scan_file"; then
    echo "secret-guard: cannot prepare the content scan - commit blocked"; exit 1
fi
rm -f "$scan_file.bak"

# grep: 0 = found (block), 1 = not found, anything else = the scan itself failed (block)
check() {
    local rc=0
    LC_ALL=C grep -aqE -e "$1" "$scan_file" || rc=$?
    if [ "$rc" -eq 0 ]; then echo "BLOCKED content: $2"; fail=1
    elif [ "$rc" -ne 1 ]; then echo "secret-guard: content scan failed ($2) - commit blocked"; fail=1; fi
}
check 'BEGIN ([A-Z0-9]+ )?PRIVATE KEY'              "private key material"
check 'WDGFLEET1:[0-9a-fA-F]{32}'                    "fleet key export line"
check '(WDG_WPASEC_KEY|WARDRIVE_API_KEY|WIGLE_[A-Z_]+|WDG_[A-Z_]*KEY)=[0-9a-fA-F]{16,}' "real API key value"
check '/(Users|home)/[a-z0-9_.-]+/\.wdgo' "private home secret dir"

# 3) Device-specific literal patterns (gitignored, never committed). A pattern that
#    grep cannot use (a typo) stops the commit too - it would silently protect nothing.
root=$(git rev-parse --show-toplevel) || { echo "secret-guard: no work tree - commit blocked"; exit 1; }
pat="$root/scripts/.secret-patterns.local"
if [ -f "$pat" ]; then
    while IFS= read -r rx || [ -n "$rx" ]; do
        [ -z "$rx" ] && continue
        case "$rx" in \#*) continue ;; esac
        check "$rx" "matches a local secret pattern"
    done < "$pat"
fi

if [ "$fail" = 1 ]; then
    echo ""
    echo "Commit blocked by scripts/secret-guard.sh — a secret would reach the PUBLIC repo."
    echo "Fix the value, use a placeholder, or gitignore the file."
    echo "Override only if you are certain it is NOT a secret:  git commit --no-verify"
    exit 1
fi
exit 0
