# telegraf-strata

Telegraf setup that scrapes your local **Strata** LLM server APIs and pushes
everything they report into InfluxDB — GPU load, VRAM, GPU temp, power, PCIe,
CPU, system RAM, disk read/write, decode/prefill speed, model, context
length, queue state, cache stats and per-request history.

Strata's `/metrics` endpoint already exposes all of this, so no extra
exporters (node_exporter, nvidia GPU exporter, …) are needed — one scraper
covers both inference instances.

```
┌────────────────────┐   GET /metrics, /health   ┌─────────────────────┐
│ strata @ :8080     │ ◄──────────────────────── │ telegraf            │
│ strata @ :8081     │      (strata-scraper.py)  │  inputs.exec        │──► InfluxDB
└────────────────────┘                           │  outputs.influxdb   │    :8086 (db: strata)
                                                 └─────────────────────┘
```

## Install

```bash
sudo bash install.sh
```

The installer:

1. installs `telegraf` (pacman) if missing,
2. copies `strata-scraper.py` to `/usr/local/bin/strata-scraper.py`,
3. copies `telegraf.conf` to `/etc/telegraf/telegraf.conf` (backs up any
   existing config),
4. creates the `strata` database in InfluxDB (no credentials needed),
5. enables + starts the `telegraf` service and runs a smoke test.

## Configuration

Defaults are baked into `strata-scraper.py` and can be overridden via
environment variables (see the commented `environment = [...]` block in
`telegraf.conf`):

| Variable           | Default                                              | Meaning                          |
|--------------------|------------------------------------------------------|----------------------------------|
| `STRATA_INSTANCES` | `cuda=http://10.0.0.21:8080,intel=http://10.0.0.21:8081` | `label=url` pairs to scrape |
| `STRATA_API_KEY`   | your `sk-strata-...` key from the opencode config    | bearer token for `/metrics`      |
| `STRATA_REQUESTS`  | `5`                                                  | recent completed requests to emit (`0` disables) |
| `STRATA_TIMEOUT`   | `5`                                                  | HTTP timeout per request (s)     |

InfluxDB output: `http://10.0.0.21:8086`, database `strata`, no auth
(InfluxDB v1.8). Change it in `telegraf.conf` under `[[outputs.influxdb]]`.

## Measurements

| Measurement       | Contents                                                                 |
|-------------------|--------------------------------------------------------------------------|
| `strata`          | `gpu_util`, `gpu_mem_used_bytes`, `gpu_mem_total_bytes`, `gpu_temp_c`, `gpu_power_w`, `gpu_power_limit_w`, `gpu_pcie_gen(_max)`, `gpu_pcie_width(_max)`, `gpu_pcie_rx_mb`, `gpu_pcie_tx_mb`, `cpu_percent`, `ram_used_bytes`, `ram_total_bytes`, `disk_read_mb`, `disk_write_mb`, `tok_s`, `tok_s_mean`, `prefill_tok_s_mean`, `max_context`, `gpus`, `expert_cache_mib`, `conversation_cache_mib`, `queued`, `prompt_tokens`, `generated`, `elapsed_s`, `reused`, `total_requests`, `total_prompt_tokens`, `total_output_tokens`, … Tags: `instance`, `model`, `backend`, `status`, `state`, `phase` |
| `strata_up`       | `up` (1/0) + `error` — liveness per instance                             |
| `strata_health`   | `/health` payload: `loaded`, `images`, `max_context`. Tags: `instance`, `status`, `model` |
| `strata_static`   | `gpu_name`, `cpu_name`, `cores`, `threads`, `sockets`, `numa_nodes`      |
| `strata_request`  | last N completed requests: `duration_s`, `decode_tok_s`, `hit_rate`, `prompt_tokens`, `reused`, `output_tokens`, `first_engine_token_s`. Tags: `instance`, `model`, `finish`, `client` |

## Verify

```bash
systemctl status telegraf
curl -sG 'http://10.0.0.21:8086/query' --data-urlencode 'db=strata' \
     --data-urlencode 'q=SELECT last(gpu_util), last(tok_s), last(gpu_temp_c) FROM strata'
```

Or just run the scraper directly to see raw line protocol:

```bash
/usr/local/bin/strata-scraper.py | head
```

## Grafana

Add `http://10.0.0.21:8086` as an InfluxDB data source (database `strata`)
and query e.g.:

```sql
SELECT mean("gpu_util") FROM "strata" WHERE $timeFilter GROUP BY time($interval)
SELECT mean("tok_s") FROM "strata" WHERE $timeFilter GROUP BY time($interval) fill(null)
SELECT last("gpu_mem_used_bytes") FROM "strata" WHERE $timeFilter
```