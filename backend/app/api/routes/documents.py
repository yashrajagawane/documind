import asyncio
import html
import json
import mimetypes
import re
import unicodedata
from pathlib import Path
from pathlib import PureWindowsPath
from urllib.parse import quote
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    File,
    Header,
    HTTPException,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_id
from app.core.config import get_settings
from app.db.session import get_db_session
from app.indexing.qdrant import IndexingUnavailable
from app.indexing.runner import index_artifact
from app.jobs.service import dispatch_processing_job
from app.models.document import Document
from app.models.processing_job import ProcessingJob
from app.schemas.documents import DocumentPreview, DocumentSummary
from app.storage.factory import get_storage
from app.storage.local import StorageError, UploadRejected, UploadTooLarge, build_upload_key

router = APIRouter(prefix="/documents")
settings = get_settings()
storage = get_storage()


def safe_original_name(filename: str | None) -> tuple[str, str]:
    # Treat both slash styles as separators because uploads can originate on Windows or POSIX.
    if not filename:
        raise HTTPException(status_code=422, detail="A filename is required.")
    original_name = "".join(
        character
        for character in PureWindowsPath(filename).name
        if unicodedata.category(character) != "Cc"
    ).strip()
    if not original_name or len(original_name) > 512:
        raise HTTPException(status_code=422, detail="The filename is invalid or too long.")
    suffix = Path(original_name).suffix.lower()
    if not original_name or suffix not in settings.allowed_upload_extensions:
        raise HTTPException(status_code=415, detail="That file type is not supported.")
    return original_name, suffix


def content_disposition(disposition: str, filename: str) -> str:
    """Build a header-safe ASCII fallback and RFC 5987 UTF-8 filename."""
    fallback = re.sub(r"[^A-Za-z0-9._-]", "_", filename).strip("._") or "document"
    return f'{disposition}; filename="{fallback}"; filename*=UTF-8\'\'{quote(filename, safe="")}'


@router.post("", response_model=DocumentSummary, status_code=status.HTTP_201_CREATED)
async def upload_document(
    response: Response,
    file: UploadFile = File(...),
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key", max_length=255
    ),
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> Document:
    original_name, suffix = safe_original_name(file.filename)
    if idempotency_key:
        existing = await db.scalar(
            select(Document).where(
                Document.user_id == user_id, Document.idempotency_key == idempotency_key
            )
        )
        if existing:
            response.status_code = status.HTTP_200_OK
            return existing

    key = build_upload_key(user_id, suffix)
    try:
        size, checksum = await storage.save_stream(
            file.file, key, settings.max_upload_bytes, suffix
        )
    except UploadTooLarge as error:
        raise HTTPException(status_code=413, detail=str(error)) from error
    except UploadRejected as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except StorageError as error:
        raise HTTPException(
            status_code=503, detail="Private storage is temporarily unavailable."
        ) from error
    if size == 0:
        await storage.delete(key)
        raise HTTPException(status_code=422, detail="The uploaded file is empty.")

    duplicate = await db.scalar(
        select(Document).where(Document.user_id == user_id, Document.checksum_sha256 == checksum)
    )
    if duplicate:
        await storage.delete(key)
        response.status_code = status.HTTP_200_OK
        return duplicate

    document = Document(
        user_id=user_id,
        storage_key=key,
        original_name=original_name,
        checksum_sha256=checksum,
        idempotency_key=idempotency_key,
        status="queued",
        processing_stage="queued",
        processing_progress=0,
    )
    db.add(document)
    await db.flush()
    job = ProcessingJob(document_id=document.id, status="queued", attempt_count=0)
    db.add(job)
    try:
        await db.commit()
    except Exception:
        await storage.delete(key)
        raise
    await db.refresh(document)
    await dispatch_processing_job(job.id)
    return document


@router.get("", response_model=list[DocumentSummary])
async def list_documents(
    user_id: UUID = Depends(get_current_user_id), db: AsyncSession = Depends(get_db_session)
) -> list[Document]:
    result = await db.scalars(
        select(Document)
        .where(Document.user_id == user_id)
        .order_by(Document.created_at.desc())
    )
    return list(result)


@router.get("/{document_id}", response_model=DocumentSummary)
async def get_document(
    document_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> Document:
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.user_id == user_id)
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    return document


async def get_owned_document(
    document_id: UUID, user_id: UUID, db: AsyncSession
) -> Document:
    # Apply ownership in SQL itself. A foreign ID looks like a missing ID, and another
    # user's record is never loaded into application code.
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.user_id == user_id)
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    return document


