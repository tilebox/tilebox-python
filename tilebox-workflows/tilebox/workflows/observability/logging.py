# allow the logging module name which shadows the builtin:
import contextlib
import logging
import os
import platform
import re
import sys
import threading
import traceback
from contextvars import ContextVar
from copy import copy
from datetime import UTC, datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from typing import Any, ClassVar, TextIO
from uuid import UUID, uuid4

import msgspec
from opentelemetry.exporter.otlp.proto.http.log_exporter import (
    DEFAULT_LOGS_EXPORT_PATH,
    OTLPLogExporter,
)
from opentelemetry.logs import LogRecord, SeverityNumber, get_logger_provider
from opentelemetry.logs import get_logger as get_otel_logger
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import (
    HOST_ARCH,
    HOST_NAME,
    OS_TYPE,
    PROCESS_PID,
    SERVICE_INSTANCE_ID,
    SERVICE_NAME,
    SERVICE_NAMESPACE,
    SERVICE_VERSION,
    Resource,
)
from opentelemetry.semconv.attributes import exception_attributes

from tilebox.workflows._serialization import encode_log_value, normalize_log_value
from tilebox.workflows.observability._log_stream import _OTLPQueueHandler, managed_log_queue
from tilebox.workflows.observability._logging import (
    StructuredLogger as StructuredLogger,  # noqa: PLC0414 -- public compatibility alias
)
from tilebox.workflows.observability._logging import (
    _record_attributes,
    _std_to_otel_severity,
    internal_logger,
    root_logger,
    task_logger,
)

# prefix for stdlib loggers
_DEFAULT_SERVICE_NAME = "tilebox-python"

_AXIOM_ENDPOINT = "https://api.axiom.co/v1/logs"
_AXIOM_LOGS_DATASET_ENV_VAR = "AXIOM_LOGS_DATASET"
_AXIOM_API_KEY_ENV_VAR = "AXIOM_API_KEY"

_OTEL_LOGS_ENDPOINT_ENV_VAR = "OTEL_LOGS_ENDPOINT"
_OTEL_EXPORT_INTERVAL_ENV_VAR = "OTEL_EXPORT_INTERVAL"

# Use the CLI's runtime identity, or generate one per process for direct runners.
_instance_id = os.environ.get("TILEBOX_RUNTIME_ID") or str(uuid4())
_instance_id = str(UUID(_instance_id))


def _get_default_resource(service: str | Resource | None = None) -> Resource:
    """Build Tilebox defaults, then apply explicitly configured resource attributes."""
    service_name = service if isinstance(service, str) else _DEFAULT_SERVICE_NAME

    workflows_version = "dev"
    with contextlib.suppress(PackageNotFoundError):
        workflows_version = version("tilebox-workflows")

    uname = platform.uname()
    resource = Resource.create(
        attributes={
            SERVICE_NAMESPACE: "tilebox.workflows",
            SERVICE_NAME: service_name,
            SERVICE_INSTANCE_ID: _instance_id,
            SERVICE_VERSION: workflows_version,
            PROCESS_PID: os.getpid(),
            HOST_NAME: uname.node,
            HOST_ARCH: uname.machine.lower(),
            OS_TYPE: uname.system.lower(),
        }
    )
    return resource.merge(service) if isinstance(service, Resource) else resource


def _sanitize_otel_attribute_value(
    value: Any,
) -> str | bool | int | float | bytes | list[str | bool | int | float | bytes]:
    if isinstance(value, str | bool | int | float | bytes):
        return value

    if isinstance(value, list):
        return [
            item if isinstance(item, str | bool | int | float) else msgspec.json.encode(item).decode() for item in value
        ]
    # OTEL span attributes cannot contain mappings; retain their JSON representation.
    return msgspec.json.encode(value).decode()


def _sanitize_otel_attributes(attributes: dict[str, Any]) -> dict[str, Any]:
    return {str(key): _sanitize_otel_attribute_value(value) for key, value in attributes.items()}


