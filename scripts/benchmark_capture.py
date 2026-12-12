"""Run each mode in its own process. Use synthetic data and no external services."""

import json
import logging
import platform
import resource
import statistics
import sys
import time

import briefcase

mode = sys.argv[1]
if mode not in ("baseline", "inline", "background", "saturation"):
    raise SystemExit("Choose baseline, inline, background or saturation")
logging.disable(logging.WARNING)
memory = briefcase.observe("memory")
briefcase.configure_export(max_queue_size=16 if mode == "saturation" else 10000)


def classify(ticket):
    return "billing"


call = classify if mode == "baseline" else briefcase.capture(
    classify, async_capture=mode != "inline", capture_content="none",
)
samples = []
start = time.perf_counter_ns()
for _ in range(10000):
    before = time.perf_counter_ns()
    call("synthetic support request")
    samples.append((time.perf_counter_ns() - before) / 1000)
if not briefcase.shutdown(timeout=30):
    raise SystemExit("Export timed out")
elapsed = (time.perf_counter_ns() - start) / 1e9
percentiles = statistics.quantiles(samples, n=100, method="inclusive")
rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
print(json.dumps(dict(
    mode=mode, python=platform.python_version(), sdk=briefcase.__version__,
    latency_us=[round(percentiles[i - 1], 3) for i in (50, 95, 99)],
    calls_per_second=round(len(samples) / elapsed),
    peak_mib=round(rss / (1048576 if sys.platform == "darwin" else 1024), 1),
    retained=len(memory.records), **briefcase.export_stats(),
)))
