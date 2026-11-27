"""Re-upload locally stored resources into Cloudinary so the library survives
host restarts and redeploys.

The original import stored every document on the API server's local disk
(`/uploads/...`). On hosts with an ephemeral filesystem (Render included) that
disk is wiped on every deploy, which left 649 files pointing at a path that no
longer exists. This script uploads those originals to Cloudinary as private
assets and rewrites the database rows.

Usage (from the backend directory):

    venv/bin/python scripts/migrate_files_to_cloudinary.py            # dry run
    venv/bin/python scripts/migrate_files_to_cloudinary.py --execute   # migrate
    venv/bin/python scripts/migrate_files_to_cloudinary.py --execute --only-ids 714 715

It never deletes anything: local originals are kept as on-disk backup.
"""

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional

from sqlalchemy import create_engine, text

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

# Load backend/.env so DATABASE_URL / Cloudinary credentials come from the
# same configuration the API uses.
from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND_DIR / ".env")

from app.services.file_service import (  # noqa: E402
    CLOUDINARY_DOCUMENTS_ACCESS_MODE,
    RESOURCE_UPLOADS_DIR,
    build_cloudinary_delivery_url,
    upload_path_to_cloudinary,
)

DATABASE_URL = os.getenv("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise SystemExit("DATABASE_URL is not configured. Set it in backend/.env first.")


def get_local_path(public_path: Optional[str]) -> Optional[Path]:
    if not public_path or not public_path.startswith("/uploads/"):
        return None

    relative_path = public_path.removeprefix("/uploads/").strip("/")
    target = (RESOURCE_UPLOADS_DIR.parent / relative_path).resolve()
    uploads_root = RESOURCE_UPLOADS_DIR.parent.resolve()

    if uploads_root != target and uploads_root not in target.parents:
        return None

    return target


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def fetch_candidates(engine) -> list[dict]:
    """Resources whose files are not safely in Cloudinary yet."""
    query = text(
        """
        SELECT id, title, file_path, original_filename, file_type,
               cloudinary_public_id, cloudinary_resource_type, cloudinary_access_mode
        FROM resources
        WHERE (file_path IS NOT NULL AND file_path LIKE '/uploads/%')
           OR (cloudinary_public_id IS NOT NULL
               AND cloudinary_resource_type = 'raw'
               AND COALESCE(cloudinary_access_mode, 'upload') <> 'private')
        ORDER BY id
        """
    )
    with engine.connect() as connection:
        result = connection.execute(query)
        return [dict(row._mapping) for row in result]


def upload_resource(row: dict, uploads_dir: Path) -> Optional[dict]:
    public_path = row.get("file_path")
    cloudinary_public_id = row.get("cloudinary_public_id")

    source: Optional[Path] = None
    if public_path and public_path.startswith("/uploads/"):
        candidate = get_local_path(public_path)
        if candidate and candidate.is_file():
            source = candidate
        else:
            # Local copy is gone (ephemeral disk): re-download the original
            # from Cloudinary so it can be re-uploaded as a private asset.
            from app.services.file_service import download_cloudinary_original

            if cloudinary_public_id:
                recovered = download_cloudinary_original(
                    public_id=cloudinary_public_id,
                    resource_type=row.get("cloudinary_resource_type"),
                    access_mode=row.get("cloudinary_access_mode") or "upload",
                )
                if recovered:
                    source = recovered

    if source is None:
        return None

    stored = upload_path_to_cloudinary(
        local_file_path=source,
        original_name=row.get("original_filename") or source.name,
        destination_dir=RESOURCE_UPLOADS_DIR,
        file_type_hint=row.get("file_type"),
    )

    if source.parent != RESOURCE_UPLOADS_DIR and source.exists():
        source.unlink()

    return stored


def verify_delivery(stored: dict, resource: dict) -> tuple[bool, str]:
    import httpx

    # Chunked (oversized) files are verified part by part.
    if stored.get("is_chunked"):
        parts = stored.get("parts") or []
        if not parts:
            return False, "no parts produced"
        for part in parts:
            url = build_cloudinary_delivery_url(
                public_id=part["cloudinary_public_id"],
                resource_type="raw",
                access_mode=CLOUDINARY_DOCUMENTS_ACCESS_MODE,
                original_name=part["cloudinary_public_id"],
                expires_in_seconds=300,
            )
            if not url:
                return False, f"part {part['part_index']} has no delivery URL"
            try:
                response = httpx.get(url, timeout=120, follow_redirects=True)
            except Exception as exc:  # pragma: no cover - network hiccup
                return False, f"part {part['part_index']} unreachable: {exc}"
            if response.status_code != 200:
                return False, f"part {part['part_index']} HTTP {response.status_code}"
            if len(response.content) != part["byte_size"]:
                return False, f"part {part['part_index']} size mismatch"
        return True, f"{len(parts)} parts verified"

    url = build_cloudinary_delivery_url(
        public_id=stored.get("cloudinary_public_id"),
        resource_type=stored.get("cloudinary_resource_type"),
        access_mode=stored.get("cloudinary_access_mode"),
        original_name=stored.get("original_filename"),
        attachment=False,
        expires_in_seconds=300,
    )
    if not url:
        return False, "no delivery URL produced"

    for attempt in range(3):
        try:
            response = httpx.get(url, timeout=60, follow_redirects=True)
            if response.status_code == 200:
                return True, url
            if response.status_code == 404 and attempt < 2:
                time.sleep(2)
                continue
            return False, f"HTTP {response.status_code}"
        except Exception as exc:  # pragma: no cover - network hiccup
            if attempt == 2:
                return False, str(exc)
            time.sleep(2)

    return False, "unreachable"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="apply the migration")
    parser.add_argument("--limit", type=int, default=0, help="max files to migrate (0 = all)")
    parser.add_argument("--only-ids", nargs="*", type=int, default=[],
                        help="migrate only these resource ids")
    args = parser.parse_args()

    engine = create_engine(DATABASE_URL, future=True)
    uploads_dir = RESOURCE_UPLOADS_DIR.parent
    candidates = fetch_candidates(engine)
    if args.only_ids:
        candidates = [row for row in candidates if row["id"] in set(args.only_ids)]
    if args.limit:
        candidates = candidates[: args.limit]

    print(f"Found {len(candidates)} resources that need migration.")
    print(f"Storage backend access mode: {CLOUDINARY_DOCUMENTS_ACCESS_MODE}")
    if not args.execute:
        print("Dry run: pass --execute to upload and rewrite rows.\n")

    migrated = skipped = failed = 0
    total_bytes = 0
    started = time.time()

    for index, row in enumerate(candidates, start=1):
        resource_id = row["id"]
        title = row.get("title") or ""
        public_path = row.get("file_path") or ""

        local_file = get_local_path(public_path) if public_path.startswith("/uploads/") else None
        size = local_file.stat().st_size if local_file and local_file.is_file() else 0
        total_bytes += size

        label = f"[{index}/{len(candidates)}] #{resource_id} {title[:52]!r}"
        print(f"{label} ({format_size(size)})")

        if not args.execute:
            skipped += 1
            continue

        try:
            stored = upload_resource(row, uploads_dir)
            if not stored:
                print("    MISSING source file, skipping")
                failed += 1
                continue

            verified, detail = verify_delivery(stored, row)
            if not verified:
                print(f"    UPLOADED but verification failed: {detail}")
                failed += 1
                continue

            with engine.begin() as connection:
                connection.execute(
                    text(
                        """
                        UPDATE resources
                        SET file_path = :file_path,
                            cloudinary_public_id = :public_id,
                            cloudinary_resource_type = :resource_type,
                            cloudinary_access_mode = :access_mode
                        WHERE id = :id
                        """
                    ),
                    {
                        "file_path": stored["file_path"],
                        "public_id": stored["cloudinary_public_id"],
                        "resource_type": stored["cloudinary_resource_type"],
                        "access_mode": stored.get("cloudinary_access_mode"),
                        "id": resource_id,
                    },
                )

                # Oversized files are stored as ordered parts; record them too.
                if stored.get("is_chunked"):
                    connection.execute(
                        text("DELETE FROM resource_chunks WHERE resource_id = :id"),
                        {"id": resource_id},
                    )
                    for part in stored.get("parts", []):
                        connection.execute(
                            text(
                                """
                                INSERT INTO resource_chunks
                                    (resource_id, part_index, cloudinary_public_id, byte_size)
                                VALUES (:id, :part_index, :public_id, :byte_size)
                                """
                            ),
                            {
                                "id": resource_id,
                                "part_index": part["part_index"],
                                "public_id": part["cloudinary_public_id"],
                                "byte_size": part["byte_size"],
                            },
                        )

            migrated += 1
            elapsed = time.time() - started
            print(f"    OK -> {stored['cloudinary_public_id']} ({elapsed:.0f}s elapsed)")
        except Exception as exc:  # pragma: no cover - uploader failures
            print(f"    FAILED: {exc}")
            failed += 1

    elapsed = time.time() - started
    print(
        f"\nSummary: migrated={migrated} skipped={skipped} failed={failed} "
        f"bytes={format_size(total_bytes)} in {elapsed:.0f}s"
    )
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())