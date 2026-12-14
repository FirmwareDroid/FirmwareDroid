# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
"""Unit and security tests for the file upload endpoint and Magika validator."""

import bz2
import gzip
import io
import lzma
import os
import stat
import sys
import tarfile
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from django.conf import settings

if not settings.configured:
    settings.configure(
        DEBUG=True,
        REST_FRAMEWORK={
            "DEFAULT_AUTHENTICATION_CLASSES": (),
            "DEFAULT_PERMISSION_CLASSES": (),
        },
    )

# Allow running unit tests outside the full container when container-only deps
# (e.g. log4mongo) are absent.
try:
    import model.StoreSetting  # noqa: F401
except ModuleNotFoundError:
    model_pkg = sys.modules.get("model") or types.ModuleType("model")
    store_mod = types.ModuleType("model.StoreSetting")
    store_mod.get_active_store_by_index = lambda idx: None
    model_pkg.StoreSetting = store_mod
    sys.modules["model"] = model_pkg
    sys.modules["model.StoreSetting"] = store_mod

from rest_framework import status

from file_upload.file_type_validator import (
    FileTypeValidationError,
    validate_uploaded_file_type,
)
from file_upload.views import ALLOWED_EXTENSIONS, FileUploadView


def _make_zip_bytes(entries: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_tar_bytes() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        data = b"ro.build.version.release=14\n" * 20
        info = tarfile.TarInfo("build.prop")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FileTypeValidatorTestCase(unittest.TestCase):
    """Tests for Magika-backed content verification."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _write_temp(self, name: str, data: bytes) -> Path:
        p = self.base / name
        p.write_bytes(data)
        return p

    def test_valid_zip_firmware(self):
        path = self._write_temp("fw.zip", _make_zip_bytes({"system.img": b"A" * 2048}))
        label = validate_uploaded_file_type(path, ".zip", "firmware")
        self.assertEqual(label, "zip")

    def test_valid_apk(self):
        path = self._write_temp(
            "app.apk",
            _make_zip_bytes(
                {
                    "AndroidManifest.xml": b"\x03\x00\x08\x00" + b"\x00" * 64,
                    "classes.dex": b"dex\n035\x00" + b"\x00" * 128,
                }
            ),
        )
        label = validate_uploaded_file_type(path, ".apk", "apk")
        self.assertIn(label, {"apk", "zip"})

    def test_valid_tar_and_odin_md5(self):
        tar_bytes = _make_tar_bytes()
        tar_path = self._write_temp("fw.tar", tar_bytes)
        md5_path = self._write_temp("fw.tar.md5", tar_bytes + b"d41d8cd98f00b204e9800998ecf8427e  fw.tar\n")
        self.assertEqual(validate_uploaded_file_type(tar_path, ".tar", "firmware"), "tar")
        self.assertEqual(validate_uploaded_file_type(md5_path, ".md5", "firmware"), "tar")

    def test_valid_gzip_and_tgz(self):
        gz_bytes = gzip.compress(_make_tar_bytes())
        gz_path = self._write_temp("fw.gz", gz_bytes)
        tgz_path = self._write_temp("fw.tgz", gz_bytes)
        self.assertEqual(validate_uploaded_file_type(gz_path, ".gz", "firmware"), "gzip")
        self.assertEqual(validate_uploaded_file_type(tgz_path, ".tgz", "firmware"), "gzip")

    def test_valid_bz2(self):
        bz_bytes = bz2.compress(b"firmware-payload-" * 100)
        path = self._write_temp("fw.bz2", bz_bytes)
        self.assertEqual(validate_uploaded_file_type(path, ".bz2", "firmware"), "bzip")

    def test_valid_xz(self):
        xz_bytes = lzma.compress(b"firmware-payload-" * 100, format=lzma.FORMAT_XZ)
        path = self._write_temp("fw.xz", xz_bytes)
        self.assertEqual(validate_uploaded_file_type(path, ".xz", "firmware"), "xz")

    def test_valid_lzma(self):
        lzma_bytes = lzma.compress(b"firmware-payload-" * 100, format=lzma.FORMAT_ALONE)
        path = self._write_temp("fw.lzma", lzma_bytes)
        self.assertEqual(validate_uploaded_file_type(path, ".lzma", "firmware"), "lzma")

    def test_valid_lz4(self):
        lz4_bytes = b"\x04\x22\x4d\x18\x60\x40\x82\x00\x00\x00\x00" + b"\x00" * 64
        path = self._write_temp("boot.lz4", lz4_bytes)
        self.assertEqual(validate_uploaded_file_type(path, ".lz4", "firmware"), "lz4")

    def test_valid_ozip(self):
        ozip_bytes = b"OPPOENCRYPT!" + os.urandom(128)
        path = self._write_temp("fw.ozip", ozip_bytes)
        self.assertEqual(validate_uploaded_file_type(path, ".ozip", "firmware"), "ozip")

    def test_rejects_shell_script_renamed_to_zip(self):
        path = self._write_temp("evil.zip", b"#!/bin/sh\nrm -rf /\n" * 10)
        with self.assertRaises(FileTypeValidationError):
            validate_uploaded_file_type(path, ".zip", "firmware")

    def test_rejects_elf_binary_renamed_to_tar(self):
        elf_bytes = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 256
        path = self._write_temp("evil.tar", elf_bytes)
        with self.assertRaises(FileTypeValidationError):
            validate_uploaded_file_type(path, ".tar", "firmware")

    def test_rejects_html_renamed_to_apk(self):
        html_bytes = b"<!DOCTYPE html><html><script>alert(1)</script></html>\n" * 5
        path = self._write_temp("evil.apk", html_bytes)
        with self.assertRaises(FileTypeValidationError):
            validate_uploaded_file_type(path, ".apk", "apk")

    def test_rejects_plain_zip_without_manifest_as_apk(self):
        path = self._write_temp("not_an_apk.apk", _make_zip_bytes({"readme.txt": b"hello"}))
        with self.assertRaises(FileTypeValidationError):
            validate_uploaded_file_type(path, ".apk", "apk")

    def test_rejects_extension_content_mismatch(self):
        gz_bytes = gzip.compress(b"hello" * 50)
        path = self._write_temp("actually_gzip.zip", gz_bytes)
        with self.assertRaises(FileTypeValidationError):
            validate_uploaded_file_type(path, ".zip", "firmware")

    def test_rejects_shell_script_renamed_to_lz4_or_lzma_or_ozip(self):
        payload = b"#!/usr/bin/env python3\nprint('pwned')\n" * 10
        for ext in (".lz4", ".lzma", ".ozip"):
            path = self._write_temp(f"evil{ext}", payload)
            with self.assertRaises(FileTypeValidationError):
                validate_uploaded_file_type(path, ext, "firmware")

    def test_rejects_apk_with_firmware_type(self):
        path = self._write_temp("app.apk", _make_zip_bytes({"AndroidManifest.xml": b"x"}))
        with self.assertRaises(FileTypeValidationError):
            validate_uploaded_file_type(path, ".apk", "firmware")


class FileUploadViewTestCase(unittest.TestCase):
    """Integration-style unit tests for FileUploadView.upload."""

    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.fw_dir = Path(self.tmp_dir.name) / "firmware_import"
        self.apk_dir = Path(self.tmp_dir.name) / "apk_import"
        self.fw_dir.mkdir(parents=True, exist_ok=True)
        self.apk_dir.mkdir(parents=True, exist_ok=True)

        self.mock_store = Mock()
        self.mock_store.get_store_paths.return_value = {
            "FIRMWARE_FOLDER_IMPORT": str(self.fw_dir),
            "ANDROID_APP_IMPORT": str(self.apk_dir),
        }

    def tearDown(self):
        self.tmp_dir.cleanup()

    def _make_request(self, filename: str, content: bytes, upload_type: str, storage_index: str = "0"):
        mock_file = Mock()
        mock_file.name = filename
        mock_file.size = len(content)
        mock_file.chunks.return_value = [content]

        mock_request = Mock()
        mock_request.headers = {}
        mock_request.FILES = {"file": mock_file}
        mock_request.data = {"type": upload_type, "storage_index": storage_index}
        return mock_request

    def test_allowed_extensions_include_expected_formats(self):
        expected = {
            ".zip", ".tar", ".gz", ".bz2", ".md5", ".lz4",
            ".tgz", ".rar", ".7z", ".lzma", ".xz", ".ozip", ".apk",
        }
        self.assertEqual(set(ALLOWED_EXTENSIONS), expected)

    @patch("file_upload.views.get_active_store_by_index")
    def test_upload_valid_firmware_zip_succeeds(self, mock_get_store):
        mock_get_store.return_value = self.mock_store
        zip_bytes = _make_zip_bytes({"system.img": b"B" * 2048})
        req = self._make_request("test_firmware.zip", zip_bytes, "firmware")

        response = FileUploadView().upload(req)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["success"])
        dest = self.fw_dir / "test_firmware.zip"
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.read_bytes(), zip_bytes)
        self.assertEqual(stat.S_IMODE(dest.stat().st_mode), 0o600)
        # Ensure no leftover staging temp files
        self.assertEqual(list(self.fw_dir.glob(".upload_*")), [])

    @patch("file_upload.views.get_active_store_by_index")
    def test_upload_valid_apk_succeeds(self, mock_get_store):
        mock_get_store.return_value = self.mock_store
        apk_bytes = _make_zip_bytes({"AndroidManifest.xml": b"\x03\x00\x08\x00" + b"\x00" * 64})
        req = self._make_request("sample.apk", apk_bytes, "apk")

        response = FileUploadView().upload(req)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue((self.apk_dir / "sample.apk").is_file())

    @patch("file_upload.views.get_active_store_by_index")
    def test_upload_spoofed_zip_is_rejected_and_cleaned_up(self, mock_get_store):
        mock_get_store.return_value = self.mock_store
        evil_bytes = b"#!/bin/sh\necho malicious\n" * 10
        req = self._make_request("malicious.zip", evil_bytes, "firmware")

        response = FileUploadView().upload(req)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("error", response.data)
        self.assertFalse((self.fw_dir / "malicious.zip").exists())
        self.assertEqual(list(self.fw_dir.glob(".upload_*")), [])

    @patch("file_upload.views.get_active_store_by_index")
    def test_upload_path_traversal_filename_is_sanitized(self, mock_get_store):
        mock_get_store.return_value = self.mock_store
        zip_bytes = _make_zip_bytes({"boot.img": b"C" * 1024})
        req = self._make_request("../../escape.zip", zip_bytes, "firmware")

        response = FileUploadView().upload(req)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue((self.fw_dir / "....escape.zip").is_file())
        self.assertFalse((Path(self.tmp_dir.name) / "escape.zip").exists())

    def test_upload_empty_file_rejected(self):
        req = self._make_request("empty.zip", b"", "firmware")
        response = FileUploadView().upload(req)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_upload_invalid_type_rejected(self):
        req = self._make_request("fw.zip", b"data", "executable")
        response = FileUploadView().upload(req)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


if __name__ == "__main__":
    unittest.main()
