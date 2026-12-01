"""Dedicated OpenTelemetry log export for PostHog."""

from __future__ import annotations

import logging
import threading

from v2.posthog_client import posthog_config

_posthog_log = logging.getLogger("job-radar.posthog.logs")
_logger_provider = None
_handler = None
_lock = threading.Lock()


def configure_posthog_log_exporter() -> bool:
    """Export only this module's intentional service lifecycle logs to PostHog."""
    global _logger_provider, _handler
    with _lock:
        if _logger_provider is not None:
            return True
        config = posthog_config()
        if config is None:
            return False
        provider = None
        handler = None
        try:
            from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
            from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
            from opentelemetry.sdk._logs.export import BatchLogRecordProcessor

            provider = LoggerProvider()
            exporter = OTLPLogExporter(
                endpoint=f"{config[1]}/i/v1/logs",
                headers={"Authorization": f"Bearer {config[0]}"},
                timeout=5,
            )
            provider.add_log_record_processor(BatchLogRecordProcessor(exporter))
            handler = LoggingHandler(logger_provider=provider)
            _posthog_log.addHandler(handler)
            _posthog_log.setLevel(logging.INFO)
            _logger_provider, _handler = provider, handler
            _posthog_log.info(
                "service_started",
                extra={"event": "service_started", "service": "job-radar", "runtime": "fastapi"},
            )
            return True
        except Exception:
            if handler is not None:
                _posthog_log.removeHandler(handler)
                handler.close()
            if provider is not None:
                try:
                    provider.shutdown()
                except Exception:
                    pass
            _logger_provider = _handler = None
            logging.getLogger(__name__).warning("PostHog log capture setup failed")
            return False


def shutdown_posthog_log_exporter() -> None:
    """Flush and detach the dedicated exporter, allowing a clean restart."""
    global _logger_provider, _handler
    with _lock:
        if _logger_provider is None:
            return
        provider, handler = _logger_provider, _handler
        try:
            _posthog_log.info(
                "service_stopped",
                extra={"event": "service_stopped", "service": "job-radar", "runtime": "fastapi"},
            )
            provider.force_flush(timeout_millis=5000)
        except Exception:
            logging.getLogger(__name__).warning("PostHog log capture flush failed")
        finally:
            if handler is not None:
                _posthog_log.removeHandler(handler)
                handler.close()
            try:
                provider.shutdown()
            except Exception:
                logging.getLogger(__name__).warning("PostHog log capture shutdown failed")
            _logger_provider = _handler = None
