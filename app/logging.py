"""Access-log tuning.

Kubernetes readiness/liveness probes hit ``/health`` every 10-30s; logging each
one floods the container logs. Answer them normally but skip their access-log
lines, keeping real request logs.
"""

import logging

PROBE_PATHS = frozenset({"/health"})


class DropProbeAccessLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn logs: "%s - %s %s HTTP/%s %d" with args
        # (client_addr, method, full_path, http_version, status_code).
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3:
            path = str(args[2]).split("?", 1)[0]
            if path in PROBE_PATHS:
                return False
        return True


def install_access_log_filters() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, DropProbeAccessLog) for f in access.filters):
        access.addFilter(DropProbeAccessLog())