class OTELLoggingHandler(logging.Handler):
    def __init__(self, level: int = logging.NOTSET, logger_provider: LoggerProvider | None = None) -> None:
        super().__init__(level)
        self._logger_provider = logger_provider or get_logger_provider()
        self._emitting = ContextVar("tilebox_otel_emitting", default=False)

    def emit(self, record: logging.LogRecord) -> None:
        # Export processors can log themselves; do not recursively export those records.
        if self._emitting.get():
            return
        token = self._emitting.set(True)
        try:
            get_otel_logger(record.name, logger_provider=self._logger_provider).emit(
                LogRecord(
                    timestamp=int(record.created * 1e9),
                    severity_number=SeverityNumber(_std_to_otel_severity(record.levelno)),
                    severity_text={"WARNING": "WARN", "CRITICAL": "FATAL"}.get(record.levelname, record.levelname),
                    body=self.format(record) if self.formatter else record.getMessage(),
                    attributes=self._get_attributes(record),
                )
            )
        finally:
            self._emitting.reset(token)

    def flush(self) -> None:
        if callable(force_flush := getattr(self._logger_provider, "force_flush", None)):
            # Match OTEL's handler: flushing under the logging lock can deadlock.
            # Do not prolong process exit after a runtime's bounded final flush.
            threading.Thread(target=force_flush, daemon=True).start()

    def _get_attributes(self, record: logging.LogRecord) -> dict[str, Any]:
        cached = getattr(record, "_tilebox_otel_attributes", None)
        if cached is not None:
            return cached
        attributes = _sanitize_otel_attributes(_record_attributes(record))

        # Export only task context and exception details, not stdlib logging metadata.
        if record.exc_info:
            exctype, value, tb = record.exc_info
            if exctype is not None:
                attributes[exception_attributes.EXCEPTION_TYPE] = exctype.__name__
            if value is not None and value.args:
                attributes[exception_attributes.EXCEPTION_MESSAGE] = _sanitize_otel_attribute_value(
                    normalize_log_value(value.args[0])
                )
            if tb is not None:
                # https://github.com/open-telemetry/opentelemetry-specification/blob/9fa7c656b26647b27e485a6af7e38dc716eba98a/specification/trace/semantic_conventions/exceptions.md#stacktrace-representation
                attributes[exception_attributes.EXCEPTION_STACKTRACE] = "".join(
                    traceback.format_exception(*record.exc_info)
                )
        record._tilebox_otel_attributes = attributes  # noqa: SLF001 -- shared across OTEL handlers for this record
        return attributes


_api_handler: OTELLoggingHandler | None = None
_initialization_lock = threading.Lock()
_console_handlers: list[logging.Handler] = []
_console_configured = False

if managed_log_queue is not None:
    root_logger.addHandler(_OTLPQueueHandler(managed_log_queue))


def _remove_console_handlers() -> None:
    for handler in _console_handlers:
        root_logger.removeHandler(handler)
        handler.close()
    _console_handlers.clear()


def _add_console_handler(level: int, stream: TextIO, formatter: logging.Formatter) -> None:
    handler = logging.StreamHandler(stream)
    handler.setLevel(level)
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)
    _console_handlers.append(handler)


def _configure_runtime_logging() -> None:
    """Add a default console for direct runners unless explicitly configured or disabled."""
    with _initialization_lock:
        if managed_log_queue is None and not _console_configured and not _console_handlers:
            _add_console_handler(logging.NOTSET, sys.stdout, ColorfulConsoleFormatter())


def configure_log_level(level: int = logging.INFO, *, tilebox_debug: bool = False) -> None:
    """Set process-wide log thresholds for task logs and internal Tilebox diagnostics.

    Overrides the startup values read from `TILEBOX_LOG_LEVEL` (`INFO` by default) and
    `TILEBOX_DEBUG` (`False` by default) without modifying installed console or export handlers.
    Every call sets both loggers, so omitting `tilebox_debug` resets internal diagnostics to
    `logging.ERROR` even if `TILEBOX_DEBUG` was set.

    Args:
        level: Minimum severity emitted by task loggers, including `context.logger`.
        tilebox_debug: When `True`, sets internal Tilebox runner diagnostics to `logging.DEBUG`;
            when `False`, keeps them at `logging.ERROR`.
    """
    task_logger.setLevel(level)
    internal_logger.setLevel(logging.DEBUG if tilebox_debug else logging.ERROR)


