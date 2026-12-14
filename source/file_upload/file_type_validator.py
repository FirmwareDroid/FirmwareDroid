# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
"""Content-based file type verification for uploaded firmware and APK files."""

import lzma
import struct
import threading
import zipfile
from pathlib import Path
from typing import Dict, FrozenSet

from magika import Magika

_THREAD_LOCAL_MAGIKA = threading.local()

_LZ4_FRAME_MAGICS = (
    b"\x04\x22\x4d\x18",  # Standard LZ4 frame
    b"\x02\x21\x4c\x18",  # Legacy LZ4 frame
)
_LZ4_SKIPPABLE_MAGIC_MIN = 0x184D2A50
_LZ4_SKIPPABLE_MAGIC_MAX = 0x184D2A5F
_OZIP_MAGIC = b"OPPOENCRYPT!"

# Mapping from lowercase file extension to accepted Magika output labels.
# Extensions with custom format resolvers (.lz4, .lzma, .ozip) are handled
# explicitly alongside Magika.
EXTENSION_TO_MAGIKA_LABELS: Dict[str, FrozenSet[str]] = {
    ".apk": frozenset({"apk", "zip", "unknown"}),
    ".zip": frozenset({"zip"}),
    ".tar": frozenset({"tar"}),
    ".md5": frozenset({"tar"}),
    ".gz": frozenset({"gzip"}),
    ".tgz": frozenset({"gzip"}),
    ".bz2": frozenset({"bzip"}),
    ".rar": frozenset({"rar"}),
    ".7z": frozenset({"sevenzip"}),
    ".xz": frozenset({"xz"}),
}


class FileTypeValidationError(ValueError):
    """Raised when an uploaded file's contents do not match its claimed type."""


def _get_magika() -> Magika:
    """Return a thread-local Magika instance to avoid reloading the model."""
    instance = getattr(_THREAD_LOCAL_MAGIKA, "instance", None)
    if instance is None:
        instance = Magika()
        _THREAD_LOCAL_MAGIKA.instance = instance
    return instance


def _read_header(file_path: Path, size: int = 64) -> bytes:
    """Read up to `size` leading bytes from `file_path`."""
    try:
        with open(file_path, "rb") as f:
            return f.read(size)
    except OSError as exc:
        raise FileTypeValidationError(f"Unable to read uploaded file for verification: {exc}") from exc


def _validate_apk_structure(file_path: Path) -> None:
    """Verify that an APK file is a valid ZIP archive containing AndroidManifest.xml."""
    try:
        with zipfile.ZipFile(file_path, "r") as zf:
            if "AndroidManifest.xml" not in zf.namelist():
                raise FileTypeValidationError(
                    "Uploaded .apk file does not contain AndroidManifest.xml."
                )
    except (zipfile.BadZipFile, OSError) as exc:
        raise FileTypeValidationError(f"Uploaded .apk file is not a valid APK/ZIP archive: {exc}") from exc


def _validate_lz4(file_path: Path) -> str:
    """Validate an LZ4 stream via frame magic bytes (Magika 1.0.3 has no lz4 label)."""
    header = _read_header(file_path, 4)
    if len(header) < 4:
        raise FileTypeValidationError("Uploaded .lz4 file is too small to be valid.")
    if header in _LZ4_FRAME_MAGICS:
        return "lz4"
    magic_le = struct.unpack("<I", header)[0]
    if _LZ4_SKIPPABLE_MAGIC_MIN <= magic_le <= _LZ4_SKIPPABLE_MAGIC_MAX:
        return "lz4"
    raise FileTypeValidationError("Uploaded .lz4 file lacks a valid LZ4 frame header.")


def _validate_lzma(file_path: Path, magika_label: str) -> str:
    """Validate a raw LZMA (.lzma) or XZ-wrapped stream."""
    if magika_label == "xz":
        return "xz"
    if magika_label != "unknown":
        raise FileTypeValidationError(
            f"File content detected as '{magika_label}', which does not match '.lzma'."
        )
    header = _read_header(file_path, 64)
    if len(header) < 14:
        raise FileTypeValidationError("Uploaded .lzma file is too small to be valid.")
    try:
        decompressor = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE)
        decompressor.decompress(header, max_length=64)
    except lzma.LZMAError as exc:
        raise FileTypeValidationError(f"Uploaded .lzma file has an invalid LZMA stream: {exc}") from exc
    return "lzma"


def _validate_ozip(file_path: Path, magika_label: str) -> str:
    """Validate an Oppo/OnePlus .ozip file via OPPOENCRYPT! magic or ZIP label."""
    header = _read_header(file_path, len(_OZIP_MAGIC))
    if header == _OZIP_MAGIC:
        return "ozip"
    if magika_label == "zip":
        return "zip"
    raise FileTypeValidationError(
        f"File content detected as '{magika_label}', which does not match '.ozip'."
    )


def validate_uploaded_file_type(
    file_path: Path,
    claimed_extension: str,
    upload_type: str,
) -> str:
    """
    Verify that `file_path` matches `claimed_extension` and `upload_type` using Google Magika.

    Uses `Magika.identify_path()` so large firmware archives are inspected via bounded
    chunk sampling without loading the entire file into memory.

    :param file_path: Path to the staged uploaded file on disk.
    :param claimed_extension: Lowercase extension from ALLOWED_EXTENSIONS (e.g. '.zip', '.apk').
    :param upload_type: Upload category ('firmware' or 'apk').
    :return: Detected content type label.
    :raises FileTypeValidationError: If the file content does not match the claimed type.
    """
    ext = claimed_extension.lower()
    if ext == ".apk" and upload_type != "apk":
        raise FileTypeValidationError('APK files must be uploaded with type "apk".')
    if upload_type == "apk" and ext != ".apk":
        raise FileTypeValidationError('Uploads with type "apk" must have a ".apk" extension.')

    result = _get_magika().identify_path(file_path)
    if not result.ok:
        raise FileTypeValidationError(f"File type identification failed: {result.status}")

    detected_label = str(result.output.label)

    if ext == ".lz4":
        return _validate_lz4(file_path)
    if ext == ".lzma":
        return _validate_lzma(file_path, detected_label)
    if ext == ".ozip":
        return _validate_ozip(file_path, detected_label)

    expected_labels = EXTENSION_TO_MAGIKA_LABELS.get(ext)
    if expected_labels is None:
        raise FileTypeValidationError(f"Unsupported file extension: {ext}")

    if detected_label not in expected_labels:
        raise FileTypeValidationError(
            f"File content detected as '{detected_label}', which does not match '{ext}'."
        )

    if ext == ".apk":
        _validate_apk_structure(file_path)

    return detected_label
