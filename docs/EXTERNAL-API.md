# Read-only API

For a status light or a Home Assistant dashboard, create a token with just
the `status` scope in [Settings → API Access](USER-GUIDE.md#api-access).
Use the interactive reference there to try a request. A client needs no
dashboard login, CSRF token, device credentials or Prometheus access.

Use HTTPS over a trusted network or VPN. Store the token in your client's
secret store. Send `Authorization: Bearer <token>` on each request. Never
put tokens in URLs. Each token covers the whole installation for its selected
scopes. Use separate tokens for different clients so you can revoke them
independently. Logging out of the dashboard does not revoke a token. Tokens belong to the
installation, not to the admin who created them: deleting that admin's account
does not revoke them. Revoke tokens you no longer need in Settings → API Access.

## Routes

All paths below follow `/api/v1/external`. Use GET. Responses are JSON.
Dates use ISO 8601 with a UTC offset. Device IDs are UUIDs. Event IDs are integers. Lists are arrays.

| Path | Scope | Result |
| --- | --- | --- |
| `/status` | `status` | Health and counts for the installation |
| `/devices` | `devices` | Inventory and current availability |
| `/devices/{id}` | `devices` | One inventory record |
| `/devices/{id}/metrics` | `metrics` | Current numeric samples for one device |
| `/alerts` | `alerts` | Open alerts, newest first |
| `/sites` | `sites` | Health and counts grouped by site |

To discover IDs and then read samples, grant both `devices` and `metrics`.
A client configured with a known ID only needs `metrics`. Scopes are independent.

### Status and sites

```json
{
  "status": "critical",
  "devices": {"total": 12, "online": 11, "offline": 1, "unknown": 0},
  "alerts": {"critical": 0, "warning": 1, "info": 0},
  "updated_at": "2026-12-23T12:00:00Z"
}
```

The first matching condition determines health.

1. `critical` if an enabled device is offline, a critical rule is firing, or
   Vantage reports a master-key mismatch.
2. `warning` if any other alert is open or an enabled device has unknown health.
   This includes informational alerts, rules in `no_data` and other system alerts.
3. `unknown` if no devices are enabled and there are no open alerts.
4. `ok` otherwise.

Alert counts use the stored severity, even when a rule is in `no_data`.
For example, one critical rule with missing data contributes to
`alerts.critical` but gives a warning until the condition can be evaluated
again. Use `status` for a status light. The dashboard also reports issues
local to the browser connection and notification delivery that this
snapshot does not measure.

Disabled devices count toward total and unknown but do not by themselves
lower a healthy site's status. The summary timestamp is the time of the calculation. Use the device timestamps
to check when data was collected.

Each site has `name`, `status`, `devices` and `alerts`, plus `updated_at`. A null name means
“No site”. Site counts include only alerts attached to devices in that group.
System-wide alerts can therefore change overall health independently of sites.

### Devices and metrics

A device has `id`, `name`, `type_id`, `site`, `enabled`, `status`,
`checked_at` and `last_success_at`. Times can be null. Availability is
`online`, `offline` or `unknown`. The freshness window is twice the poll
interval plus 30 seconds for polled data and 90 seconds for scraped data.
Disabled devices and stale or missing observations have unknown availability.

```json
{
  "id": "00000000-0000-4000-8000-000000000001",
  "checked_at": "2026-12-23T12:00:00Z",
  "metrics": [{"name": "vantage_instance_up", "value": 1}]
}
```

Read samples by name. The API exposes current device-level values, omitting
series labels. Availability is `vantage_instance_up` for polls and `up` for
scrapes. Other samples vary by integration. Only selected exporter metrics
are available. An offline device can return just availability. An empty
array means there are no usable samples. Never substitute zero for missing
data. There is no historical query or arbitrary PromQL endpoint here.

Polled devices expose finite, unlabelled samples. Counter names end in
`_total`. For scraped devices, the API selects these values from the same
scrape as the availability check, when present.

| Integration | Additional metrics |
| --- | --- |
| Linux host | `node_load1`, `node_memory_MemAvailable_bytes`, `node_memory_MemTotal_bytes` |
| pfSense | `pf_entries`, `mem_used_percent` |
| Cloudflared | `cloudflared_tunnel_ha_connections` |
| SMART exporter | `smartctl_device_temperature_max` (current readings only), `smartctl_device_smart_status_min` across disks |

If Prometheus is unavailable or the query exceeds the proxy limit of 500
series, affected devices show unknown health. Try an individual device
request if a fleet-wide query exceeds the limit.

### Alerts

Each event includes `id`, `device_id` (nullable), `rule_name`, `severity`,
`state`, `source` and `started_at`. Both `firing` and `no_data` are open.
The source is `rule` or `system`. Clients should handle a missing device ID
and use the event ID to track an alert between reads.

## Examples

Replace the example address with your Vantage HTTPS origin, using a name
covered by the server certificate. These examples assume your secret manager
has supplied `VANTAGE_TOKEN` to the process. Keep TLS verification enabled.

### cURL

```sh
printf 'Authorization: Bearer %s\n' "$VANTAGE_TOKEN" |
  curl --fail-with-body --silent --show-error --header @- \
    https://192.0.2.10/api/v1/external/status
```

### Python

```python
import os
import http.client
import json

client = http.client.HTTPSConnection("192.0.2.10", timeout=10)
try:
    client.request("GET", "/api/v1/external/status", headers={
        "Authorization": "Bearer " + os.environ["VANTAGE_TOKEN"]
    })
    response = client.getresponse()
    if response.status != 200:
        raise RuntimeError(f"Vantage returned HTTP {response.status}")
    print(json.load(response)["status"])
finally:
    client.close()
```

### PowerShell

```powershell
$headers = @{ Authorization = "Bearer $env:VANTAGE_TOKEN" }
$result = Invoke-RestMethod -Uri "https://192.0.2.10/api/v1/external/status" -Headers $headers -MaximumRedirection 0 -TimeoutSec 10
$result.devices.online
```

### Home Assistant

Use the [RESTful integration](https://www.home-assistant.io/integrations/rest/)
to populate multiple sensors from one request. Add
`vantage_authorization: "Bearer example-token"` to `secrets.yaml`, replacing
the placeholder with the token. Merge this entry into `configuration.yaml`.

```yaml
rest:
  - resource: https://192.0.2.10/api/v1/external/status
    scan_interval: 60
    headers:
      Authorization: !secret vantage_authorization
    sensor:
      - name: Vantage health
        value_template: "{{ value_json.status }}"
      - name: Vantage offline devices
        value_template: "{{ value_json.devices.offline }}"
```

Use a separate indicator for an unavailable sensor. If Vantage cannot be
reached, the automation has no evidence that the network is healthy.

## Errors and limits

| HTTP status | Client action |
| --- | --- |
| 401 | Check the bearer header, expiry and revocation. Issue a replacement after a Vantage CLI restore. |
| 403 | Use a token with the required scope. |
| 404 | Check the device ID against inventory. |
| 422 | Check the format of the ID. |
| 429 | Wait for the number of seconds in `Retry-After` before retrying. |

Allow up to 60 requests per minute per token and 120 per minute per client
address, including failed authentication attempts in the address limit.
Clients behind the same proxy can share that limit. Limits apply per backend
process. Busy query workers can also return 429. Poll no faster than the
underlying data changes. Last-used timestamps update at most once a minute
and stay unchanged during maintenance.
