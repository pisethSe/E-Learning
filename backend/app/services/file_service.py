import concurrent.futures
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

from fastapi import HTTPException
from telegram import Bot

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - optional dependency
    Image = None
    ImageOps = None

BASE_DIR = Path(__file__).resolve().parents[2]
UPLOADS_DIR = BASE_DIR / "uploads"
RESOURCE_UPLOADS_DIR = UPLOADS_DIR / "resources"
EVENT_UPLOADS_DIR = UPLOADS_DIR / "events"
ADMIN_UPLOADS_DIR = UPLOADS_DIR / "admin"
THUMBNAILS_DIR = UPLOADS_DIR / "thumbnails"
CLOUDINARY_DEFAULT_FOLDER = "e-learning-grade-a"
CLOUDINARY_LARGE_UPLOAD_THRESHOLD = 95 * 1024 * 1024
CLOUDINARY_LARGE_UPLOAD_CHUNK_SIZE = 20 * 1024 * 1024
CLOUDINARY_DELIVERY_URL_EXPIRE_SECONDS = 900
# Cloudinary refuses raw (non-media) files above 10 MB, so anything bigger is
# split into parts and reassembled on download.
CLOUDINARY_RAW_MAX_FILE_SIZE = 10 * 1024 * 1024
CLOUDINARY_RAW_PART_SIZE = 9 * 1024 * 1024
CLOUDINARY_CHUNK_DOWNLOAD_TIMEOUT = 300
CLOUDINARY_UPLOAD_TIMEOUT = 600
CLOUDINARY_PART_UPLOAD_WORKERS = 4
# Documents (PDFs, docs, sheets, slides) are uploaded as private Cloudinary
# assets: signed URLs are generated per request, so the files are never
# exposed without a signature. Cloudinary also blocks direct CDN delivery of
# PDF/ZIP files for public assets, which is why every document must be private.
CLOUDINARY_DOCUMENTS_ACCESS_MODE = (
    os.getenv("CLOUDINARY_DOCUMENTS_ACCESS_MODE", "private").strip().lower() or "private"
)


def ensure_storage_dirs():
    RESOURCE_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    EVENT_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    ADMIN_UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    THUMBNAILS_DIR.mkdir(parents=True, exist_ok=True)


def get_storage_backend() -> str:
    configured_backend = os.getenv("STORAGE_BACKEND", "").strip().lower()
    if configured_backend:
        return configured_backend

    cloudinary_credentials = [
        os.getenv("CLOUDINARY_URL"),
        os.getenv("CLOUDINARY_CLOUD_NAME"),
        os.getenv("CLOUDINARY_API_KEY"),
        os.getenv("CLOUDINARY_API_SECRET"),
    ]
    return "cloudinary" if any(cloudinary_credentials) else "local"


def using_cloudinary_storage() -> bool:
    return get_storage_backend() == "cloudinary"


def should_store_locally_when_cloudinary(
    *,
    filename: Optional[str] = None,
    file_type_hint: Optional[str] = None,
    content_type: Optional[str] = None,
) -> bool:
    """Local-only storage fallback.

    Kept for backwards compatibility. Documents used to be forced onto the
    local disk even with Cloudinary configured, which silently lost every file
    on hosts with ephemeral filesystems (for example Render). Cloudinary now
    stores everything, so this only returns True when Cloudinary is disabled.
    """
    return not using_cloudinary_storage()


def split_file_into_parts(local_file_path: Path, part_size: int = CLOUDINARY_RAW_PART_SIZE):
    """Yield (index, path, size) for a lossless byte split of a file."""
    part_size = max(1024 * 1024, int(part_size))
    total_size = local_file_path.stat().st_size
    part_index = 0

    with local_file_path.open("rb") as source_file:
        while True:
            chunk = source_file.read(part_size)
            if not chunk:
                return
            part_index += 1
            part_path = local_file_path.with_name(
                f"{local_file_path.name}.part{part_index:04d}"
            )
            with part_path.open("wb") as part_file:
                part_file.write(chunk)
            yield part_index, part_path, len(chunk)