def initialize_logging(url: str, token: str | None, service: str | None = None) -> None:
    """Initialize process-wide API and local logging once; the first destination wins.

    Both loggers propagate to one API handler at NOTSET. Thresholds belong to the
    loggers, so every accepted record is exported regardless of its source.
    """
    global _api_handler  # noqa: PLW0603 -- process-wide initialization shared by all startup paths
    _configure_runtime_logging()
    with _initialization_lock:
        if _api_handler is not None:
            return

        # CLI runtimes own the final, bounded flush. An additional OTEL atexit
        # shutdown could wait indefinitely on an exporter after that deadline.
        provider = LoggerProvider(
            resource=_get_default_resource(service),
            shutdown_on_exit=not bool(os.environ.get("TILEBOX_WORKER_ADDRESS")),
        )
        processor = _otel_log_exporter(endpoint=url, headers={"Authorization": f"Bearer {token}"} if token else None)
        provider.add_log_record_processor(processor)
        handler = OTELLoggingHandler(level=logging.NOTSET, logger_provider=provider)
        root_logger.addHandler(handler)
        _api_handler = handler


def flush_api_logging(timeout_millis: int = 1000) -> None:
    """Flush the managed API exporter without waiting indefinitely."""
    handler = _api_handler
    if handler is None:
        return
    force_flush = getattr(handler._logger_provider, "force_flush", None)  # noqa: SLF001
    if callable(force_flush):
        # BatchLogRecordProcessor currently ignores its timeout argument.
        # Bound our wait without making the export thread block process exit.
        flush = threading.Thread(target=force_flush, kwargs={"timeout_millis": timeout_millis}, daemon=True)
        flush.start()
        flush.join(timeout=timeout_millis / 1000)


def _otel_log_exporter(
    endpoint: str | None = None,
    headers: dict[str, str] | None = None,
    export_interval: timedelta | None = None,
) -> BatchLogRecordProcessor:
    if endpoint is None:
        endpoint = os.environ.get(_OTEL_LOGS_ENDPOINT_ENV_VAR, None)
    if endpoint is None:
        raise ValueError(
            f"No OTEL logs endpoint provided and no {_OTEL_LOGS_ENDPOINT_ENV_VAR} environment variable set. Please "
            f"specify an endpoint using the endpoint argument or the environment variable."
        )

    if not endpoint.endswith(DEFAULT_LOGS_EXPORT_PATH):
        endpoint = f"{endpoint.rstrip('/')}/{DEFAULT_LOGS_EXPORT_PATH}"

    if export_interval is None:
        export_interval_env = os.environ.get(_OTEL_EXPORT_INTERVAL_ENV_VAR, None)
        if export_interval_env is not None:
            export_interval = _parse_duration(export_interval_env)
    # it's fine if it is none, we will just use the opentelemetry default

    exporter = OTLPLogExporter(
        endpoint=endpoint,
        headers=headers,
    )
    schedule_delay = int(export_interval.total_seconds() * 1000) if export_interval is not None else None
    return BatchLogRecordProcessor(exporter, schedule_delay_millis=schedule_delay)


def configure_otel_logging(
    service: str | Resource | None = None,
    level: int = logging.DEBUG,
    endpoint: str | None = None,
    headers: dict[str, str] | None = None,
    export_interval: timedelta | None = None,
) -> None:
    """Attach an OpenTelemetry OTLP log exporter to the root Tilebox workflows logger.

    Adds an export destination without removing Tilebox's built-in API export, CLI log stream,
    or console handlers.

    Args:
        service: Service name or OpenTelemetry `Resource` overriding Tilebox defaults
            (`service.name="tilebox-python"`, namespace `"tilebox.workflows"`, installed package
            version, and runtime/process instance ID).
        level: Minimum severity forwarded by this handler. Keep at or below the logger threshold
            configured via `configure_log_level()`.
        endpoint: OTLP HTTP logs endpoint URL. Defaults to `OTEL_LOGS_ENDPOINT`. Appends
            `"/v1/logs"` automatically when not already present.
        headers: HTTP headers sent with every OTLP export request.
        export_interval: Batch export interval. Defaults to `OTEL_EXPORT_INTERVAL`, or the
            OpenTelemetry default of 5 seconds.

    Raises:
        ValueError: If `endpoint` is omitted and `OTEL_LOGS_ENDPOINT` is not set.
    """
    provider = LoggerProvider(resource=_get_default_resource(service))

    batch_exporter = _otel_log_exporter(endpoint, headers, export_interval)
    provider.add_log_record_processor(batch_exporter)
    handler = OTELLoggingHandler(level=level, logger_provider=provider)

    root_logger.addHandler(handler)


