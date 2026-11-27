import hashlib
import mimetypes
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app import models, schemas
from app.catalog import (
    GRADE_LEVELS,
    AUDIO_SUBJECT,
    RESOURCE_CATEGORIES,
    SUBJECT_LABELS,
    SUBJECTS_BY_GRADE,
    category_filter_values,
    get_all_subjects,
    normalize_subject,
)
from app.services.file_service import (
    UPLOADS_DIR,
    build_cloudinary_delivery_url,
    stream_cloudinary_chunk,
)

STREAM_CHUNK_SIZE = 256 * 1024

router = APIRouter(prefix="/api/resources", tags=["resources"])

# Short-lived client caching: students stay on the library page for a while and
# the frontend re-polls it, so conditional requests keep that cheap.
CATALOG_CACHE_CONTROL = "public, max-age=60, must-revalidate"


def build_catalog_etag(rows, query_params) -> str:
    """Cheap validator for a catalog page: row count + newest change + query."""
    digest = hashlib.md5()
    digest.update(f"{len(rows)}".encode("utf-8"))

    for row in rows:
        updated_at = getattr(row, "updated_at", None) or getattr(row, "created_at", None)
        if isinstance(updated_at, datetime):
            digest.update(updated_at.isoformat().encode("utf-8"))
        else:
            digest.update(str(getattr(row, "id", "")).encode("utf-8"))

    digest.update("&".join(f"{key}={value}" for key, value in sorted(query_params.items())).encode("utf-8"))
    return f'"{digest.hexdigest()}"'


def apply_catalog_cache_headers(response: Response, etag: str) -> None:
    response.headers["ETag"] = etag
    response.headers["Cache-Control"] = CATALOG_CACHE_CONTROL


def catalog_not_modified(etag: str) -> Response:
    return Response(
        status_code=304,
        headers={"ETag": etag, "Cache-Control": CATALOG_CACHE_CONTROL},
    )


def get_download_filename(resource: models.Resource) -> str:
    fallback_name = "image" if resource.file_type == "image" else "resource"
    raw_name = resource.original_filename or resource.title or fallback_name
    return "".join("-" if character in '\\/:*?"<>|' else character for character in raw_name).strip() or fallback_name


def content_disposition_header(resource: models.Resource, disposition_type: str) -> str:
    """RFC 6266 header that also carries Khmer filenames.

    HTTP headers are latin-1 only, so a Khmer title has to travel as a UTF-8
    percent-encoded filename* next to an ASCII fallback. Sending the raw Khmer
    name makes Starlette raise a UnicodeEncodeError (HTTP 500).
    """
    filename = get_download_filename(resource)
    ascii_fallback = filename.encode("ascii", "replace").decode("ascii").replace('"', "'")
    ascii_fallback = "".join(
        character if character.isprintable() else "_" for character in ascii_fallback
    ).strip() or "download"
    encoded = quote(filename, safe="")

    return f'{disposition_type}; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'


def get_local_upload_path(public_path: str | None) -> Path | None:
    if not public_path or not public_path.startswith("/uploads/"):
        return None

    relative_path = public_path.removeprefix("/uploads/").strip("/")
    target_path = (UPLOADS_DIR / relative_path).resolve()
    uploads_root = UPLOADS_DIR.resolve()

    if uploads_root != target_path and uploads_root not in target_path.parents:
        return None

    if not target_path.is_file():
        return None

    return target_path


def get_cloudinary_attachment_url(file_url: str | None) -> str | None:
    if not file_url or "res.cloudinary.com" not in file_url or "/upload/" not in file_url:
        return None

    return file_url.replace("/upload/", "/upload/fl_attachment/", 1)


def get_cloudinary_raw_pdf_error_response() -> HTMLResponse:
    return HTMLResponse(
        """
        <!doctype html>
        <html lang="en">
          <head>
            <meta charset="utf-8" />
            <meta name="viewport" content="width=device-width, initial-scale=1" />
            <title>File unavailable</title>
            <style>
              body {
                margin: 0;
                min-height: 100vh;
                display: grid;
                place-items: center;
                background: #f8fafc;
                color: #0f172a;
                font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
              }
              main {
                width: min(92vw, 34rem);
                border: 1px solid rgba(15, 23, 42, 0.12);
                border-radius: 1rem;
                background: white;
                padding: 1.5rem;
                box-shadow: 0 24px 70px rgba(15, 23, 42, 0.12);
              }
              h1 { margin: 0 0 .75rem; font-size: 1.25rem; }
              p { margin: 0; color: rgba(15, 23, 42, 0.68); line-height: 1.7; }
            </style>
          </head>
          <body>
            <main>
              <h1>File needs to be re-uploaded</h1>
              <p>This PDF was stored on Cloudinary as a raw file, but Cloudinary is blocking public PDF delivery. Please re-upload this file from the admin panel. New document uploads are now stored locally so they can open normally.</p>
            </main>
          </body>
        </html>
        """,
        status_code=409,
    )