def upload_oversized_raw_file_in_parts(
    *,
    local_file_path: Path,
    original_dir: Path | None = None,
    original_name: str,
    destination_dir: Path,
) -> dict:
    """Store a raw file larger than Cloudinary's limit as ordered parts.

    Parts are uploaded in parallel (bounded) so a 90 MB book does not take
    ten sequential round trips. The split itself reads the file once.
    """
    part_paths: list[tuple[int, Path, int]] = list(
        split_file_into_parts(local_file_path)
    )
    if not part_paths:
        raise HTTPException(status_code=502, detail="Could not split the file for cloud upload.")

    part_results: dict[int, dict] = {}

    def upload_one(part_index: int, part_path: Path, part_size: int) -> dict:
        uploaded = upload_path_to_cloudinary(
            local_file_path=part_path,
            original_name=f"{Path(original_name).name}.part{part_index:04d}",
            destination_dir=destination_dir,
            file_type_hint="document",
            access_mode=CLOUDINARY_DOCUMENTS_ACCESS_MODE,
        )
        return {
            "part_index": part_index,
            "cloudinary_public_id": uploaded["cloudinary_public_id"],
            "byte_size": part_size,
        }

    try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=CLOUDINARY_PART_UPLOAD_WORKERS
        ) as executor:
            futures = {
                executor.submit(upload_one, part_index, part_path, part_size): part_index
                for part_index, part_path, part_size in part_paths
            }
            for future in concurrent.futures.as_completed(futures):
                result = future.result()
                part_results[result["part_index"]] = result
    finally:
        # Never leave split fragments behind, even when an upload fails.
        for _, part_path, _ in part_paths:
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:  # pragma: no cover
                pass

    parts = [part_results[index] for index in sorted(part_results)]

    return {
        "file_path": None,
        "thumbnail_path": None,
        "original_filename": original_name,
        "cloudinary_public_id": None,
        "cloudinary_resource_type": None,
        "cloudinary_access_mode": None,
        "is_chunked": True,
        "parts": parts,
    }


def stream_cloudinary_chunk(public_id: str, resource_type: str = "raw") -> bytes:
    """Fetch one stored part as bytes (for reassembly)."""
    delivery_url = build_cloudinary_delivery_url(
        public_id=public_id,
        resource_type=resource_type,
        access_mode=CLOUDINARY_DOCUMENTS_ACCESS_MODE,
        expires_in_seconds=300,
    )
    if not delivery_url:
        return b""

    import httpx

    response = httpx.get(delivery_url, timeout=CLOUDINARY_CHUNK_DOWNLOAD_TIMEOUT)
    if response.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail="Could not read a stored file part from cloud storage.",
        )
    return response.content


def get_cloudinary_access_mode(
    *,
    filename: Optional[str] = None,
    file_type_hint: Optional[str] = None,
    content_type: Optional[str] = None,
) -> str:
    """Private for anything that must not be publicly readable (documents)."""
    resource_type = get_cloudinary_resource_type(
        filename=filename,
        content_type=content_type,
        file_type_hint=file_type_hint,
    )

    if resource_type == "raw":
        return CLOUDINARY_DOCUMENTS_ACCESS_MODE

    return "upload"


