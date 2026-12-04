from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db_session
from app.schemas.health import HealthResponse

router = APIRouter()


@router.get("/health", response_model=HealthResponse, summary="Liveness check")
async def health_check(response: Response) -> HealthResponse:
    """Return a non-secret, dependency-free liveness response."""
    response.status_code = status.HTTP_200_OK
    return HealthResponse(status="healthy", services={"api": "healthy"})


@router.get("/ready", response_model=HealthResponse, summary="Dependency readiness check")
async def readiness_check(
    response: Response, db: AsyncSession = Depends(get_db_session)
) -> HealthResponse:
    # Liveness stays lightweight; readiness checks dependencies needed to serve real requests.
    services = {"api": "healthy"}
    try:
        await db.execute(text("SELECT 1"))
    except Exception:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        services["database"] = "unavailable"
        return HealthResponse(
            status="unready", services=services
        )
    services["database"] = "healthy"

    settings = get_settings()
    redis_dependencies = {}
    if settings.rate_limit_backend == "redis" and settings.rate_limit_redis_url:
        redis_dependencies["rate_limit_store"] = settings.rate_limit_redis_url
    if settings.job_queue_backend == "celery" and settings.celery_broker_url:
        redis_dependencies["job_queue_broker"] = settings.celery_broker_url

    for service_name, redis_url in redis_dependencies.items():
        try:
            from redis.asyncio import Redis

            client = Redis.from_url(redis_url, decode_responses=False)
            try:
                await client.ping()
            finally:
                await client.aclose()
        except Exception:
            services[service_name] = "unavailable"
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        else:
            services[service_name] = "healthy"

    if response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        return HealthResponse(status="unready", services=services)
    return HealthResponse(status="ready", services=services)
