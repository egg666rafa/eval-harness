#!/bin/bash
set -eu
mkdir -p /logs/verifier
hostname > /logs/verifier/container-hostname.txt
# An isolation breach is an infrastructure error, not a wrong answer.
test ! -e /tmp/evalharness-private-marker
if test -s /logs/artifacts/submission.txt; then
    test "$(cat /logs/artifacts/submission.txt)" != "$(hostname)"
    printf '1\n' > /logs/verifier/reward.txt
else
    printf '0\n' > /logs/verifier/reward.txt
fi
