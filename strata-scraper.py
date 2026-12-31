#!/usr/bin/env python3
"""strata-scraper — scrape Strata inference-server metrics for Telegraf.

Strata (a local LLM server exposing an OpenAI-compatible API) reports rich
runtime stats on its ``/metrics`` endpoint: GPU utilization / VRAM / temp /
power / PCIe, CPU, system RAM, disk I/O, decode + prefill speed, model,
context length, queue state and per-request history.

This script reads one or more Strata instances, converts everything they
report into InfluxDB line protocol on stdout, ready for Telegraf's
``inputs.exec`` plugin with ``data_format = "influx"``.

Configuration (environment variables, all optional):

  STRATA_INSTANCES   comma-separated ``label=url`` pairs, e.g.
                     "cuda=http://10.0.0.21:8080,intel=http://10.0.0.21:8081"
  STRATA_API_KEY     bearer token for the Strata API (``sk-strata-...``)
  STRATA_REQUESTS    how many recent completed requests to emit (default 5,
                     set 0 to disable)
  STRATA_TIMEOUT     per-request HTTP timeout in seconds (default 5)

Measurements emitted:

  strata            everything current: hardware, engine, live state, totals
  strata_up         1 when the instance answered, 0 on failure
  strata_health     contents of /health (status, model, loaded, ...)
  strata_static     static hardware description (GPU/CPU name, cores, ...)
  strata_request    the N most recent completed requests (speed, hit rate)
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_INSTANCES = "cuda=http://10.0.0.21:8080,intel=http://10.0.0.21:8081"
DEFAULT_API_KEY = "sk-strata-vkG32yOKMZcPrI50bzaEXpqhDGzqz4ux"
DEFAULT_TIMEOUT = 5.0


# --------------------------------------------------------------------------
# line protocol helpers
# --------------------------------------------------------------------------

def esc_tag(value):
    """Escape a tag key/value for line protocol."""
    s = str(value)
    for ch in ("\\", ",", "=", " "):
        s = s.replace(ch, "\\" + ch)
    return s


def esc_str_field(value):
    """Escape a string field value for line protocol.

    Inside quoted string values only ``\\`` and ``\\"`` are valid escapes
    (telegraf's influx parser rejects ``\\ `` and ``\\,`` there); spaces,
    commas and equals signs may stay raw.
    """
    s = str(value)
    s = s.replace("\\", "\\\\")
    s = s.replace('"', '\\"')
    return s


def make_line(measurement, tags, fields, ts=None):
    """Render one line-protocol point; None if there is nothing to store."""
    field_parts = []
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, (bool, int, float)):
            # Always emit floats: InfluxDB v1 types each field once per
            # measurement, and instances may report the same metric as
            # int (cuda) or float (intel) — mixing them causes type
            # conflicts and dropped points.
            field_parts.append(f"{key}={float(value)!r}")
        else:
            field_parts.append(f'{key}="{esc_str_field(value)}"')
    if not field_parts:
        return None

    tag_parts = []
    for key, value in sorted(tags.items()):
        if value is None or value == "":
            continue
        tag_parts.append(f"{esc_tag(key)}={esc_tag(value)}")
    tag_str = ("," + ",".join(tag_parts)) if tag_parts else ""

    if ts is None:
        ts = time.time()
    return f"{measurement}{tag_str} {','.join(field_parts)} {int(ts * 1_000_000_000)}"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def fetch_json(url, api_key, timeout):
    request = urllib.request.Request(url)
    if api_key:
        request.add_header("Authorization", f"Bearer {api_key}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def parse_instances(spec):
    instances = []
    for entry in spec.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if "=" in entry:
            label, url = entry.split("=", 1)
        else:
            url = entry
            label = url
        instances.append((label.strip(), url.strip().rstrip("/")))
    return instances


# --------------------------------------------------------------------------
# per-instance scraping
# --------------------------------------------------------------------------

def scrape_instance(label, url, api_key, timeout, max_requests):
    lines = []
    now = time.time()

    health = None
    try:
        health = fetch_json(f"{url}/health", api_key, timeout)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        health_error = str(exc)
    else:
        health_error = None

    try:
        metrics = fetch_json(f"{url}/metrics", api_key, timeout)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        line = make_line("strata_up", {"instance": label}, {"up": 0, "error": str(exc)}, now)
        if line:
            lines.append(line)
        return lines
    if not isinstance(metrics, dict):
        line = make_line("strata_up", {"instance": label}, {"up": 0, "error": "bad /metrics payload"}, now)
        if line:
            lines.append(line)
        return lines

    lines.append(make_line("strata_up", {"instance": label}, {"up": 1}, now))

    # ---- /health --------------------------------------------------------
    status = None
    if isinstance(health, dict):
        status = health.get("status")
        health_line = make_line(
            "strata_health",
            {"instance": label, "status": status, "model": health.get("model")},
            {
                "loaded": health.get("loaded"),
                "images": health.get("images"),
                "image_generation": health.get("image_generation"),
                "max_context": health.get("max_context"),
            },
            now,
        )
        if health_line:
            lines.append(health_line)

    # ---- static hardware description ------------------------------------
    static = metrics.get("hardware_static") or {}
    static_line = make_line(
        "strata_static",
        {"instance": label},
        {
            "gpu_name": static.get("gpu_name"),
            "cpu_name": static.get("cpu_name"),
            "gpu_count": static.get("gpu_count"),
            "cores": static.get("cores"),
            "threads": static.get("threads"),
            "sockets": static.get("sockets"),
            "numa_nodes": static.get("numa_nodes"),
        },
        now,
    )
    if static_line:
        lines.append(static_line)

    # ---- main measurement -------------------------------------------------
    engine = metrics.get("engine") or {}
    live = metrics.get("live") or {}
    hardware = metrics.get("hardware") or {}
    totals = metrics.get("totals") or {}

    model = engine.get("model") or (health or {}).get("model")
    tags = {
        "instance": label,
        "model": model,
        "backend": engine.get("backend") or engine.get("engine"),
        "status": status,
        "state": live.get("state"),
        "phase": live.get("phase"),
    }

    fields = {
        # inference speed
        "tok_s": hardware.get("tok_s"),
        "tok_s_mean": hardware.get("tok_s_mean"),
        "prefill_tok_s_mean": hardware.get("prefill_tok_s_mean"),
        # engine / model
        "max_context": engine.get("max_context", engine.get("context")),
        "gpus": engine.get("gpus"),
        "expert_cache_mib": engine.get("expert_cache_mib"),
        "conversation_cache_mib": engine.get("conversation_cache_mib"),
        "expert_slots": engine.get("expert_slots"),
        "experts_total": engine.get("experts"),
        # live request state
        "queued": live.get("queued"),
        "prompt_tokens": live.get("prompt_tokens"),
        "generated": live.get("generated"),
        "max_tokens": live.get("max_tokens"),
        "elapsed_s": live.get("elapsed_s"),
        "reused": live.get("reused"),
        # GPU
        "gpu_util": hardware.get("gpu_util"),
        "gpu_mem_used_bytes": hardware.get("gpu_mem_used"),
        "gpu_mem_total_bytes": hardware.get("gpu_mem_total"),
        "gpu_temp_c": hardware.get("gpu_temp"),
        "gpu_power_w": hardware.get("gpu_power"),
        "gpu_power_limit_w": hardware.get("gpu_power_limit"),
        "gpu_pcie_gen": hardware.get("gpu_pcie_gen"),
        "gpu_pcie_gen_max": hardware.get("gpu_pcie_gen_max"),
        "gpu_pcie_width": hardware.get("gpu_pcie_width"),
        "gpu_pcie_width_max": hardware.get("gpu_pcie_width_max"),
        "gpu_pcie_rx_mb": hardware.get("gpu_pcie_rx_mb"),
        "gpu_pcie_tx_mb": hardware.get("gpu_pcie_tx_mb"),
        # system
        "cpu_percent": hardware.get("cpu"),
        "ram_used_bytes": hardware.get("ram_used"),
        "ram_total_bytes": hardware.get("ram_total"),
        "disk_read_mb": hardware.get("disk_read_mb"),
        "disk_write_mb": hardware.get("disk_write_mb"),
        # cumulative totals
        "total_requests": totals.get("requests"),
        "total_prompt_tokens": totals.get("prompt_tokens"),
        "total_reused_tokens": totals.get("reused"),
        "total_output_tokens": totals.get("output_tokens"),
        "total_prompt_ms": totals.get("prompt_ms"),
        "total_decode_ms": totals.get("decode_ms"),
    }

    main_line = make_line("strata", tags, fields, metrics.get("time") or now)
    if main_line:
        lines.append(main_line)

    # ---- recent completed requests ---------------------------------------
    if max_requests > 0:
        requests = metrics.get("requests") or []
        for req in requests[-max_requests:]:
            if not isinstance(req, dict):
                continue
            caller = req.get("caller") or {}
            req_line = make_line(
                "strata_request",
                {
                    "instance": label,
                    "model": model,
                    "finish": req.get("finish"),
                    "client": caller.get("client"),
                },
                {
                    "duration_s": req.get("duration_s"),
                    "prompt_tokens": req.get("prompt_tokens"),
                    "reused": req.get("reused"),
                    "output_tokens": req.get("output_tokens"),
                    "engine_generated": req.get("engine_generated"),
                    "decode_tok_s": req.get("decode_tok_s"),
                    "first_engine_token_s": req.get("first_engine_token_s"),
                    "hit_rate": req.get("hit_rate"),
                    "prompt_ms": req.get("prompt_ms"),
                    "decode_ms": req.get("decode_ms"),
                },
                req.get("time"),
            )
            if req_line:
                lines.append(req_line)

    return lines


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main():
    instances = parse_instances(os.environ.get("STRATA_INSTANCES", DEFAULT_INSTANCES))
    api_key = os.environ.get("STRATA_API_KEY", DEFAULT_API_KEY)
    timeout = float(os.environ.get("STRATA_TIMEOUT", DEFAULT_TIMEOUT))
    try:
        max_requests = int(os.environ.get("STRATA_REQUESTS", "5"))
    except ValueError:
        max_requests = 5

    lines = []
    for label, url in instances:
        try:
            lines.extend(scrape_instance(label, url, api_key, timeout, max_requests))
        except Exception as exc:  # never die: report it as a metric
            line = make_line("strata_up", {"instance": label}, {"up": 0, "error": str(exc)}, time.time())
            if line:
                lines.append(line)

    out = "\n".join(line for line in lines if line)
    if out:
        sys.stdout.write(out + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())