#!/bin/sh
# Writes the listen and Strict-Transport-Security snippets that nginx.conf includes
# (into /tmp, the container's only writable path).
#
# VANTAGE_HTTPS=true (default): HTTPS on 8443 with the settings in tls.conf.
# VANTAGE_HTTPS=false: explicit opt-out, plain HTTP on 8443 (for a LAN without TLS, or
#   behind your own TLS proxy). VANTAGE_COOKIE_SECURE=false is needed only when browsers
#   reach Vantage without TLS; behind your own TLS proxy keep it true.
# VANTAGE_HSTS=true: send HSTS. Off by default: once a browser has seen HSTS it refuses
#   to open the dashboard while the certificate isn't trusted, which would lock out a
#   self-signed setup. Refused together with VANTAGE_HTTPS=false.
# VANTAGE_PROMETHEUS_ENDPOINTS=true: forward exactly /sd/targets and /metrics to the
#   backend on this port, for a Prometheus outside the stack (deploy/compose.lite.yml).
#   The backend still demands the Prometheus token for both. Off by default: the bundled
#   Prometheus reaches them on the internal network, so nothing new is exposed.
# Any other value stops the container from starting.
set -eu
dir=/tmp/vantage-nginx
mkdir -p "$dir"
fail() { echo "$0: $*" >&2; exit 1; }

case "${VANTAGE_HTTPS:-true}" in
    true) printf 'listen 8443 ssl;\ninclude /etc/nginx/vantage/tls.conf;\n' > "$dir/listen.conf" ;;
    false) echo 'listen 8443;' > "$dir/listen.conf"
           echo "$0: VANTAGE_HTTPS=false, serving plain HTTP (no TLS)" >&2 ;;
    *) fail "VANTAGE_HTTPS must be true or false" ;;
esac

case "${VANTAGE_HSTS:-false}" in
    true)
        [ "${VANTAGE_HTTPS:-true}" = true ] || fail "VANTAGE_HSTS=true needs VANTAGE_HTTPS=true"
        echo 'add_header Strict-Transport-Security "max-age=31536000" always;' > "$dir/hsts.conf" ;;
    false) : > "$dir/hsts.conf" ;;
    *) fail "VANTAGE_HSTS must be true or false" ;;
esac

case "${VANTAGE_PROMETHEUS_ENDPOINTS:-false}" in
    true)
        # Exact matches only, and proxy_pass with a URI: nginx sends the fixed path (plus
        # the query string), never the raw request path, so no other backend route can be
        # reached through these two (e.g. /metrics/../docs or an encoded variant).
        cat > "$dir/prometheus-endpoints.conf" <<'EOF'
location = /sd/targets {
    proxy_pass http://backend:8000/sd/targets;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
}

location = /metrics {
    proxy_pass http://backend:8000/metrics;
    proxy_set_header Host $http_host;
    proxy_set_header X-Real-IP $remote_addr;
}
EOF
        echo "$0: VANTAGE_PROMETHEUS_ENDPOINTS=true, forwarding /sd/targets and /metrics (token required)" >&2
        if [ "${VANTAGE_HTTPS:-true}" = false ]; then
            echo "$0: WARNING: VANTAGE_HTTPS=false, so the Prometheus token crosses the network unencrypted; only do this behind your own TLS proxy" >&2
        fi ;;
    false) : > "$dir/prometheus-endpoints.conf" ;;
    *) fail "VANTAGE_PROMETHEUS_ENDPOINTS must be true or false" ;;
esac
