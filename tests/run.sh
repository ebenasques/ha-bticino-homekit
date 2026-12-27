#!/bin/sh
# Runs the tests at the same time, each in its own process.  usage: tests/run.sh [python]
cd "$(dirname "$0")" || exit 1
PY="${1:-python3}"
OUT=$(mktemp -d)
TESTS=$("$PY" -c 'import unittest,test_core,test_ha,test_recording
def flat(s):
    for x in s:
        if isinstance(x, unittest.TestSuite): yield from flat(x)
        else: yield x.id()
for t in (test_core,test_ha,test_recording): print("\n".join(flat(unittest.defaultTestLoader.loadTestsFromModule(t))))')
for t in $TESTS; do ( "$PY" -W ignore::DeprecationWarning -m unittest "$t" > "$OUT/$t" 2>&1; echo $? > "$OUT/$t.rc" ) & done
wait
bad=0; n=0
for t in $TESTS; do n=$((n+1)); [ "$(cat "$OUT/$t.rc")" = 0 ] || { bad=$((bad+1)); echo "FAIL $t"; tail -25 "$OUT/$t"; }; done
rm -r "$OUT"; echo "$((n-bad)) of $n passed"; [ "$bad" = 0 ]
