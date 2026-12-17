import atexit
import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast

from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
    DEFAULT_TRACES_EXPORT_PATH,
    OTLPSpanExporter,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanProcessor
from opentelemetry.trace import Span as OTSpan
from opentelemetry.trace import get_current_span
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes

from tilebox.workflows.observability._logging import (
    _current_span_attributes,
    _record_attributes,
    root_logger,
)
from tilebox.workflows.observability.logging import (
    _get_default_resource,
    _parse_duration,
    _sanitize_otel_attributes,
)

_AXIOM_ENDPOINT = "https://api.axiom.co/v1/traces"
_AXIOM_TRACES_DATASET_ENV_VAR = "AXIOM_TRACES_DATASET"
_AXIOM_API_KEY_ENV_VAR = "AXIOM_API_KEY"

_PROPAGATOR = TraceContextTextMapPropagator()
_INSTRUMENTATION_MODULE_NAME = "tilebox.com/observability"

_OTEL_TRACES_ENDPOINT_ENV_VAR = "OTEL_TRACES_ENDPOINT"
_OTEL_EXPORT_INTERVAL_ENV_VAR = "OTEL_EXPORT_INTERVAL"

# the globally configured tilebox opentelemetry tracer provider.
# we explicitly avoid using the global opentelemetry tracer provider, because other libraries might also configure
# that (e.g. pytorch does sometimes), and we don't want to interfere with that.
# as default we don't use a proxy tracer provider, that only returns no-op tracers, because we still want to be able
# to extract trace_ids and spans, in case other runners / workflow clients have tracing configured.
# So instead we use a tracer provider without any exporters, which will still create traces and spans,
# but will not send them anywhere.
_tilebox_tracer_provider = TracerProvider(resource=_get_default_resource())
_workflow_tracers = []


def _get_tilebox_tracer_provider() -> TracerProvider:
    return _tilebox_tracer_provider


def _set_tilebox_tracer_provider(provider: TracerProvider) -> None:
    global _tilebox_tracer_provider  # noqa: PLW0603
    _tilebox_tracer_provider = provider

    for tracer in _workflow_tracers:
        tracer._configure_provider(provider)  # noqa: SLF001


def _configured_span_processors(provider: TracerProvider) -> tuple[SpanProcessor, ...]:
    return provider._active_span_processor._span_processors  # noqa: SLF001


def _copy_configured_span_processors(source: TracerProvider, destination: TracerProvider) -> None:
    for span_processor in _configured_span_processors(source):
        destination.add_span_processor(span_processor)


class Job(Protocol):
    @property
    def trace_parent(self) -> str: ...


class WorkflowTracer:
    def __init__(self, service: str | Resource | None, url: str, token: str | None) -> None:
        """Instantiate a workflow tracer that can be used to create spans and traces for workflow runs and tasks.

        The tracer will be configured with a span processor that exports spans to Tilebox, using the provided
        authentication information.
        """
        self._service = service
        self._closed = False
        self._tilebox_span_exporter = _otel_span_exporter(
            endpoint=url,
            headers={"Authorization": f"Bearer {token}"} if token is not None else None,
        )
        global_provider = _get_tilebox_tracer_provider()
        self._configure_provider(global_provider)
        _ensure_span_event_logging_handler()

        # keep track of all workflow tracers, to be able to update them in case the
        # global tracer provider is replaced.
        _workflow_tracers.append(self)
        atexit.register(self.close)

    def close(self) -> None:
        """Flush and shut down this client's exporter, leaving shared exporters running."""
        if self._closed:
            return
        self._closed = True
        _workflow_tracers.remove(self)
        atexit.unregister(self.close)
        self._tilebox_span_exporter.shutdown()

    def _configure_provider(self, source_provider: TracerProvider) -> None:
        """
        A callback function that get's invoked in case a new global tracer provider is configured, to make sure
        existing workflow tracers are updated when the user changes global tracing configuration.
        """
        # The client owns its exporter; copied processors belong to the global provider.
        # Provider shutdown would close both, including shared exporters still in use.
        provider = TracerProvider(
            resource=_get_default_resource(self._service or source_provider.resource), shutdown_on_exit=False
        )
        _copy_configured_span_processors(source_provider, provider)
        provider.add_span_processor(self._tilebox_span_exporter)

        self._tracer = provider.get_tracer(_INSTRUMENTATION_MODULE_NAME)

    @contextmanager
    def span(self, name: str, *args: Any, **kwargs: Any) -> Generator[OTSpan, None, None]:
        """Start an OpenTelemetry span as the current active span.

        Automatically propagates the enclosing span's `task_id` attribute onto the child span
        when called inside a running task.

        Args:
            name: Span name displayed in traces.
            *args: Extra positional arguments forwarded to `Tracer.start_as_current_span`.
            **kwargs: Extra keyword arguments (such as `attributes` or `kind`) forwarded to
                `Tracer.start_as_current_span`.

        Yields:
            Active OpenTelemetry `Span` instance.
        """
        parent_task_id = getattr(get_current_span(), "attributes", {}).get("task_id")
        with self._tracer.start_as_current_span(name, *args, **kwargs) as span:
            if isinstance(parent_task_id, str):
                span.set_attribute("task_id", parent_task_id)
            yield span

    def current_span(self) -> OTSpan:
        return get_current_span()


