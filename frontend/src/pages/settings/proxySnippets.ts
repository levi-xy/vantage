// Ready-to-paste reverse-proxy config for Settings -> Network, the same as the examples in
// docs/OPERATIONS.md ("Reverse proxy"), with the admin's names filled in. Plain text only.

export type ProxyKind = "npm" | "traefik" | "caddy" | "nginx";

export const PROXY_KINDS: { id: ProxyKind; label: string }[] = [
  { id: "npm", label: "Nginx Proxy Manager" },
  { id: "traefik", label: "Traefik" },
  { id: "caddy", label: "Caddy" },
  { id: "nginx", label: "Plain nginx" },
];

export interface Snippet {
  text: string;
  note: string;
}

const UPSTREAM_PORT = 8443;

export function proxySnippet(kind: ProxyKind, name: string, upstream: string): Snippet {
  const host = name || "vantage.example.com";
  const server = upstream || "10.0.0.5";
  switch (kind) {
    case "npm":
      return {
        text: [
          "Proxy host",
          `  Domain names:          ${host}`,
          "  Scheme:                https",
          `  Forward hostname / IP: ${server}`,
          `  Forward port:          ${UPSTREAM_PORT}`,
          "  Websockets support:    on",
        ].join("\n"),
        note: "NPM keeps the Host header and sends X-Forwarded-For by default. Don't add a proxy_set_header Host override.",
      };
    case "traefik":
      return {
        text: [
          "services:",
          "  frontend:",
          "    labels:",
          "      - traefik.enable=true",
          `      - traefik.http.routers.vantage.rule=Host(\`${host}\`)`,
          "      - traefik.http.routers.vantage.entrypoints=websecure",
          "      - traefik.http.routers.vantage.tls=true",
          `      - traefik.http.services.vantage.loadbalancer.server.port=${UPSTREAM_PORT}`,
          "      - traefik.http.services.vantage.loadbalancer.server.scheme=https",
          "      - traefik.http.services.vantage.loadbalancer.serversTransport=vantage-insecure@file",
        ].join("\n"),
        note: "Traefik must share a Docker network with the frontend service. It keeps Host and upgrades WebSockets by itself. vantage-insecure is a file-provider serversTransport with insecureSkipVerify: true for the self-signed certificate (better: rootCAs pinning Vantage's certificate).",
      };
    case "caddy":
      return {
        text: [
          `${host} {`,
          `    reverse_proxy https://${server}:${UPSTREAM_PORT} {`,
          "        header_up Host {hostport}",
          "        transport http {",
          "            tls_insecure_skip_verify",
          "        }",
          "    }",
          "}",
        ].join("\n"),
        note: "Caddy upgrades WebSockets by default. For an HTTPS upstream it sends the upstream's address as Host, so header_up Host {hostport} keeps the name the browser used. Better than skipping verification: tls_trusted_ca_certs with Vantage's certificate.",
      };
    case "nginx":
      return {
        text: [
          "map $http_upgrade $connection_upgrade {",
          "    default upgrade;",
          '    ""      close;',
          "}",
          "",
          "server {",
          "    listen 443 ssl;",
          `    server_name ${host};`,
          "    # ssl_certificate / ssl_certificate_key: your certificate",
          "",
          "    location / {",
          `        proxy_pass https://${server}:${UPSTREAM_PORT};`,
          "        proxy_http_version 1.1;",
          "        proxy_set_header Host $http_host;",
          "        proxy_set_header Upgrade $http_upgrade;",
          "        proxy_set_header Connection $connection_upgrade;",
          "        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;",
          "        proxy_set_header X-Forwarded-Proto $scheme;",
          "        proxy_read_timeout 1h;",
          "    }",
          "}",
        ].join("\n"),
        note: "$http_host keeps the port the browser used. nginx doesn't verify the upstream certificate by default.",
      };
  }
}
