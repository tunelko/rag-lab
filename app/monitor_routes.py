"""What the interface polls: status, console, telemetry and history."""
from fastapi import HTTPException, Query as QueryParameter

from statistics_store import RETENTION


def install_routes(router, service, require_local):
    @router.get("/api/status")
    def status():
        try:
            return service.status()
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/api/console")
    def console(after: int = QueryParameter(default=0, ge=0), limit: int = QueryParameter(default=200, ge=1, le=500)):
        return service.console.snapshot(after, limit)

    @router.get("/api/telemetry")
    def telemetry(history_seconds: int = QueryParameter(default=900, ge=60, le=RETENTION)):
        return service.hardware.snapshot(history_seconds)

    @router.get("/api/statistics")
    def statistics(history_seconds: int = QueryParameter(default=RETENTION, ge=86400, le=RETENTION),
                   page: int = QueryParameter(default=1, ge=1), per_page: int = QueryParameter(default=50, ge=1, le=200),
                   ingestion_page: int = QueryParameter(default=1, ge=1),
                   query_id: str | None = QueryParameter(default=None, max_length=80)):
        return service.statistics(history_seconds,page,per_page,ingestion_page,query_id=query_id)
