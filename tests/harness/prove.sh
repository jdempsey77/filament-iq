#!/bin/sh
# IN-1871: prove a harness scenario against real commits. Today's harness and scenario run against the app code
# (apps/) of each ref given: the scenario must FAIL at the commit before the fix and PASS at the fix.
#
#   tests/harness/prove.sh <scenario-id> <pre-fix-ref> <fix-ref>
#   tests/harness/prove.sh 19_nonrfid_swap_leftover_tray 23b8818 a0f0958
#
# The scenario's xfail block is ignored (--runxfail): the raw result at each ref is what counts. Exit 0 only when
# the pre-fix ref fails and the fix ref passes; a skip or a crash is ERROR, never PASS or FAIL. Each ref's apps/ is
# exported with `git archive` into a new directory under ${TMPDIR:-/tmp}; nothing in the checkout changes.
# PROVE_VERBOSE=1 prints each run's mismatches.
#
# A fix in print-ops (the bot bind path, print_ops scenarios): PROVE_PRINT_OPS=<print-ops checkout> makes both refs
# print-ops refs. Each ref's ui/ is exported and given to the harness as HARNESS_PRINT_OPS; filament-iq's apps/ are
# this checkout's, the same for both runs.
#   PROVE_PRINT_OPS=~/code/platform/print-ops tests/harness/prove.sh 22_bot_bind_empty_tray_reply 202b122 11b0a18
set -u
if [ $# -ne 3 ]; then
    echo "usage: $0 <scenario-id> <pre-fix-ref> <fix-ref>" >&2
    exit 2
fi
id=$1
pre=$2
fix=$3
repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel) || exit 2
py=${PYTHON:-python3}
scen="$repo/tests/harness/scenarios/$id.json"
[ -f "$scen" ] || { echo "no scenario $scen" >&2; exit 2; }
work=$(mktemp -d "${TMPDIR:-/tmp}/fiq-prove.XXXXXX") || exit 2
po=${PROVE_PRINT_OPS:-}
if [ -n "$po" ]; then
    src=$(git -C "$po" rev-parse --show-toplevel) || exit 2
    part=ui
else
    src=$repo
    part=apps
fi

run_at() {   # $1 = ref; prints PASS or FAIL; writes the run's output to $work/<sha>.out
    sha=$(git -C "$src" rev-parse --short "$1^{commit}") || { echo "ERROR"; return; }
    mkdir -p "$work/$sha"
    git -C "$src" archive "$sha" "$part" | tar -x -C "$work/$sha" || { echo "ERROR"; return; }
    if [ -n "$po" ]; then
        set -- env -u FIQ_HARNESS_APPS HARNESS_PRINT_OPS="$work/$sha"
    else
        set -- env FIQ_HARNESS_APPS="$work/$sha/apps"
    fi
    "$@" PYTHONPYCACHEPREFIX="$work/pyc-$sha" PYTHONDONTWRITEBYTECODE=1 \
        "$py" -m pytest "$repo/tests/test_consumption_harness.py::test_consumption_scenario[$id]" \
        -q -p no:cacheprovider --runxfail --rootdir "$repo" > "$work/$sha.out" 2>&1
    rc=$?
    # PASS only when the one scenario ran and passed: a skip also exits 0 (print-ops mode with a ref that has no
    # ui/bot_bind.py, or missing deps) and would print a false PROVEN, so it is ERROR.
    if [ $rc -eq 0 ] && grep -Eq '(^| )1 passed' "$work/$sha.out" && ! grep -q 'skipped' "$work/$sha.out"; then
        echo "PASS"
    elif [ $rc -eq 0 ]; then echo "ERROR"
    # FAIL only when the scenario ran and the harness check found mismatches: a crash or an import error at the ref
    # also exits 1, and counted as FAIL at the pre-fix ref it would print a false PROVEN, so it is ERROR.
    elif [ $rc -eq 1 ] && grep -Fq "AssertionError: $id (" "$work/$sha.out"; then echo "FAIL"
    else echo "ERROR"; fi
}

mismatches() {   # the check's mismatch lines from a run's output
    sed -n '/^E   *AssertionError: /,/^E   *charged=/p' "$1" | sed '$d' | sed 's/^E  *//' | head -12
}

pre_sha=$(git -C "$src" rev-parse --short "$pre^{commit}") || exit 2
fix_sha=$(git -C "$src" rev-parse --short "$fix^{commit}") || exit 2
r_pre=$(run_at "$pre")
r_fix=$(run_at "$fix")
echo "scenario $id"
[ -n "$po" ] && echo "  print-ops refs ($src); filament-iq apps from this checkout"
echo "  pre-fix $pre_sha: $r_pre"
[ "$r_pre" = "FAIL" ] && mismatches "$work/$pre_sha.out" | sed 's/^/      /'
echo "  fix     $fix_sha: $r_fix"
if [ "${PROVE_VERBOSE:-0}" = "1" ] || [ "$r_fix" != "PASS" ]; then
    mismatches "$work/$fix_sha.out" | sed 's/^/      /'
    [ "$r_fix" = "ERROR" ] && tail -20 "$work/$fix_sha.out" | sed 's/^/      /'
fi
[ "$r_pre" = "ERROR" ] && tail -20 "$work/$pre_sha.out" | sed 's/^/      /'
echo "  runs in $work"
if [ "$r_pre" = "FAIL" ] && [ "$r_fix" = "PASS" ]; then
    echo "PROVEN: fails before the fix, passes with it"
    exit 0
fi
echo "NOT PROVEN"
exit 1
