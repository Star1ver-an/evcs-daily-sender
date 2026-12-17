#!/bin/sh
# No host network, secrets, runtime files or live plan. File ownership tests use tmpfs only.
set -eu
cd "$(dirname "$0")/.."
image='python:3.13-slim@sha256:6d68eb6310a906f26c7638eb6ea7557d4261662df3181af2f80f1f9a7e34c549'
docker run --rm --pull=never --network none --read-only --cap-drop ALL \
  --cap-add CHOWN --cap-add FOWNER --cap-add DAC_OVERRIDE --cap-add FSETID \
  --tmpfs /tmp:rw,nosuid,nodev,noexec,mode=1777,size=32m \
  -e PYTHONPATH=/app -v "$PWD/app:/app:ro" -v "$PWD/tests:/tests:ro" \
  -v "$PWD/ops:/ops:ro" -v "$PWD/plan.example:/plan.toml:ro" \
  "$image" python -B -m unittest discover -s /tests

for plan in --fixed --continuous --managed; do
docker run --rm --pull=never --network none --read-only --cap-drop ALL \
  --cap-add CHOWN --cap-add FOWNER --cap-add DAC_OVERRIDE --cap-add FSETID \
  --cap-add SETUID --cap-add SETGID --cap-add KILL \
  --tmpfs /work:rw,nosuid,nodev,noexec,mode=0755,size=8m \
  --tmpfs /input:rw,nosuid,nodev,noexec,mode=0755,size=8m \
  --tmpfs /export:rw,nosuid,nodev,noexec,mode=0755,size=8m \
  --tmpfs /bridge:rw,nosuid,nodev,noexec,mode=0755,size=8m \
  --tmpfs /records:rw,nosuid,nodev,noexec,mode=0755,size=8m \
  --tmpfs /run/secrets:rw,nosuid,nodev,noexec,mode=0755,size=8m \
  -v "$PWD/app:/app:ro" -v "$PWD/tests:/tests:ro" -v "$PWD/plan.example:/plan.toml:ro" \
  "$image" python -IB /tests/isolated.py "$plan"
done
