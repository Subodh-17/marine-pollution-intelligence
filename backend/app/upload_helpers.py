"""Streaming upload persistence, SHA-256 hashing, and image dimension guard helpers."""
from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
import threading

from fastapi import HTTPException, UploadFile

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


def save_upload_with_size_limit(file, suffix: str, max_bytes: int) -> tuple[str, str]:
    """Streams an UploadFile to a safe temp file, enforcing a hard size cap
    without ever buffering the whole file in memory first. Raises
    HTTPException(413) and cleans up any partial temp file if the cap is
    exceeded - this is a real Content-Length-independent enforcement (a
    caller can't bypass it by omitting/lying about Content-Length).

    `suffix` becomes the temp file's extension only (tempfile.mkstemp-style
    random name), never derived from a user-controlled path - this, plus
    never using the raw uploaded filename as a filesystem path anywhere,
    is what prevents path traversal via a crafted filename.

    Returns (temp_path, sha256_hex) - the hash is computed in the same
    streaming pass (no second read of the file), so recording input-file
    provenance (see Investigation.config_used["input_file_sha256"]) costs
    nothing extra."""
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    written = 0
    chunk_size = 1024 * 1024
    hasher = hashlib.sha256()
    try:
        with tmp as f:
            while True:
                chunk = file.file.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        413,
                        f"Uploaded file exceeds the maximum allowed size of {max_bytes / (1024 * 1024):.0f} MB.",
                    )
                hasher.update(chunk)
                f.write(chunk)
    except HTTPException:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise
    return tmp.name, hasher.hexdigest()


async def save_upload_with_size_limit_async(file: UploadFile, suffix: str, max_bytes: int) -> tuple[str, str]:
    """Async streaming upload saver: reads bounded chunks without blocking the
    asyncio event loop and writes through a single open file handle + SHA-256 hasher."""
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
        except OSError:
            pass
        try:
            await asyncio.to_thread(os.unlink, tmp_path)
        except OSError:
            pass
        raise
    return tmp_path, hasher.hexdigest()


def check_image_dimensions(path: str, ext: str) -> None:
    """Section 9: rejects absurdly large images before they reach the
    detector pipeline (a decompression-bomb-style DoS vector), independent
    of the byte-size cap already enforced by `save_upload_with_size_limit`
    (a small file can still decode to a huge array). Any error, including a
    file that cannot be read, propagates so the upload is refused."""
    from app.satellite.real_image import check_decoded_size, check_tiff

    if ext in (".tif", ".tiff", ".geotiff"):
        import tifffile

        with _IMAGE_CHECK_LOCK, tifffile.TiffFile(path) as tf:
            check_tiff(tf)
    else:
        from PIL import Image

        with Image.open(path) as img:
            width, height = img.size
            bytes_per_sample = 2 if "16" in img.mode else 4 if img.mode in ("F", "I") else 1
            check_decoded_size(height, width, height * width * len(img.getbands()) * bytes_per_sample)
