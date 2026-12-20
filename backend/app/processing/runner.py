import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import or_, select, update

from app.core.config import get_settings
from app.db.session import AsyncSessionFactory
from app.models.document import Document
from app.models.processing_job import ProcessingJob
from app.processing.docling import DoclingProcessor, ProcessingError
from app.storage.factory import get_storage

logger = logging.getLogger(__name__)

processor = DoclingProcessor()
storage = get_storage()


async def run_processing_job(job_id: UUID) -> None:
    # Claim with a conditional update so duplicate broker deliveries cannot start two
    # workers for one job. The lease token guards later state transitions.
    lease_token = uuid4()
    async with AsyncSessionFactory() as db:
        now = datetime.now(UTC)
        claim = await db.execute(
            update(ProcessingJob)
            .where(
                ProcessingJob.id == job_id,
                ProcessingJob.status == "queued",
                or_(
                    ProcessingJob.next_attempt_at.is_(None),
                    ProcessingJob.next_attempt_at <= now,
                ),
            )
            .values(
                status="claimed",
                attempt_count=ProcessingJob.attempt_count + 1,
                started_at=now,
                lease_expires_at=now + timedelta(minutes=get_settings().processing_lease_minutes),
                lease_token=lease_token,
                next_attempt_at=None,
                dispatched_at=None,
            )
            .returning(ProcessingJob.document_id)
        )
        document_id = claim.scalar_one_or_none()
        # The conditional update is the claim operation: only one worker can move queued to claimed.
        if document_id is None:
            return
        claimed_document_id = document_id
        document = await db.get(Document, document_id)
        if document is None:
            await db.rollback()
            return
        storage_key = document.storage_key
        user_id = document.user_id
        document.status = "processing"
        document.processing_stage = "extracting"
        document.processing_progress = 25
        document.processing_started_at = now
        await db.commit()

    try:
        # Materialize abstracts local files and remote objects behind the same processing interface.
        async with storage.materialize(storage_key) as source:
            parsed = await asyncio.to_thread(processor.process, source)
            from app.indexing.runner import index_artifact

            # Mark the document ready only after parsing and vector indexing both succeed.
            # Index failures use the same bounded retry path as parser failures.
            await index_artifact(user_id, document_id, 1, parsed.markdown)
        async with AsyncSessionFactory() as db:
            finalized = await db.execute(
                update(ProcessingJob)
                .where(ProcessingJob.id == job_id, ProcessingJob.lease_token == lease_token)
                .values(
                    status="completed",
                    completed_at=datetime.now(UTC),
                    lease_expires_at=None,
                    lease_token=None,
                    next_attempt_at=None,
                )
                .returning(ProcessingJob.document_id)
            )
            finalized_document_id = finalized.scalar_one_or_none()
            if finalized_document_id is None:
                await db.rollback()
                async with AsyncSessionFactory() as state_db:
                    current_status = await state_db.scalar(
                        select(Document.status).where(Document.id == claimed_document_id)
                    )
                if current_status in (None, "deleting"):
                    try:
                        from app.indexing.qdrant import QdrantIndexer

                        await QdrantIndexer().delete_document_points(user_id, claimed_document_id)
                    except Exception:
                        logger.exception(
                            "Could not remove stale vector points after document deletion "
                            "document_id=%s",
                            claimed_document_id,
                        )
                return
            document = await db.get(Document, finalized_document_id)
            if document is None:
                await db.rollback()
                return
            document.structured_json = {
                "markdown": parsed.markdown,
                "metadata": {
                    "character_count": len(parsed.markdown),
                    "line_count": len(parsed.markdown.splitlines()),
                    "word_count": len(parsed.markdown.split()),
                },
                "tables": parsed.tables,
            }
            document.status = "ready"
            document.processing_stage = "completed"
            document.processing_progress = 100
            document.processing_error = None
            document.processing_completed_at = datetime.now(UTC)
            await db.commit()
    except ProcessingError as error:
        await mark_failed(job_id, lease_token, str(error))
    except Exception:
        await retry_or_fail(job_id, lease_token, "PROCESSING_FAILED")


async def mark_failed(job_id: UUID, lease_token: UUID, error_code: str) -> None:
    async with AsyncSessionFactory() as db:
        failed = await db.execute(
            update(ProcessingJob)
            .where(ProcessingJob.id == job_id, ProcessingJob.lease_token == lease_token)
            .values(
                status="failed",
                last_error=error_code[:64],
                lease_expires_at=None,
                lease_token=None,
            )
            .returning(ProcessingJob.document_id)
        )
        document_id = failed.scalar_one_or_none()
        if document_id is None:
            await db.rollback()
            return
        document = await db.get(Document, document_id)
        if document is not None:
            document.status = "failed"
            document.processing_stage = "failed"
            document.processing_error = error_code[:64]
        await db.commit()


async def retry_or_fail(job_id: UUID, lease_token: UUID, error_code: str) -> None:
    settings = get_settings()
    async with AsyncSessionFactory() as db:
        job = await db.scalar(
            select(ProcessingJob)
            .where(ProcessingJob.id == job_id, ProcessingJob.lease_token == lease_token)
            .with_for_update()
        )
        if job is None:
            await db.rollback()
            return
        document = await db.get(Document, job.document_id)
        job.last_error = error_code[:64]
        job.lease_expires_at = None
        job.lease_token = None
        if job.attempt_count < settings.processing_max_attempts:
            # Exponential backoff spaces retries while the attempt limit bounds total work.
            delay_seconds = min(300, 2 ** max(0, job.attempt_count - 1))
            job.status = "queued"
            job.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)
            job.dispatched_at = None
            if document is not None:
                document.status = "queued"
                document.processing_stage = "queued"
                document.processing_progress = 0
                document.processing_error = None
            outcome = "retry_scheduled"
        else:
            job.status = "failed"
            if document is not None:
                document.status = "failed"
                document.processing_stage = "failed"
                document.processing_error = error_code[:64]
            outcome = "failed"
        await db.commit()