def configure_otel_logging_axiom(
    service: str | Resource | None = None,
    level: int = logging.DEBUG,
    dataset: str | None = None,
    api_key: str | None = None,
) -> None:
    """Attach an OpenTelemetry OTLP log exporter targeting an Axiom dataset.

    Calls `configure_otel_logging()` against Axiom's OTLP endpoint with `Authorization` and
    `X-Axiom-Dataset` headers.

    Args:
        service: Service name or OpenTelemetry `Resource` overriding Tilebox defaults.
        level: Minimum severity forwarded by the Axiom handler.
        dataset: Axiom dataset name. Defaults to `AXIOM_LOGS_DATASET`.
        api_key: Axiom API token. Defaults to `AXIOM_API_KEY`.

    Raises:
        ValueError: If `dataset` (and `AXIOM_LOGS_DATASET`) or `api_key` (and `AXIOM_API_KEY`)
            is missing.
    """
    if dataset is None:
        dataset = os.environ.get(_AXIOM_LOGS_DATASET_ENV_VAR, None)
    if api_key is None:
        api_key = os.environ.get(_AXIOM_API_KEY_ENV_VAR, None)

    if dataset is None:
        raise ValueError(
            f"No Axiom logs dataset provided and no {_AXIOM_LOGS_DATASET_ENV_VAR} environment variable set. Please "
            f"specify a dataset using the dataset argument or the environment variable."
        )
    if api_key is None:
        raise ValueError(
            f"No Axiom API Key provided and no {_AXIOM_API_KEY_ENV_VAR} environment variable set. Please "
            f"specify a dataset using the api_key argument or the environment variable."
        )

    configure_otel_logging(
        service,
        level,
        endpoint=_AXIOM_ENDPOINT,
        headers={"Authorization": f"Bearer {api_key}", "X-Axiom-Dataset": dataset},
    )


class ColorfulConsoleFormatter(logging.Formatter):
    """Format colored log messages with structured attributes as key=JSON pairs."""

    reset = "\033[0m"
    faint = "\033[38;5;241m"
    bright_red = "\033[31m"
    bright_green = "\033[92m"
    bright_yellow = "\033[93m"
    bright_red_faint = "\033[91;2m"

    FORMATS: ClassVar[dict[int, str]] = {
        logging.DEBUG: faint + "%(levelname)s %(console_time)s %(message)s" + reset,
        logging.INFO: bright_green + "%(levelname)s " + reset + faint + "%(console_time)s" + reset + " %(message)s",
        logging.WARNING: bright_yellow + "%(levelname)s " + reset + faint + "%(console_time)s" + reset + " %(message)s",
        logging.ERROR: bright_red_faint
        + "%(levelname)s "
        + reset
        + faint
        + "%(console_time)s"
        + reset
        + " %(message)s",
        logging.CRITICAL: bright_red + "%(levelname)s %(console_time)s %(message)s" + reset,
    }

    def format(self, record: logging.LogRecord) -> str:
        attributes = {
            key: value
            for key, value in _record_attributes(record).items()
            if key not in {"task_id", "trace_id", "span_id"}
        }
        # Keep console-only fields and message formatting out of other handlers.
        record = copy(record)
        timestamp = datetime.fromtimestamp(record.created, UTC).astimezone()
        offset = int((timestamp.utcoffset() or timedelta()).total_seconds())
        suffix = "Z"
        if offset:
            hours, remainder = divmod(abs(offset), 3600)
            minutes, seconds = divmod(remainder, 60)
            suffix = f"GMT{'+' if offset > 0 else '-'}{hours}"
            if minutes or seconds:
                suffix += f":{minutes:02d}"
            if seconds:
                suffix += f":{seconds:02d}"
        record.console_time = timestamp.replace(tzinfo=None).isoformat(sep=" ", timespec="milliseconds") + suffix
        if attributes:
            record.msg = (
                record.getMessage()
                + " "
                + " ".join(f"{key}={encode_log_value(value).decode()}" for key, value in attributes.items())
            )
            record.args = ()
        log_fmt = self.FORMATS.get(record.levelno, "%(levelname)s %(console_time)s %(message)s")
        formatter = logging.Formatter(log_fmt)
        return formatter.format(record)