def download_cloudinary_original(
    *,
    public_id: Optional[str],
    resource_type: Optional[str] = "raw",
    access_mode: Optional[str] = "upload",
) -> Optional[Path]:
    """Download a stored Cloudinary asset back to disk (migration recovery).

    Public PDF assets cannot be fetched from the CDN (Cloudinary blocks it), so
    recovery goes through the Admin API download endpoint with basic auth.
    """
    if not public_id:
        return None

    delivery_url: Optional[str] = None
    auth_header: Optional[str] = None
    normalized_access_mode = (access_mode or "upload").strip().lower()

    if normalized_access_mode != "public" and normalized_access_mode != "upload":
        delivery_url = build_cloudinary_delivery_url(
            public_id=public_id,
            resource_type=resource_type,
            access_mode=access_mode,
            original_name=public_id,
            expires_in_seconds=300,
        )
    else:
        # Public raw/PDF asset: use the Admin API download endpoint.
        cloud_name = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
        api_key = os.getenv("CLOUDINARY_API_KEY", "").strip()
        api_secret = os.getenv("CLOUDINARY_API_SECRET", "").strip()
        if not (cloud_name and api_key and api_secret) or not cloud_name:
            return None

        from base64 import b64encode
        from urllib.parse import quote as url_quote

        auth_header = "Basic " + b64encode(
            f"{api_key}:{api_secret}".encode("utf-8")
        ).decode("utf-8")
        delivery_url = (
            f"https://api.cloudinary.com/v1_1/{cloud_name}/"
            f"{(resource_type or 'raw').strip().lower()}/download?"
            f"public_id={url_quote(str(public_id), safe='')}&type=upload"
        )

    if not delivery_url:
        return None

    recovery_dir = RESOURCE_UPLOADS_DIR / "recovery"
    recovery_dir.mkdir(parents=True, exist_ok=True)
    target_path = recovery_dir / sanitize_filename(Path(public_id).name)

    try:
        import httpx
    except ImportError:  # pragma: no cover
        return None

    try:
        headers = {"Authorization": auth_header} if auth_header else {}
        with httpx.stream(
            "GET", delivery_url, timeout=120, follow_redirects=True, headers=headers
        ) as response:
            if response.status_code != 200:
                return None
            with target_path.open("wb") as buffer:
                for chunk in response.iter_bytes():
                    buffer.write(chunk)
    except Exception:
        if target_path.exists():
            target_path.unlink()
        return None

    return target_path if target_path.is_file() and target_path.stat().st_size else None


def is_pdf_path(value: Optional[str]) -> bool:
    return Path(value or "").suffix.lower() == ".pdf"


def build_cloudinary_delivery_url(
    *,
    public_id: Optional[str],
    resource_type: Optional[str] = "raw",
    access_mode: Optional[str] = "upload",
    original_name: Optional[str] = None,
    expires_in_seconds: int = CLOUDINARY_DELIVERY_URL_EXPIRE_SECONDS,
    attachment: bool = False,
) -> Optional[str]:
    """Signed, short-lived delivery URL for a stored Cloudinary asset.

    Public assets (images/audio/video) are served straight from the Cloudinary
    CDN. Private assets (documents) get a signed URL; PDFs use the Cloudinary
    download endpoint because direct CDN delivery of PDF files is blocked by
    Cloudinary for everyone.
    """
    if not public_id:
        return None

    configure_cloudinary()

    import cloudinary.uploader  # noqa: F401  (ensures cloudinary config is applied)
    from cloudinary import utils

    normalized_resource_type = (resource_type or "raw").strip().lower()
    normalized_access_mode = (access_mode or "upload").strip().lower()
    secure = {"secure": True}

    if normalized_access_mode != "private":
        url, _ = utils.cloudinary_url(public_id, resource_type=normalized_resource_type, **secure)
        return url if isinstance(url, str) else url[0]

    expires_at = int(time.time()) + expires_in_seconds

    if not is_pdf_path(original_name or public_id):
        url_options = {
            "resource_type": normalized_resource_type,
            "type": "private",
            "sign_url": True,
            **secure,
        }
        if attachment:
            # Cloudinary appends the real extension itself: "fl_attachment:name"
            # must NOT include the file extension, otherwise it returns 400.
            # The flags must also be part of the signed transformation string.
            attachment_name = sanitize_filename(
                Path(original_name or Path(public_id).name).stem
            )
            if attachment_name:
                url_options["flags"] = f"attachment:{attachment_name}"

        url, _ = utils.cloudinary_url(public_id, **url_options)
        return str(url)

    format_name = Path(original_name or "").suffix.lstrip(".") or (
        Path(public_id).suffix.lstrip(".") or "pdf"
    )
    return utils.private_download_url(
        public_id,
        format_name or "pdf",
        resource_type=normalized_resource_type,
        expires_at=expires_at,
        attachment=True if attachment else False,
    )


