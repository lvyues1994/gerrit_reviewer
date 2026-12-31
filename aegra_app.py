"""The FastAPI app Aegra serves the review graph on (``http.app`` in aegra.json).

FastAPI traces every request through the global tracer provider, which Aegra points at Langfuse,
so each API call (health checks, thread lookups, run creation, joins) would become a trace of its
own beside the review traces. Aegra traces the runs separately; that stays on.
"""

import inspect

from fastapi import FastAPI

# FastAPI releases without native telemetry lack the parameter and emit no request spans.
_telemetry = "telemetry" in inspect.signature(FastAPI.__init__).parameters
app = FastAPI(**({"telemetry": {"tracing": False}} if _telemetry else {}))