class NoopWorkflowTracer(WorkflowTracer):
    """A workflow tracer for tests that creates spans locally without exporting them."""

    def __init__(self, service: str | Resource | None = None) -> None:
        provider = TracerProvider(resource=_get_default_resource(service))
        self._tracer = provider.get_tracer(_INSTRUMENTATION_MODULE_NAME)

    def close(self) -> None:
        pass

    def _configure_provider(self, source_provider: TracerProvider) -> None:
        # noop tracer doesn't need to be reconfigured
        pass


@contextmanager
def start_job_span(tracer: WorkflowTracer, job: Job, span_name: str) -> Generator[OTSpan, None, None]:
    """Start a new span for a workflow job, using the trace parent from the job to continue the trace."""
    context = _PROPAGATOR.extract({"traceparent": job.trace_parent})
    with tracer._tracer.start_as_current_span(span_name, context=context) as span:  # noqa: SLF001
        yield span


def get_trace_parent_of_current_span() -> str:
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    return carrier["traceparent"]


def _otel_span_exporter(
    endpoint: str | None = None,
    headers: dict[str, str] | None = None,
    export_interval: timedelta | None = None,
) -> SpanProcessor:
    if endpoint is None:
        endpoint = os.environ.get(_OTEL_TRACES_ENDPOINT_ENV_VAR, None)
    if endpoint is None:
        raise ValueError(
            f"No OTEL traces endpoint provided and no {_OTEL_TRACES_ENDPOINT_ENV_VAR} environment variable set. Please "
            f"specify an endpoint using the endpoint argument or the environment variable."
        )

    if not endpoint.endswith(DEFAULT_TRACES_EXPORT_PATH):
        endpoint = f"{endpoint.rstrip('/')}/{DEFAULT_TRACES_EXPORT_PATH}"

    if export_interval is None:
        export_interval_env = os.environ.get(_OTEL_EXPORT_INTERVAL_ENV_VAR, None)
        if export_interval_env is not None:
            export_interval = _parse_duration(export_interval_env)
    # it's fine if it is none, we will just use the opentelemetry default

    exporter = OTLPSpanExporter(
        endpoint=endpoint,
        headers=headers,
    )
    schedule_delay = int(export_interval.total_seconds() * 1000) if export_interval is not None else None
    return BatchSpanProcessor(exporter, schedule_delay_millis=schedule_delay)


class SpanEventLoggingHandler(logging.Handler):
    """A logging handler that adds log messages to active spans as span events."""

    def emit(self, record: logging.LogRecord) -> None:
        span = get_current_span()
        if not span.is_recording():
            return

        # support legacy % formatting usage in messages (even though it's discouraged)
        body = record.msg % record.args if isinstance(record.msg, str) and record.args else record.msg
        created_time = datetime.fromtimestamp(record.created, tz=UTC)

        # add the log message as a span event
        workflow_attributes = _current_span_attributes() | _record_attributes(record)

        attributes = cast(
            Attributes,
            {
                "time": created_time.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "body": body,
                "level": record.levelname,
                **_sanitize_otel_attributes(workflow_attributes),
            },
        )
        span.add_event(
            "log.message",
            attributes=attributes,
        )