def sanitize_filename(filename: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("-.")
    return cleaned or "telegram-file"


def guess_extension(filename: Optional[str], telegram_path: Optional[str]) -> str:
    for candidate in [filename, telegram_path]:
        if candidate:
            suffix = Path(candidate).suffix
            if suffix:
                return suffix.lower()

    guessed_extension = mimetypes.guess_extension("application/octet-stream")
    return guessed_extension or ".bin"


def build_public_path(base_dir: Path, file_path: Path) -> str:
    relative_path = file_path.relative_to(base_dir)
    return f"/uploads/{relative_path.as_posix()}"


def create_thumbnail(source_path: Path, output_name: str) -> Optional[str]:
    if Image is None:
        return None

    ensure_storage_dirs()
    thumbnail_path = THUMBNAILS_DIR / output_name

    with Image.open(source_path) as image:
        image.thumbnail((480, 480))
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.save(thumbnail_path, optimize=True)

    return build_public_path(UPLOADS_DIR, thumbnail_path)


def save_thumbnail_image(image, output_name: str) -> Optional[str]:
    if Image is None:
        return None

    ensure_storage_dirs()
    thumbnail_path = THUMBNAILS_DIR / output_name
    thumbnail = image.copy()
    thumbnail.thumbnail((480, 480))
    if thumbnail.mode != "RGB":
        thumbnail = thumbnail.convert("RGB")
    thumbnail.save(thumbnail_path, optimize=True)

    return build_public_path(UPLOADS_DIR, thumbnail_path)


def is_image_path(value: Optional[str]) -> bool:
    return Path(value or "").suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}


def is_video_path(value: Optional[str]) -> bool:
    return Path(value or "").suffix.lower() in {".mp4", ".webm", ".mov", ".m4v", ".ogg"}


def is_audio_path(value: Optional[str]) -> bool:
    return Path(value or "").suffix.lower() in {".mp3", ".wav", ".m4a", ".aac", ".ogg"}


def convert_upload_image_for_pdf(upload_file):
    if Image is None or ImageOps is None:
        raise HTTPException(
            status_code=500,
            detail="Pillow is required to combine image uploads into one PDF.",
        )

    upload_file.file.seek(0)
    with Image.open(upload_file.file) as opened_image:
        image = ImageOps.exif_transpose(opened_image)
        if image.mode in {"RGBA", "LA"} or (
            image.mode == "P" and "transparency" in image.info
        ):
            background = Image.new("RGB", image.size, "white")
            alpha = image.convert("RGBA").getchannel("A")
            background.paste(image.convert("RGBA"), mask=alpha)
            converted_image = background
        else:
            converted_image = image.convert("RGB")
        converted_image.load()

    upload_file.file.seek(0)
    return converted_image


def store_image_uploads_as_pdf(
    *,
    upload_files,
    destination_dir: Path,
    preferred_name: Optional[str] = None,
):
    ensure_storage_dirs()

    images = [convert_upload_image_for_pdf(upload_file) for upload_file in upload_files]
    if not images:
        raise HTTPException(status_code=400, detail="Provide at least one image upload")

    safe_stem = sanitize_filename(Path(preferred_name or "image-upload").stem)
    unique_name = f"{safe_stem}-{secrets.token_hex(8)}.pdf"
    local_file_path = destination_dir / unique_name
    first_image, *remaining_images = images
    first_image.save(
        local_file_path,
        "PDF",
        save_all=True,
        append_images=remaining_images,
        resolution=100.0,
    )

    thumbnail_name = f"{Path(unique_name).stem}-thumb.jpg"
    local_thumbnail_path = save_thumbnail_image(first_image, thumbnail_name)

    cloudinary_result = None
    thumbnail_file_path = THUMBNAILS_DIR / thumbnail_name if local_thumbnail_path else None
    if using_cloudinary_storage():
        cloudinary_result = upload_path_to_cloudinary(
            local_file_path=local_file_path,
            original_name=f"{safe_stem}.pdf",
            destination_dir=destination_dir,
            file_type_hint="document",
            content_type="application/pdf",
        )

        # Keep the first-page preview by uploading the generated thumbnail as a
        # small public image asset. save_thumbnail_image() returns a public URL
        # path, so the real file lives at THUMBNAILS_DIR / thumbnail_name.
        thumbnail_url = None
        thumbnail_public_id = None
        if thumbnail_file_path and thumbnail_file_path.is_file():
            thumbnail_upload = upload_path_to_cloudinary(
                local_file_path=thumbnail_file_path,
                original_name=f"{safe_stem}-preview.jpg",
                destination_dir=THUMBNAILS_DIR,
                file_type_hint="image",
                content_type="image/jpeg",
            )
            thumbnail_url = thumbnail_upload.get("file_path")
            thumbnail_public_id = thumbnail_upload.get("cloudinary_public_id")

        # The PDF now lives in cloud storage: these local files were only
        # scaffolding for the upload and must not linger on ephemeral disks.
        for temporary_file in (local_file_path, thumbnail_file_path):
            if temporary_file and temporary_file.exists():
                temporary_file.unlink()

        return {
            **cloudinary_result,
            "thumbnail_path": thumbnail_url,
            "thumbnail_cloudinary_public_id": thumbnail_public_id,
            "thumbnail_cloudinary_resource_type": "image" if thumbnail_public_id else None,
        }

    return {
        "file_path": build_public_path(UPLOADS_DIR, local_file_path),
        "thumbnail_path": local_thumbnail_path,
        "original_filename": f"{safe_stem}.pdf",
        "cloudinary_public_id": None,
        "cloudinary_resource_type": None,
        "cloudinary_access_mode": None,
    }