def configure_console_logging(
    filter_level: int = logging.NOTSET, stream: TextIO | None = None, reconfigure: bool = True, *, enabled: bool = True
) -> None:
    """Configure Tilebox-managed console log formatting and filtering without changing exports.

    Attaches a colored console handler to the root Tilebox workflows logger, printing local
    timestamps and structured attributes as `key=JSON` pairs (excluding `task_id`, `trace_id`,
    and `span_id` from console lines). Direct runners install a console handler automatically.

    `filter_level` only narrows what prints to the console; it does not raise or lower what task
    loggers emit. Call `configure_log_level(logging.DEBUG)` first if you want `DEBUG` records to
    reach both console output and API exports.

    Args:
        filter_level: Minimum severity printed to the console after logger-level filtering.
            `logging.NOTSET` prints every record accepted by the logger.
        stream: Output text stream. Defaults to `sys.stdout`.
        reconfigure: When `True`, replaces previously installed Tilebox console handlers. When
            `False`, keeps existing console handlers and adds another.
        enabled: When `False`, removes Tilebox console handlers and suppresses automatic console
            setup on runner startup (equivalent to `disable_console_logging()`). API exports,
            the CLI log stream, and user-installed handlers stay active.
    """
    global _console_configured  # noqa: PLW0603 -- explicit process-wide console policy
    with _initialization_lock:
        if reconfigure or not enabled or not _console_configured:
            _remove_console_handlers()
        _console_configured = True
        if enabled:
            _add_console_handler(filter_level, sys.stdout if stream is None else stream, ColorfulConsoleFormatter())


def disable_console_logging() -> None:
    """Disable Tilebox-managed console output, including automatic setup on runner startup.

    API exports, the CLI log stream, and application-installed handlers remain active, and
    the root logger's `NullHandler` prevents Python's `lastResort` stderr fallback. Call
    `configure_console_logging()` to re-enable console output.
    """
    configure_console_logging(enabled=False)


def get_logger(name: str | None = None, level: int = logging.NOTSET) -> logging.Logger:
    """
    Get a logger with a given name and level.

    Loggers created using this function will inherit the configuration of the root tilebox logger, which can be
    configured using the `configure_console_logging()`, `configure_otel_logging()` or `configure_otel_logging_axiom()`
    functions.

    Args:
        name: A optional name for the logger. Can be used to define custom logging handlers that filter, modify or
            handle log messages from specific loggers. If not provided, a random name will be generated.
            This random name prevents overriding log levels of other loggers returned by `get_logger()` without
            explicitly specifying a name.
        level: The logging level to use for the logger. Only log messages with a level higher or equal to this will be
            sent to the logger. Only log messages with a level higher or equal to this will be sent by the logger to
            configured handlers. Defaults to logging.NOTSET, inheriting the task logger's threshold (INFO by default).

    Returns:
        A logger capable of logging messages that will be sent to the configured handlers.
    """
    if name is None:
        name = f"unnamed_logger_{uuid4()}"

    _configure_runtime_logging()
    logger = logging.getLogger(f"{task_logger.name}.{name}")
    logger.setLevel(level)
    return logger


_DURATION_REGEX = re.compile(
    r"^((?P<days>[\.\d]+?)d)?((?P<hours>[\.\d]+?)h)?((?P<minutes>[\.\d]+?)m)?((?P<seconds>[\.\d]+?)s)?$"
)


def _parse_duration(time_str: str) -> timedelta:
    """
    Parse a time string e.g. (2h13m) into a timedelta object.

    Modified from virhilo's answer at https://stackoverflow.com/a/4628148/851699

    Args:
        time_str: A string identifying a duration.  (eg. 2h13m)

    Returns:
        datetime.timedelta: A datetime.timedelta object
    """
    parts = _DURATION_REGEX.match(time_str)
    if parts is None:
        raise ValueError(
            f"Could not parse any duration from '{time_str}'.  Examples of valid strings: '8h', '2d8h5m20s', '2m4s'"
        )

    time_params = {name: float(param) for name, param in parts.groupdict().items() if param}
    return timedelta(**time_params)