def _ensure_span_event_logging_handler() -> None:
    has_span_event_handler = False  # in case this is called multiple times, still only one handler
    for handler in root_logger.handlers:
        if isinstance(handler, SpanEventLoggingHandler):
            has_span_event_handler = True
            break

    if not has_span_event_handler:
        root_logger.addHandler(SpanEventLoggingHandler())


def configure_otel_tracing(
    service: str | Resource | None = None,
    endpoint: str | None = None,
    headers: dict[str, str] | None = None,
    export_interval: timedelta | None = None,
) -> None:
    """Attach an OpenTelemetry OTLP trace exporter to Tilebox workflow tracers.

    Adds the exporter to the global Tilebox `TracerProvider` and updates existing `WorkflowTracer`
    instances while keeping Tilebox's built-in API span export active. Also registers a logging
    handler that records log messages on the active span as `log.message` span events.

    Args:
        service: Service name or OpenTelemetry `Resource` overriding Tilebox defaults
            (`service.name="tilebox-python"`, namespace `"tilebox.workflows"`, installed package
            version, and runtime/process instance ID).
        endpoint: OTLP HTTP traces endpoint URL. Defaults to `OTEL_TRACES_ENDPOINT`. Appends
            `"/v1/traces"` automatically when not already present.
        headers: HTTP headers sent with every OTLP export request.
        export_interval: Batch export interval. Defaults to `OTEL_EXPORT_INTERVAL`, or the
            OpenTelemetry default of 5 seconds.

    Raises:
        ValueError: If `endpoint` is omitted and `OTEL_TRACES_ENDPOINT` is not set.
    """
    provider = _get_tilebox_tracer_provider()
    resource = _get_default_resource(service)
    if provider.resource.attributes != resource.attributes:
        # It's either the first time we configure tracing, or we are trying to reconfigure it with a different resource.
        # That means we need to create a new provider.
        new_provider = TracerProvider(resource=resource)
        # keep the existing span processors, so that all previously configured exports are still used as well
        _copy_configured_span_processors(provider, new_provider)
        provider = new_provider

    exporter = _otel_span_exporter(endpoint, headers, export_interval)
    provider.add_span_processor(exporter)
    _set_tilebox_tracer_provider(provider)

    # if we configure tracing, we also want to add log messages to active spans, which is a mixture of a logging
    # tracing feature. But configure this here, because we anyways don't need to do this if tracing is not configured.
    _ensure_span_event_logging_handler()


def configure_otel_tracing_axiom(
    service: str | Resource | None = None,
    dataset: str | None = None,
    api_key: str | None = None,
) -> None:
    """Attach an OpenTelemetry OTLP trace exporter targeting an Axiom dataset.

    Calls `configure_otel_tracing()` against Axiom's OTLP endpoint with `Authorization` and
    `X-Axiom-Dataset` headers.

    Args:
        service: Service name or OpenTelemetry `Resource` overriding Tilebox defaults.
        dataset: Axiom dataset name. Defaults to `AXIOM_TRACES_DATASET`.
        api_key: Axiom API token. Defaults to `AXIOM_API_KEY`.

    Raises:
        ValueError: If `dataset` (and `AXIOM_TRACES_DATASET`) or `api_key` (and `AXIOM_API_KEY`)
            is missing.
    """
    if dataset is None:
        dataset = os.environ.get(_AXIOM_TRACES_DATASET_ENV_VAR, None)
    if api_key is None:
        api_key = os.environ.get(_AXIOM_API_KEY_ENV_VAR, None)

    if dataset is None:
        raise ValueError(
            f"No Axiom traces dataset provided and no {_AXIOM_TRACES_DATASET_ENV_VAR} environment variable set. Please "
            f"specify a dataset using the dataset argument or the environment variable."
        )
    if api_key is None:
        raise ValueError(
            f"No Axiom API Key provided and no {_AXIOM_API_KEY_ENV_VAR} environment variable set. Please "
            f"specify a dataset using the api_key argument or the environment variable."
        )

    configure_otel_tracing(
        service,
        endpoint=_AXIOM_ENDPOINT,
        headers={"Authorization": f"Bearer {api_key}", "X-Axiom-Dataset": dataset},
    )