def get_cloudinary_folder(destination_dir: Path) -> str:
    base_folder = os.getenv("CLOUDINARY_UPLOAD_FOLDER", CLOUDINARY_DEFAULT_FOLDER).strip("/")
    if destination_dir == EVENT_UPLOADS_DIR:
        return f"{base_folder}/events"
    if destination_dir == ADMIN_UPLOADS_DIR:
        return f"{base_folder}/admin"
    return f"{base_folder}/resources"


def get_cloudinary_resource_type(
    *,
    filename: Optional[str] = None,
    content_type: Optional[str] = None,
    file_type_hint: Optional[str] = None,
) -> str:
    hint = (file_type_hint or "").strip().lower()
    normalized_content_type = (content_type or "").lower()

    if hint == "audio" or normalized_content_type.startswith("audio/") or is_audio_path(filename):
        return "video"
    if hint == "video" or normalized_content_type.startswith("video/") or is_video_path(filename):
        return "video"
    if hint == "image" or normalized_content_type.startswith("image/") or is_image_path(filename):
        return "image"

    return "raw"


def configure_cloudinary():
    try:
        import cloudinary
    except ImportError as exc:  # pragma: no cover - dependency/runtime configuration
        raise HTTPException(
            status_code=500,
            detail="Cloudinary storage is enabled, but the cloudinary Python package is not installed.",
        ) from exc

    if os.getenv("CLOUDINARY_URL"):
        cloudinary.config(secure=True)
        return

    missing_keys = [
        key
        for key in [
            "CLOUDINARY_CLOUD_NAME",
            "CLOUDINARY_API_KEY",
            "CLOUDINARY_API_SECRET",
        ]
        if not os.getenv(key)
    ]

    if missing_keys:
        raise HTTPException(
            status_code=500,
            detail=f"Cloudinary storage is enabled, but {', '.join(missing_keys)} is not configured.",
        )

    cloudinary.config(
        cloud_name=os.getenv("CLOUDINARY_CLOUD_NAME"),
        api_key=os.getenv("CLOUDINARY_API_KEY"),
        api_secret=os.getenv("CLOUDINARY_API_SECRET"),
        secure=True,
    )