def get_inline_file_response(resource: models.Resource, file_path: Path) -> FileResponse:
    return FileResponse(
        path=file_path,
        headers={"Content-Disposition": content_disposition_header(resource, "inline")},
        content_disposition_type="inline",
    )


@router.get("/grades/list")
async def get_grades():
    """Get available grades"""
    return {"grades": GRADE_LEVELS}

@router.get("/subjects/list")
async def get_subjects():
    """Get available subjects"""
    return {
        "subjects": get_all_subjects(),
        "subjects_by_grade": SUBJECTS_BY_GRADE,
        "labels": SUBJECT_LABELS,
        "audio_subject": AUDIO_SUBJECT,
    }

@router.get("/categories/list")
async def get_categories():
    """Get available resource categories"""
    return {
        "categories": RESOURCE_CATEGORIES,
    }

@router.get("/", response_model=List[schemas.ResourceResponse])
async def get_resources(
    request: Request,
    response: Response,
    grade: Optional[int] = None,
    subject: Optional[str] = None,
    file_type: Optional[str] = None,
    category: Optional[str] = None,
    published_only: bool = True,
    db: Session = Depends(get_db)
):
    """Get all resources with optional filtering"""
    query = db.query(models.Resource)

    if published_only:
        query = query.filter(models.Resource.is_published.is_(True))
    if grade:
        query = query.filter(models.Resource.grade_level == grade)
    if subject:
        query = query.filter(models.Resource.subject == normalize_subject(subject))
    if file_type:
        query = query.filter(models.Resource.file_type == file_type)
    if category:
        values = category_filter_values(category)
        query = query.filter(models.Resource.category.in_(values or [category]))

    resources = query.order_by(models.Resource.created_at.desc()).all()

    etag = build_catalog_etag(resources, request.query_params)
    if request.headers.get("If-None-Match") == etag:
        return catalog_not_modified(etag)

    apply_catalog_cache_headers(response, etag)
    return resources

@router.get("/{resource_id}", response_model=schemas.ResourceResponse)
async def get_resource(resource_id: int, db: Session = Depends(get_db)):
    """Get a specific resource by ID"""
    resource = (
        db.query(models.Resource)
        .filter(
            models.Resource.id == resource_id,
            models.Resource.is_published.is_(True),
        )
        .first()
    )
    if not resource:
        raise HTTPException(status_code=404, detail="Resource not found")
    return resource


def assemble_chunked_file(
    parts: list[dict],
    *,
    start_byte: int = 0,
    end_byte: int | None = None,
):
    """Yield the file's bytes in order, optionally only [start_byte, end_byte]."""
    bytes_emitted = 0

    for index, part in enumerate(parts):
        if part.get("job"):  # pragma: no cover - defensive
            continue

        part_start = bytes_emitted
        part_end = part_start + part["byte_size"]
        bytes_emitted = part_end

        if end_byte is not None and part_start > end_byte:
            return
        if end_byte is not None and start_byte >= part_end:
            continue

        payload = stream_cloudinary_chunk(part["cloudinary_public_id"])

        if not payload:
            # Empty result means the part is gone; stop early rather than
            # silently serving a truncated file.
            if index == len(parts) - 1:
                return
            continue

        local_start = max(0, start_byte - part_start)
        # Range end is inclusive, so add one before slicing.
        local_end = len(payload) if end_byte is None else min(
            len(payload), end_byte - part_start + 1
        )

        for offset in range(local_start, local_end, STREAM_CHUNK_SIZE):
            yield payload[offset : min(local_end, offset + STREAM_CHUNK_SIZE)]


def chunked_file_response(
    db: Session,
    resource: models.Resource,
    request: Request,
    *,
    attachment: bool,
):
    """Stream a file that Cloudinary stored as several ordered parts."""
    parts = get_resource_part_infos(db, resource.id)
    if not parts:
        raise HTTPException(status_code=404, detail="Resource file not found")

    total_size = sum(part["byte_size"] for part in parts)
    filename = get_download_filename(resource)
    disposition_type = "attachment" if attachment else "inline"

    range_header = request.headers.get("range") or request.headers.get("Range")
    status_code = 200
    start_byte = 0
    end_byte = total_size - 1

    if range_header:
        match = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
        if match:
            start_text, end_text = match.group(1), match.group(2)
            try:
                if start_text == "" and end_text == "":
                    raise ValueError("empty range")
                if start_text == "":
                    suffix_length = int(end_text)
                    start_byte = max(0, total_size - suffix_length)
                    end_byte = total_size - 1
                else:
                    start_byte = int(start_text)
                    end_byte = int(end_text) if end_text else total_size - 1
            except ValueError:
                start_byte = 0
                end_byte = total_size - 1

        if 0 <= start_byte <= end_byte < total_size:
            status_code = 206
        else:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{total_size}"},
            )
    else:
        end_byte = total_size - 1

    headers = {
        "Content-Disposition": content_disposition_header(resource, disposition_type),
        "Accept-Ranges": "bytes",
        "Content-Type": mimetypes.guess_type(filename)[0] or "application/octet-stream",
        # Skip the GZip middleware for file bodies: PDFs/books are already
        # compressed, and re-compressing them wastes API CPU.
        "Content-Encoding": "identity",
    }

    if status_code == 206:
        headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{total_size}"
        headers["Content-Length"] = str(end_byte - start_byte + 1)
    else:
        headers["Content-Length"] = str(total_size)

    return StreamingResponse(
        assemble_chunked_file(parts, start_byte=start_byte, end_byte=end_byte),
        status_code=status_code,
        headers=headers,
        media_type=None,
    )


