#!/bin/sh
# Starts the lite compose stack from scratch next to a separate Prometheus configured from
# the scrape config in docs/OPERATIONS.md, and checks it (CI job "lite").
#
#   scripts/lite_smoke.sh dist/compose-lite.yml
#
# The images the file names must already be present locally (CI builds them from the
# checkout and writes their tag into the file with deploy/make_bundle.py). Prometheus runs
# in its own container with its port published, the way docs/OPERATIONS.md describes
# "Prometheus on the same machine": both sides use the host's LAN address. Removes both at
# the end. Needs docker, curl and python3.
set -eu

file=${1:?usage: lite_smoke.sh <compose file>}
repo=$(cd "$(dirname "$0")/.." && pwd)
# The same Prometheus release the standalone stack bundles.
prom_image=$(sed -n 's/^ *image: \(prom\/prometheus:.*\)$/\1/p' "$repo/deploy/compose.standalone.yml")
[ -n "$prom_image" ] || { echo "no Prometheus image in compose.standalone.yml" >&2; exit 1; }
prom_name=vantage-lite-smoke-prometheus
# The host's LAN address: what the docs tell users to put on both sides.
addr=$(ip -4 route get 192.0.2.1 | sed -n 's/.* src \([0-9.]*\).*/\1/p')
[ -n "$addr" ] || { echo "no LAN address found" >&2; exit 1; }

dir=$(mktemp -d)
cp "$file" "$dir/compose.yml"
cd "$dir"
export VANTAGE_PROMETHEUS_URL="http://$addr:9090" VANTAGE_TLS_NAMES="$addr"
dc() { docker compose -p vantage-lite-smoke -f compose.yml "$@"; }

fail() {
    echo "FAIL: $*" >&2
    dc ps -a >&2 || true
    dc logs --no-color >&2 || true
    docker logs "$prom_name" >&2 || true
    exit 1
}
cleanup() {
    dc down -v --remove-orphans >/dev/null 2>&1 || true
    docker rm -f "$prom_name" >/dev/null 2>&1 || true
    rm -rf "$dir"
}
trap cleanup EXIT

echo "LAN address: $addr"

# VANTAGE_PROMETHEUS_URL is required: without it the file doesn't even load.
if env -u VANTAGE_PROMETHEUS_URL docker compose -p vantage-lite-smoke -f compose.yml config -q 2>/dev/null; then
    fail "the lite stack starts without VANTAGE_PROMETHEUS_URL"
fi
echo "ok: VANTAGE_PROMETHEUS_URL is required"

docker pull -q "$prom_image" >/dev/null
dc up -d --pull never || fail "the stack didn't start"

echo "Waiting for /healthz/live over HTTPS"
i=0
until curl -fsk -o /dev/null https://127.0.0.1:8443/healthz/live; do
    i=$((i + 1))
    [ "$i" -lt 90 ] || fail "/healthz/live didn't answer 200"
    sleep 2
done
echo "ok: /healthz/live"

# No bundled Prometheus: no service, no config or data volume, nothing written for it.
[ -z "$(dc ps -a --services | grep -x prometheus || true)" ] || fail "a prometheus service runs"
if docker volume ls --format '{{.Name}}' | grep -q '^vantage-lite-smoke_prometheus-\(config\|data\)$'; then
    fail "a Prometheus volume exists"
fi
dc logs --no-color init | grep -q "prometheus.yml" && fail "init wrote prometheus.yml"
echo "ok: no bundled Prometheus"

# The documented steps: copy the token and the certificate out for Prometheus.
mkdir -m 755 prom
dc cp backend:/run/secrets/prometheus_token prom/prometheus_token
dc cp frontend:/run/secrets/tls_cert prom/tls_cert
chmod 755 "$dir"
chmod 644 prom/prometheus_token prom/tls_cert  # the Prometheus image runs as nobody
python3 "$repo/scripts/lite_scrape_config.py" --address "$addr" --dir /etc/prometheus/vantage \
    > prometheus.yml
chmod 644 prometheus.yml

python3 "$repo/scripts/lite_check.py" exposure --base https://127.0.0.1:8443 \
    --token-file prom/prometheus_token || fail "nginx exposes the wrong paths"

docker run -d --name "$prom_name" -p 9090:9090 \
    -v "$dir/prometheus.yml:/etc/prometheus/prometheus.yml:ro" \
    -v "$dir/prom:/etc/prometheus/vantage:ro" \
    "$prom_image" >/dev/null || fail "the separate Prometheus didn't start"

echo "Waiting for the separate Prometheus to scrape Vantage over HTTPS"
i=0
until curl -fs 'http://127.0.0.1:9090/api/v1/query?query=up%7Bjob%3D%22vantage-backend%22%7D' \
    | grep -q ',"1"\]'; do
    i=$((i + 1))
    [ "$i" -lt 60 ] || fail "Prometheus doesn't scrape /metrics"
    sleep 3
done
echo "ok: Prometheus scrapes /metrics with the token and the pinned certificate"
# Service discovery (/sd/targets) is checked in the flow, with a device that has a target.

code=$(dc exec -T backend python -m app.cli setup-code --quiet | tail -n 1 | tr -d '\r')
case "$code" in
    ????-????-????-????) ;;
    *) fail "no setup code from the console" ;;
esac

# The ping device: the frontend container's fixed address on the stack's own network
# (private, answers ICMP, never the backend's own address).
ping_host=$(sed -n 's/^ *ipv4_address: *\([0-9.]*\).*/\1/p' compose.yml | head -n 1)
[ -n "$ping_host" ] || fail "no frontend address in the compose file"
python3 "$repo/scripts/lite_check.py" flow --base https://127.0.0.1:8443 \
    --setup-code "$code" --ping-host "$ping_host" --prometheus http://127.0.0.1:9090 \
    || fail "the lite flow failed"

echo "lite stack: all checks passed"
