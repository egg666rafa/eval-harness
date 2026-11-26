set -eu
root="$1"
phase="$2"
test ! -e /var/run/docker.sock
test -S /control/docker.sock
fixed='tasks scb-graders verifier-cache nginx-packages manifest.json parity.json scb-index.json support-images.json'
case "$phase" in
  admit) fixed="$fixed oracle-tasks legacy-ctrf scb-controls control-index.json"; test ! -e /secrets/official.json;;
  live|rsi-fixture|rsi-paired) fixed="$fixed isolated-admission-receipt.json";;
  *) exit 64;;
esac
for f in $fixed; do
  awk -v f="$root/$f" '$5==f && $6 ~ /(^|,)ro(,|$)/ {ok=1} END {exit !ok}' /proc/self/mountinfo
done
docker version --format '{{.Server.Version}}' > "$root/isolated-docker-version.txt"
docker compose version --short > "$root/isolated-compose-version.txt"
python -X utf8 -m pip freeze > "$root/executor-dependencies.lock.txt"
if [ "$phase" = admit ]; then
  exec python -X utf8 -m eval_harness admit --run-dir "$root"
fi
export PYTHONPATH=/opt/standalone
case "$phase" in
  rsi-fixture) test ! -e /secrets/official.json; test ! -e /rsi-budget; exec python -X utf8 -m harbor_bridge.rsi_phase --root "$root" --fixture;;
  rsi-paired) test -f /rsi-budget/spend.sqlite; exec python -X utf8 -m harbor_bridge.rsi_phase --root "$root" --credential /secrets/official.json;;
esac
exec python -X utf8 -m eval_harness live --run-dir "$root" --credential /secrets/official.json --allow-paid
