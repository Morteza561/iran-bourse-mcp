"""Per-call diagnostics. No arguments, URLs, response content or user identifiers."""

import logging
import time
from collections import Counter, defaultdict, deque
from contextlib import contextmanager
from contextvars import ContextVar
from math import ceil

_counts = ContextVar("request_counts", default=None)
_recent = defaultdict(lambda: deque(maxlen=200))
_totals = Counter()
_active_reads = 0


def interactive_read():
    return _active_reads > 0


def summary():
    hits = sum(_totals[k] for k in ("memory", "disk", "shared"))
    reads = hits + _totals["miss"]
    return {
        "since_process_start": dict(_totals),
        "document_hit_pct": round(100 * hits / reads, 1) if reads else None,
        "recent_p95_ms": {k: sorted(v)[ceil(0.95 * len(v)) - 1] for k, v in _recent.items() if v},
    }


def count(event):
    counts = _counts.get()
    if counts is not None:
        counts[event] += 1


async def request_started(request):
    count("http")
    host = request.url.host
    if host == "codal.ir" or host.endswith(".codal.ir"):
        count("codal")


@contextmanager
def measure(tool):
    global _active_reads
    priority = tool in ("financial_statements", "codal_letter", "monthly_activity", "codal_attachment")
    _active_reads += priority
    counts = Counter()
    token = _counts.set(counts)
    started = time.monotonic()
    outcome = "error"
    try:
        yield counts
        outcome = "partial" if counts["partial"] else "ok"
    finally:
        _active_reads -= priority
        _counts.reset(token)
        _totals.update(counts)
        _totals["outcome_" + outcome] += 1
        elapsed = round(1000 * (time.monotonic() - started), 1)
        _recent[tool].append(elapsed)
        window = sorted(_recent[tool])
        hits = counts["memory"] + counts["disk"] + counts["shared"]
        total = hits + counts["miss"]
        logging.getLogger(__name__).info(
            "tool=%s outcome=%s ms=%s samples=%d p50_ms=%s p95_ms=%s http_requests=%d codal_requests=%d "
            "doc_memory=%d doc_disk=%d doc_shared=%d doc_miss=%d doc_hit_pct=%s",
            tool,
            outcome,
            elapsed,
            len(window),
            window[ceil(len(window) * 0.50) - 1],
            window[ceil(len(window) * 0.95) - 1],
            counts["http"],
            counts["codal"],
            counts["memory"],
            counts["disk"],
            counts["shared"],
            counts["miss"],
            round(hits * 100 / total, 1) if total else "na",
        )
