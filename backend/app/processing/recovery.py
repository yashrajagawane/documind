from datetime import UTC, datetime

from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import AsyncSessionFactory
from app.models.document import Document
from app.models.processing_job import ProcessingJob


def recovery_outcome(attempt_count: int, max_attempts: int) -> str:
    """Choose the next durable state for a job whose worker lease expired."""
    return "failed" if attempt_count >= max_attempts else "queued"


async def recover_expired_processing_leases(now: datetime | None = None) -> int:
    """Requeue abandoned claims, or fail them after their bounded retry budget."""
    # A lease is a time-limited worker claim. Expiry makes the job eligible for
    # another attempt, while the attempt counter prevents endless automatic retries.
    settings = get_settings()
    checked_at = now or datetime.now(UTC)
    recovered = 0
    async with AsyncSessionFactory() as db:
        # Skip locked rows so concurrent recovery workers can safely divide the backlog.
        rows = await db.execute(
            select(ProcessingJob, Document)
            .join(Document, Document.id == ProcessingJob.document_id)
            .where(
                ProcessingJob.status == "claimed",
                ProcessingJob.lease_expires_at.is_not(None),
                ProcessingJob.lease_expires_at < checked_at,
            )
            .with_for_update(of=ProcessingJob, skip_locked=True)
        )
        for job, document in rows.all():
            # Clear the token before dispatch so a late worker cannot finalize this attempt.
            outcome = recovery_outcome(job.attempt_count, settings.processing_max_attempts)
            job.status = outcome
            job.lease_expires_at = None
            job.lease_token = None
            job.last_error = "PROCESSING_LEASE_EXPIRED"
            if outcome == "queued":
                job.dispatched_at = None
                job.next_attempt_at = checked_at
                document.status = "queued"
                document.processing_stage = "queued"
                document.processing_progress = 0
                document.processing_error = None
            else:
                document.status = "failed"
                document.processing_stage = "failed"
                document.processing_error = "PROCESSING_LEASE_EXPIRED"
            recovered += 1
        if recovered:
            await db.commit()
    return recovered
