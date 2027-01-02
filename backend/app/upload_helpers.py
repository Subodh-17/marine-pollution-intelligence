"""Streaming upload persistence, SHA-256 hashing, and image dimension guard helpers."""
from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import threading

from fastapi import HTTPException, UploadFile

from app.logging_config import get_logger

_log = get_logger("upload_helpers")

# Checking runs before a processing slot is taken, so it gets its own limit of one at a time.
_IMAGE_CHECK_LOCK = threading.Lock()


def compute_file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


async def save_upload_with_size_limit_async(file: UploadFile, suffix: str, max_bytes: int) -> tuple[str, str]:
    """Streams an upload to a temp file in chunks, without blocking the event loop.

    The size cap counts the bytes received, so a missing or false Content-Length
    cannot bypass it. The temp file gets a random name plus `suffix`; the uploaded
    filename is never used as a path, which prevents path traversal. A refused or
    cancelled upload leaves no file behind. Returns (temp_path, sha256_hex)."""
    tmp = await asyncio.to_thread(tempfile.NamedTemporaryFile, mode="wb", delete=False, suffix=suffix)
    tmp_path = tmp.name
    written = 0
    chunk_size = 1024 * 1024
    hasher = hashlib.sha256()

    def _write_chunk(chunk_bytes: bytes) -> None:
        hasher.update(chunk_bytes)
        tmp.write(chunk_bytes)

    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                raise HTTPException(
                    413,
                    f"Uploaded file exceeds the maximum allowed size of {max_bytes / (1024 * 1024):.0f} MB.",
                )
            await asyncio.to_thread(_write_chunk, chunk)
        await asyncio.to_thread(tmp.close)
    except BaseException:
        try:
            await asyncio.to_thread(tmp.close)
        except OSError as exc:
            _log.debug("the temporary upload was not closed cleanly (%s)", type(exc).__name__)
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError as clean_exc:
            _log.warning("upload_temp_file_not_removed", extra={"path": tmp_path, "error": str(clean_exc)})
        raise
    return tmp_path, hasher.hexdigest()


def check_image_dimensions(path: str, ext: str) -> None:
    """Section 9: rejects absurdly large images before they reach the
    detector pipeline (a decompression-bomb-style DoS vector), independent
    of the byte-size cap already enforced by `save_upload_with_size_limit_async`
    (a small file can still decode to a huge array). Any error, including a
    file that cannot be read, propagates so the upload is refused."""
    from app.satellite.real_image import check_decoded_size, check_tiff

    if ext in (".tif", ".tiff", ".geotiff"):
        import tifffile

        with _IMAGE_CHECK_LOCK, tifffile.TiffFile(path) as tf:
            check_tiff(tf)
    else:
        from PIL import Image

        with _IMAGE_CHECK_LOCK, Image.open(path) as img:
            width, height = img.size
            bytes_per_sample = 2 if "16" in img.mode else 4 if img.mode in ("F", "I") else 1
            check_decoded_size(height, width, height * width * len(img.getbands()) * bytes_per_sample)