def upload_path_to_cloudinary(
    *,
    local_file_path: Path,
    original_name: str,
    destination_dir: Path,
    file_type_hint: Optional[str] = None,
    content_type: Optional[str] = None,
    access_mode: Optional[str] = None,
):
    configure_cloudinary()

    import cloudinary.uploader

    resource_type = get_cloudinary_resource_type(
        filename=original_name,
        content_type=content_type,
        file_type_hint=file_type_hint,
    )
    if access_mode is None:
        access_mode = get_cloudinary_access_mode(
            filename=original_name,
            file_type_hint=file_type_hint,
            content_type=content_type,
        )

    # Cloudinary caps raw files at 10 MB: store bigger documents as parts.
    if resource_type == "raw" and local_file_path.stat().st_size > CLOUDINARY_RAW_MAX_FILE_SIZE:
        return upload_oversized_raw_file_in_parts(
            local_file_path=local_file_path,
            original_name=original_name,
            destination_dir=destination_dir,
        )

    if (
        resource_type == "video"
        and (file_type_hint or "").strip().lower() == "audio"
        and local_file_path.stat().st_size >= CLOUDINARY_LARGE_UPLOAD_THRESHOLD
    ):
        local_file_path = compress_audio_for_cloudinary(local_file_path)

    upload_options = {
        "folder": get_cloudinary_folder(destination_dir),
        "resource_type": resource_type,
        "use_filename": True,
        "unique_filename": True,
        "overwrite": False,
        "type": access_mode,
    }

    try:
        if local_file_path.stat().st_size >= CLOUDINARY_LARGE_UPLOAD_THRESHOLD:
            upload_result = cloudinary.uploader.upload_large(
                str(local_file_path),
                chunk_size=CLOUDINARY_LARGE_UPLOAD_CHUNK_SIZE,
                timeout=CLOUDINARY_UPLOAD_TIMEOUT,
                **upload_options,
            )
        else:
            upload_result = cloudinary.uploader.upload(
                str(local_file_path),
                timeout=CLOUDINARY_UPLOAD_TIMEOUT,
                **upload_options,
            )
    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Cloudinary upload failed: {exc}",
        ) from exc
    secure_url = upload_result.get("secure_url") or upload_result.get("url")
    cloudinary_resource_type = upload_result.get("resource_type") or resource_type

    if not secure_url:
        raise HTTPException(status_code=502, detail="Cloudinary upload did not return a file URL.")

    return {
        "file_path": secure_url,
        "thumbnail_path": secure_url if cloudinary_resource_type == "image" else None,
        "original_filename": original_name,
        "cloudinary_public_id": upload_result.get("public_id"),
        "cloudinary_resource_type": cloudinary_resource_type,
        "cloudinary_access_mode": (upload_result.get("type") or access_mode),
    }


