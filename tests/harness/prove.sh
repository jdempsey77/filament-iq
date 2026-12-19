#!/bin/sh
# IN-1871: prove a harness scenario against real commits. Today's harness and scenario run against the app code
# (apps/) of each ref given: the scenario must FAIL at the commit before the fix and PASS at the fix.
#
#   tests/harness/prove.sh <scenario-id> <pre-fix-ref> <fix-ref>
#   tests/harness/prove.sh 19_nonrfid_swap_leftover_tray 23b8818 a0f0958
#
# The scenario's xfail block is ignored (--runxfail): the raw result at each ref is what counts. Exit 0 only when
# the pre-fix ref fails and the fix ref passes. Each ref's apps/ is exported with `git archive` into a new
# directory under ${TMPDIR:-/tmp}; nothing in the checkout changes. PROVE_VERBOSE=1 prints each run's mismatches.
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

run_at() {   # $1 = ref; prints PASS or FAIL; writes the run's output to $work/<sha>.out
    sha=$(git -C "$repo" rev-parse --short "$1^{commit}") || { echo "ERROR"; return; }
    mkdir -p "$work/$sha"
    git -C "$repo" archive "$sha" apps | tar -x -C "$work/$sha" || { echo "ERROR"; return; }
    FIQ_HARNESS_APPS="$work/$sha/apps" PYTHONPYCACHEPREFIX="$work/pyc-$sha" PYTHONDONTWRITEBYTECODE=1 \
        "$py" -m pytest "$repo/tests/test_consumption_harness.py::test_consumption_scenario[$id]" \
        -q -p no:cacheprovider --runxfail --rootdir "$repo" > "$work/$sha.out" 2>&1
    rc=$?
    if [ $rc -eq 0 ]; then echo "PASS"; elif [ $rc -eq 1 ]; then echo "FAIL"; else echo "ERROR"; fi
}

mismatches() {   # the check's mismatch lines from a run's output
    sed -n '/^E   *AssertionError: /,/^E   *charged=/p' "$1" | sed '$d' | sed 's/^E  *//' | head -12
}

pre_sha=$(git -C "$repo" rev-parse --short "$pre^{commit}")
fix_sha=$(git -C "$repo" rev-parse --short "$fix^{commit}")
r_pre=$(run_at "$pre")
r_fix=$(run_at "$fix")
echo "scenario $id"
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