@router.get("/{document_id}/preview", response_model=DocumentPreview)
async def preview_document(
    document_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> DocumentPreview:
    document = await get_owned_document(document_id, user_id, db)
    if document.status != "ready" or not document.structured_json:
        raise HTTPException(status_code=409, detail="Document preview is not ready.")
    artifact = document.structured_json
    return DocumentPreview(
        **DocumentSummary.model_validate(document).model_dump(),
        markdown=str(artifact.get("markdown", "")),
        metadata=artifact.get("metadata", {}),
        tables=artifact.get("tables", []),
    )


@router.post("/{document_id}/index", status_code=202)
async def index_document(
    document_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> dict[str, int]:
    document = await get_owned_document(document_id, user_id, db)
    if document.status != "ready" or not document.structured_json:
        raise HTTPException(status_code=409, detail="Document is not ready for indexing.")
    markdown = str(document.structured_json.get("markdown", ""))
    try:
        count = await index_artifact(user_id, document.id, 1, markdown)
    except IndexingUnavailable as error:
        raise HTTPException(status_code=503, detail="Vector indexing is not configured.") from error
    return {"indexed_chunks": count}


@router.get("/{document_id}/raw")
async def get_raw_document(
    document_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    document = await get_owned_document(document_id, user_id, db)
    guessed_type, _ = mimetypes.guess_type(document.original_name)
    media_type = guessed_type or "application/octet-stream"
    try:
        async with storage.materialize(document.storage_key) as path:
            body = await asyncio.to_thread(path.read_bytes)
    except StorageError as error:
        raise HTTPException(status_code=404, detail="Original document file not found.") from error

    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": content_disposition("inline", document.original_name),
            "Content-Type": media_type,
        },
    )


@router.get("/{document_id}/export")
async def export_document(
    document_id: UUID,
    format: str = "markdown",
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    document = await get_owned_document(document_id, user_id, db)
    export_format = format.lower()
    if export_format in {"original", "raw"}:
        guessed_type, _ = mimetypes.guess_type(document.original_name)
        media_type = guessed_type or "application/octet-stream"
        try:
            async with storage.materialize(document.storage_key) as path:
                body = await asyncio.to_thread(path.read_bytes)
        except StorageError as error:
            raise HTTPException(status_code=404, detail="Original document file not found.") from error
        return Response(
            content=body,
            media_type=media_type,
            headers={
                "Content-Disposition": content_disposition("attachment", document.original_name)
            },
        )

    if document.status != "ready" or not document.structured_json:
        raise HTTPException(status_code=409, detail="Document export is not ready.")
    artifact = document.structured_json
    markdown = str(artifact.get("markdown", ""))
    if export_format == "markdown":
        body, media_type, extension = markdown, "text/markdown", "md"
    elif export_format == "txt":
        body, media_type, extension = markdown, "text/plain", "txt"
    elif export_format == "json":
        body, media_type, extension = json.dumps(artifact, indent=2), "application/json", "json"
    elif export_format == "html":
        body = f"<!doctype html><meta charset=\"utf-8\"><pre>{html.escape(markdown)}</pre>"
        media_type, extension = "text/html", "html"
    else:
        raise HTTPException(status_code=400, detail="Unsupported export format.")
    filename = Path(document.original_name).stem or "document"
    return Response(
        content=body,
        media_type=media_type,
        headers={
            "Content-Disposition": content_disposition("attachment", f"{filename}.{extension}")
        },
    )


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    document_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> Response:
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.user_id == user_id)
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    # Fence any active worker before removing external data. A retry of this
    # endpoint can safely continue cleanup if an external store is unavailable.
    document.status = "deleting"
    await db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.document_id == document_id,
            ProcessingJob.status.in_(("queued", "claimed", "retryable")),
        )
        .values(status="cancelled", lease_token=None, lease_expires_at=None)
    )
    # Commit the deleting state before external cleanup so a failed DELETE can be retried safely.
    await db.commit()

    try:
        from app.indexing.qdrant import QdrantIndexer

        await QdrantIndexer().delete_document_points(user_id, document_id)
    except Exception as error:
        raise HTTPException(
            status_code=503, detail="Document vector cleanup is incomplete; retry deletion."
        ) from error
    try:
        await storage.delete(document.storage_key)
    except StorageError as error:
        raise HTTPException(
            status_code=503, detail="Document storage cleanup is incomplete; retry deletion."
        ) from error
    await db.delete(document)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{document_id}/retry", response_model=DocumentSummary, status_code=202)
async def retry_document(
    document_id: UUID,
    user_id: UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db_session),
) -> Document:
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.user_id == user_id)
    )
    if not document:
        raise HTTPException(status_code=404, detail="Document not found.")
    if document.status != "failed":
        raise HTTPException(status_code=409, detail="Only failed documents can be retried.")
    document.status = "queued"
    document.processing_stage = "queued"
    document.processing_progress = 0
    document.processing_error = None
    job = ProcessingJob(document_id=document.id, status="queued", attempt_count=0)
    db.add(job)
    await db.commit()
    await db.refresh(document)
    await dispatch_processing_job(job.id)
    return document