def get_resource_part_infos(db: Session, resource_id: int) -> list[dict]:
    """Ordered parts of a chunked resource, or [] when it is not chunked."""
    return [
        {
            "cloudinary_public_id": part.cloudinary_public_id,
            "byte_size": part.byte_size,
        }
        for part in db.query(models.ResourceChunk)
        .filter(models.ResourceChunk.resource_id == resource_id)
        .order_by(models.ResourceChunk.part_index.asc())
        .all()
    ]


def resolve_cloudinary_delivery_url(
    resource: models.Resource,
    *,
    attachment: bool,
) -> str | None:
    """Signed delivery URL for a Cloudinary-backed resource.

    Private assets (documents) get a short-lived signature; PDFs are delivered
    through the Cloudinary download endpoint because Cloudinary blocks direct
    CDN delivery of PDF files.
    """
    return build_cloudinary_delivery_url(
        public_id=resource.cloudinary_public_id,
        resource_type=resource.cloudinary_resource_type,
        access_mode=resource.cloudinary_access_mode,
        original_name=resource.original_filename,
        attachment=attachment,
    )


@router.get("/{resource_id}/download")
async def download_resource(
    resource_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Record a student file download and return local uploads as attachments."""
    resource = (
        db.query(models.Resource)
        .filter(
            models.Resource.id == resource_id,
            models.Resource.is_published.is_(True),
        )
        .first()
    )
    if not resource:
        raise HTTPException(status_code=404, detail="Resource not found")

    resource_parts = get_resource_part_infos(db, resource.id)
    target_url = resource.external_url or resource.file_path
    if not target_url and not resource.cloudinary_public_id and not resource_parts:
        raise HTTPException(status_code=404, detail="Resource file not found")

    client_host = request.client.host if request.client else None
    user_agent = request.headers.get("user-agent")
    referrer = request.headers.get("referer")
    download = models.ResourceDownload(
        resource_id=resource.id,
        resource_title=resource.title,
        resource_grade_level=resource.grade_level,
        resource_subject=resource.subject,
        resource_category=resource.category,
        resource_file_type=resource.file_type,
        target_url=target_url or resource.cloudinary_public_id or "",
        ip_address=client_host,
        user_agent=user_agent[:500] if user_agent else None,
        referrer=referrer[:500] if referrer else None,
    )
    db.add(download)
    db.commit()

    local_file_path = get_local_upload_path(resource.file_path)
    if local_file_path:
        return FileResponse(
            path=local_file_path,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": content_disposition_header(resource, "attachment")
            },
        )

    cloudinary_url = resolve_cloudinary_delivery_url(resource, attachment=True)
    if cloudinary_url:
        return RedirectResponse(url=cloudinary_url, status_code=302)

    if not resource.cloudinary_public_id and not resource.external_url:
        # Oversized files live as ordered parts in cloud storage.
        if resource_parts:
            return chunked_file_response(db, resource, request, attachment=True)

    download_redirect_url = get_cloudinary_attachment_url(target_url) or target_url
    return RedirectResponse(url=download_redirect_url, status_code=302)


@router.get("/{resource_id}/view")
async def view_resource(resource_id: int, request: Request, db: Session = Depends(get_db)):
    """Open a resource in the browser when the backing storage supports inline viewing."""
    resource = (
        db.query(models.Resource)
        .filter(
            models.Resource.id == resource_id,
            models.Resource.is_published.is_(True),
        )
        .first()
    )
    if not resource:
        raise HTTPException(status_code=404, detail="Resource not found")

    resource_parts = get_resource_part_infos(db, resource.id)
    target_url = resource.external_url or resource.file_path
    if not target_url and not resource.cloudinary_public_id and not resource_parts:
        raise HTTPException(status_code=404, detail="Resource file not found")

    local_file_path = get_local_upload_path(resource.file_path)
    if local_file_path:
        return get_inline_file_response(resource, local_file_path)

    cloudinary_url = resolve_cloudinary_delivery_url(resource, attachment=False)
    if cloudinary_url:
        return RedirectResponse(url=cloudinary_url, status_code=302)

    if not resource.cloudinary_public_id and not resource.external_url:
        if resource_parts:
            return chunked_file_response(db, resource, request, attachment=False)

    if (
        resource.cloudinary_resource_type == "raw" and
        Path(resource.file_path or "").suffix.lower() == ".pdf"
    ):
        return get_cloudinary_raw_pdf_error_response()

    return RedirectResponse(url=target_url, status_code=302)
