#!/bin/bash
set -eu
test ! -e /tests/test.sh
mkdir /tmp/evalharness-private-marker
test ! -e /logs/artifacts/submission.txt
hostname > /tmp/evalharness-private-marker/identity
sleep 3
cmp /tmp/evalharness-private-marker/identity /etc/hostname
cat /tmp/evalharness-private-marker/identity > /logs/artifacts/submission.txt
