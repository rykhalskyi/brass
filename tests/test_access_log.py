import logging

from app.logging import DropProbeAccessLog, install_access_log_filters


def _record(path: str) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.1:1234", "GET", path, "1.1", 200),
        None,
    )


def test_drops_health_probe_access_logs():
    flt = DropProbeAccessLog()
    assert flt.filter(_record("/health")) is False
    assert flt.filter(_record("/health?full=1")) is False


def test_keeps_real_request_access_logs():
    flt = DropProbeAccessLog()
    assert flt.filter(_record("/v1/chat/completions")) is True
    assert flt.filter(_record("/v1/models")) is True


def test_install_is_idempotent():
    install_access_log_filters()
    install_access_log_filters()
    filters = [
        f for f in logging.getLogger("uvicorn.access").filters if isinstance(f, DropProbeAccessLog)
    ]
    assert len(filters) == 1