def compress_audio_for_cloudinary(local_file_path: Path) -> Path:
    try:
        import imageio_ffmpeg
    except ImportError as exc:  # pragma: no cover - dependency/runtime configuration
        raise HTTPException(
            status_code=500,
            detail="Audio is too large for Cloudinary and imageio-ffmpeg is not installed for compression.",
        ) from exc

    compressed_path = local_file_path.with_name(f"{local_file_path.stem}-compressed.m4a")
    ffmpeg_path = imageio_ffmpeg.get_ffmpeg_exe()
    result = subprocess.run(
        [
            ffmpeg_path,
            "-y",
            "-i",
            str(local_file_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "22050",
            "-c:a",
            "aac",
            "-b:a",
            "32k",
            "-movflags",
            "+faststart",
            str(compressed_path),
        ],
        capture_output=True,
    )

    if result.returncode != 0 or not compressed_path.exists():
        stderr = result.stderr[-4000:].decode("utf-8", "replace")
        raise HTTPException(
            status_code=502,
            detail=f"Audio compression failed before Cloudinary upload: {stderr}",
        )

    return compressed_path


def store_upload_file(
    *,
    upload_file,
    destination_dir: Path,
    preferred_name: Optional[str] = None,
    file_type_hint: Optional[str] = None,
):
    ensure_storage_dirs()

    original_name = upload_file.filename or preferred_name or "upload"
    file_extension = guess_extension(original_name, None)
    safe_stem = sanitize_filename(Path(preferred_name or original_name).stem)
    unique_name = f"{safe_stem}-{secrets.token_hex(8)}{file_extension}"

    content_type = getattr(upload_file, "content_type", None)

    # Everything (documents included) goes to cloud storage when it is
    # configured: local disks on hosts like Render are ephemeral and lose the
    # files on every deploy.
    if using_cloudinary_storage():
        with tempfile.TemporaryDirectory() as temp_dir:
            local_file_path = Path(temp_dir) / unique_name
            with local_file_path.open("wb") as buffer:
                shutil.copyfileobj(upload_file.file, buffer)

            return upload_path_to_cloudinary(
                local_file_path=local_file_path,
                original_name=original_name,
                destination_dir=destination_dir,
                file_type_hint=file_type_hint,
                content_type=content_type,
            )

    local_file_path = destination_dir / unique_name

    with local_file_path.open("wb") as buffer:
        shutil.copyfileobj(upload_file.file, buffer)

    thumbnail_public_path = None
    if is_image_path(local_file_path.name):
        thumbnail_name = f"{Path(unique_name).stem}-thumb.jpg"
        thumbnail_public_path = create_thumbnail(local_file_path, thumbnail_name)

    return {
        "file_path": build_public_path(UPLOADS_DIR, local_file_path),
        "thumbnail_path": thumbnail_public_path,
        "original_filename": original_name,
        "cloudinary_public_id": None,
        "cloudinary_resource_type": None,
    }


def remove_public_file(public_path: Optional[str]):
    if not public_path or not public_path.startswith("/uploads/"):
        return

    relative_path = public_path.removeprefix("/uploads/").strip("/")
    target_path = UPLOADS_DIR / relative_path
    if target_path.exists() and target_path.is_file():
        target_path.unlink()


def remove_cloudinary_file(
    *,
    public_id: Optional[str],
    resource_type: Optional[str],
    access_mode: Optional[str] = None,
):
    if not public_id:
        return

    configure_cloudinary()

    import cloudinary.uploader

    destroy_options = {
        "invalidate": True,
    }
    if access_mode and access_mode.strip().lower() == "private":
        destroy_options["type"] = "private"

    cloudinary.uploader.destroy(
        public_id,
        resource_type=resource_type or "image",
        **destroy_options,
    )


def remove_stored_file(
    public_path: Optional[str],
    *,
    cloudinary_public_id: Optional[str] = None,
    cloudinary_resource_type: Optional[str] = None,
    cloudinary_access_mode: Optional[str] = None,
):
    if cloudinary_public_id:
        remove_cloudinary_file(
            public_id=cloudinary_public_id,
            resource_type=cloudinary_resource_type,
            access_mode=cloudinary_access_mode,
        )
        return

    remove_public_file(public_path)


async def download_telegram_file_to_storage(
    *,
    bot_token: str,
    telegram_file_id: str,
    preferred_name: Optional[str] = None,
):
    ensure_storage_dirs()

    bot = Bot(token=bot_token)
    telegram_file = await bot.get_file(telegram_file_id)

    original_name = preferred_name or Path(telegram_file.file_path or "").name
    file_extension = guess_extension(original_name, telegram_file.file_path)
    safe_stem = sanitize_filename(Path(original_name or "telegram-file").stem)
    unique_name = f"{safe_stem}-{secrets.token_hex(8)}{file_extension}"

    local_file_path = RESOURCE_UPLOADS_DIR / unique_name
    await telegram_file.download_to_drive(custom_path=str(local_file_path))

    if using_cloudinary_storage():
        try:
            return upload_path_to_cloudinary(
                local_file_path=local_file_path,
                original_name=original_name,
                destination_dir=RESOURCE_UPLOADS_DIR,
                file_type_hint=None,
            )
        finally:
            if local_file_path.exists():
                local_file_path.unlink()

    thumbnail_public_path = None
    if file_extension.lower() in {".jpg", ".jpeg", ".png", ".webp"}:
        thumbnail_name = f"{Path(unique_name).stem}-thumb.jpg"
        thumbnail_public_path = create_thumbnail(local_file_path, thumbnail_name)

    return {
        "file_path": build_public_path(UPLOADS_DIR, local_file_path),
        "thumbnail_path": thumbnail_public_path,
        "original_filename": original_name,
        "telegram_file_path": telegram_file.file_path,
        "cloudinary_public_id": None,
        "cloudinary_resource_type": None,
    }
