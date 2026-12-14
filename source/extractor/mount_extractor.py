import logging
import os
import tempfile
from extractor.mount_commands import copy_files_and_unmount
from firmware_handler.ext4_mount_util import run_simg2img_convert


def mount_extract(source_file_path, destination_dir):
    """
    Extract image from the given image file by mounting it read-only.

    :param source_file_path: str - path to the image file.
    :param destination_dir: str - path where the file is extracted to.

    :return: boolean - True in case it was successfully extracted.
    """
    is_success = False
    try:
        is_copy_success = copy_files_and_unmount(source_file_path, destination_dir)
        if is_copy_success:
            is_success = True
    except Exception as e:
        logging.error(f"Error while mounting/extracting image {source_file_path}: {e}")
        is_success = False
    return is_success


def simg2img_and_mount_extract(source_file_path, destination_dir):
    """
    Convert an Android sparse image to raw and extract it via mount_extract.

    :param source_file_path: str - path to the sparse image file.
    :param destination_dir: str - path where the file is extracted to.

    :return: boolean - True in case it was successfully extracted.
    """
    is_success = False
    try:
        with tempfile.TemporaryDirectory(dir=destination_dir, prefix="fmd_simg_") as temp_raw_dir:
            img_raw_file_path = run_simg2img_convert(source_file_path, temp_raw_dir)
            logging.info(f"Converted image with simg2img successfully to {img_raw_file_path}")
            is_success = mount_extract(img_raw_file_path, destination_dir)
    except Exception as e:
        logging.error(f"Error while extracting sparse image {source_file_path}: {e}")
        is_success = False
    return is_success

