# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
import filecmp
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from extractor.app_extractor import app_extractor
from extractor.bin_extractor.payload_dumper_go import payload_dumper_go_extractor
from extractor.binwalk_extractor import binwalk_extract
from extractor.ext4_extractor import extract_dat, extract_simg_ext4, extract_ext4, extract_ext4_debugfs
from extractor.f2fs_guestfs_extractor import extract_f2fs_with_guestfs, f2fs_has_compression
from extractor.lpunpack_extractor import lpunpack_extractor
from extractor.mount_extractor import mount_extract, simg2img_and_mount_extract
from extractor.nb0_extractor import extract_nb0
from extractor.pac_extractor import extract_pac
from extractor.unblob_extractor import unblob_extract
from extractor.unzipper import extract_tar, extract_zip, extract_gz
from extractor.lz4_extractor import extract_lz4
from extractor.brotli_extractor import extract_brotli
from firmware_handler.const_regex_patterns import EXT_IMAGE_PATTERNS_DICT
from firmware_handler.ext4_mount_util import run_simg2img_convert
from firmware_handler.firmware_file_indexer import create_firmware_file_list


EXTRACTION_SEMAPHORE = threading.Semaphore(20)
MAX_EXTRACTION_DEPTH = 10
SUPPORTED_FILE_TYPE_REGEX = r"(zip|tar|md5|lz4|pac|nb0|bin|br|dat|tgz|gz|app|rar|ozip|APP)$"
THIRD_LAYER_SUPPORT_FILE_TYPES = [".apex", ".capex"]
SKIP_FILE_PATTERN_LIST = ["[.]new[.]dat$", "[.]patch[.]dat$"]

EXTRACT_FUNCTION_MAP_DICT = {
    ".zip": [extract_zip],
    ".tar": [extract_tar],
    ".tgz": [extract_tar],
    ".gz": [extract_gz],
    ".md5": [extract_tar],
    ".lz4": [extract_lz4],
    ".pac": [extract_pac],
    ".nb0": [extract_nb0],
    ".bin": [payload_dumper_go_extractor],
    ".br": [extract_brotli],
    ".dat": [extract_dat],
    ".app": [app_extractor]
}

GENERIC_EXTRACT_FUNC_DICT = {
    "unblob": unblob_extract,
    "binwalk": binwalk_extract
}


def delete_file_safely(file_path):
    try:
        file_path = os.path.abspath(file_path)
        os.remove(file_path)
    except FileNotFoundError:
        logging.error(f"Error deleting - File not found: {file_path}")
        pass


def get_file_size_mb(file_path):
    size_in_bytes = os.path.getsize(file_path)
    size_in_mb = size_in_bytes / (1024 * 1024)
    return size_in_mb


def get_file_list(destination_dir):
    logging.info(f"Checking files in directory: {destination_dir}")
    if not os.path.exists(destination_dir):
        logging.error(f"Directory does not exist: {destination_dir}")
        return []

    file_list = []
    for root, dirs, files in os.walk(destination_dir, followlinks=False):
        for file in files:
            file_path = str(os.path.join(root, file))
            file_path_abs = os.path.abspath(file_path)
            if os.path.exists(file_path_abs):
                file_list.append(file_path_abs)
    return file_list


def match_filename_against_patterns(filename, patterns_dict):
    """
    Matches a filename against a dictionary of patterns.

    :param filename: str - filename to match.
    :param patterns_dict: regex patterns to match against.

    :return: bool - flag if the filename matches the patterns.
    """
    for pattern_list in patterns_dict.values():
        for pattern in pattern_list:
            file_extension = os.path.splitext(filename)[1].lower()
            if re.search(pattern, filename) and not re.search(SUPPORTED_FILE_TYPE_REGEX, file_extension):
                logging.info(f"Matched pattern: {pattern} for file: {filename}")
                return True
    return False


def is_partition_found(file_list):
    """
    Check if a main partition was found in the extracted archive.

    :param file_list: list(str) - file paths to check for.

    :return: bool - flag if the main partition was found.

    """
    has_partition = False
    for file in file_list:
        if match_filename_against_patterns(file, EXT_IMAGE_PATTERNS_DICT):
            has_partition = True
            break
    return has_partition


def has_extracted_all_supported_files(file_list):
    """
    Check if all supported files were extracted.

    :param file_list: list(str) - file paths to check for.

    :return: bool - flag if all supported files were extracted.

    """
    has_all_files = True
    for file in file_list:
        if not os.path.isfile(file):
            continue
        if re.search(SUPPORTED_FILE_TYPE_REGEX, file):
            has_all_files = False
            break
    logging.info(f"Has all files extracted: {has_all_files}")
    return has_all_files


def filter_supported_files(file_list):
    pattern = re.compile(SUPPORTED_FILE_TYPE_REGEX)
    filtered_list = [file for file in file_list if os.path.isfile(file) and pattern.search(file)]
    return filtered_list


def extract_first_layer(firmware_archive_file_path, destination_dir):
    """
    Extract the first layer of the firmware archive. Stops extracting when an Android partition (.img file) is found.

    :param firmware_archive_file_path: str - path to the firmware archive.
    :param destination_dir: str - path to the folder where the data is extracted to.

    :return: list(str) - list of paths to the extracted files.

    """
    file_list = extract_list_of_files([firmware_archive_file_path],
                                      destination_dir,
                                      delete_compressed_file=False,
                                      unblob_depth=1)
    logging.info(f"Extracted files count: {len(file_list)}")
    logging.info(f"Checking if enough data is extracted in folder : {destination_dir}")
    is_enough_depth = False
    folder_list = set()
    for file_path in file_list:
        parent_dir = os.path.dirname(file_path)
        if os.path.isdir(parent_dir) and parent_dir not in folder_list:
            logging.info(f"Folder test : {parent_dir}")
            is_enough_depth = is_enough_extracted(parent_dir)
            main_folder = parent_dir
            if is_enough_depth:
                break
        folder_list.add(parent_dir)
    logging.info(f"Encountered enough depth: {is_enough_depth}")
    if not is_enough_depth:
        file_list = extract_support_file_types_recursively(file_list, destination_dir)
    return file_list


def extract_support_file_types_recursively(file_path_list, destination_dir):
    """
    Extract all supported file types recursively.

    :param file_path_list: list(str) - paths to the files to extract.
    :param destination_dir: str - path to the folder where the data is extracted to.

    :return: list(str) - list of paths to the extracted files.
    """
    file_list = filter_supported_files(file_path_list)
    logging.info(f"Filtered files count: {len(file_list)}")
    max_depth = 0
    while max_depth < MAX_EXTRACTION_DEPTH and has_extracted_all_supported_files(file_list) is False:
        try:
            logging.info(f"Checking for Android partition in the first layer depth: {max_depth} | "
                         f"File count: {len(file_list)}")
            file_list = extract_list_of_files(file_list,
                                              destination_dir,
                                              delete_compressed_file=True,
                                              unblob_depth=1)
            logging.info(f"Extracted files count: {len(file_list)}")
            filtered_file_list = filter_supported_files(file_list)
            logging.info(f"Filtered files count: {len(filtered_file_list)}")
            if len(filtered_file_list) > 0:
                file_list = filtered_file_list
        except Exception as err:
            logging.warning(err)
        finally:
            max_depth = max_depth + 1
    logging.info(f"First layer processing done. Depth: {max_depth}")
    return file_list


def get_raw_image(file_path_list):
    raw_image_path = None
    for file_path in file_path_list:
        if os.path.basename(file_path) == "raw.image":
            raw_image_path = file_path
    return raw_image_path


def copy_link_or_file(src, dst, *, follow_symlinks=False):
    if os.path.islink(src):
        # Recreate the symlink exactly as it points, valid or dangling
        link_target = os.readlink(src)
        if os.path.lexists(dst):
            os.unlink(dst)
        os.symlink(link_target, dst)
    else:
        shutil.copy2(src, dst, follow_symlinks=follow_symlinks)


def extract_second_layer(firmware_archive_file_path,
                         destination_dir,
                         extracted_archive_dir_path,
                         partition_name,
                         save=True):
    firmware_archive_file_path = os.path.abspath(firmware_archive_file_path)
    destination_dir = os.path.abspath(destination_dir)
    firmware_file_list = []
    logging.info(f"Extracting all layers of the firmware archive: {firmware_archive_file_path}")
    is_success = False
    if partition_name == "super":
        super_extract_dir = tempfile.mkdtemp(dir=extracted_archive_dir_path, prefix="fmd_extract_super_")
        super_extract_dir = os.path.abspath(super_extract_dir)
        is_success = lpunpack_extractor(firmware_archive_file_path, super_extract_dir)
        if is_success:
            logging.info(f"Extracted super image to: {super_extract_dir}")
            firmware_file_list = create_firmware_file_list(super_extract_dir, partition_name, save=save)
    if not is_success:
        extract_image_file(firmware_archive_file_path, destination_dir)
        remove_fmd_temp_directories(destination_dir)
        firmware_file_list = create_firmware_file_list(destination_dir, partition_name, save=save)
    return firmware_file_list


def _extract_single_third_layer_file(firmware_file, destination_dir, partition_name, save=True):
    """
    Extracts a single .apex or .capex file into its own sub_extract_folder
    and indexes only the newly extracted files.
    """
    apex_path = firmware_file.absolute_store_path
    if not (os.path.isfile(apex_path) and not os.path.islink(apex_path)):
        return []

    apex_file_name_no_ext = os.path.basename(apex_path).replace(".", "_")
    sub_extract_folder = os.path.join(str(destination_dir), str(apex_file_name_no_ext))
    os.makedirs(sub_extract_folder, exist_ok=True)

    apex_extract_dir = tempfile.mkdtemp(dir=sub_extract_folder,
                                        prefix=f"fmd_extract_{apex_file_name_no_ext}_")
    apex_extract_dir = os.path.abspath(apex_extract_dir)
    file_extension = os.path.splitext(apex_path)[1].lower()

    with EXTRACTION_SEMAPHORE:
        if file_extension == ".capex":
            is_success = unblob_extract(apex_path,
                                        apex_extract_dir,
                                        depth=2,
                                        worker_count=2,
                                        allow_extension_list=THIRD_LAYER_SUPPORT_FILE_TYPES)
        else:
            is_success = unblob_extract(apex_path,
                                        apex_extract_dir,
                                        depth=1,
                                        worker_count=2,
                                        allow_extension_list=THIRD_LAYER_SUPPORT_FILE_TYPES)
        if is_success:
            file_path_list = get_file_list(apex_extract_dir)
            for file_path in file_path_list:
                file_name = os.path.basename(file_path).lower().strip()
                if file_name.endswith(".img"):
                    apex_payload_extract_dir = tempfile.mkdtemp(
                        dir=sub_extract_folder,
                        prefix=f"fmd_extract_apex_payload_{apex_file_name_no_ext}_",
                    )
                    apex_payload_extract_dir = os.path.join(
                        os.path.abspath(apex_payload_extract_dir),
                        f"{apex_file_name_no_ext}/",
                    )
                    os.makedirs(apex_payload_extract_dir, exist_ok=True)
                    logging.info(f"Third layer extraction for: {file_name}, to: {apex_payload_extract_dir}")
                    unblob_extract(file_path,
                                   apex_payload_extract_dir,
                                   depth=1,
                                   worker_count=2)

    remove_fmd_temp_directories(sub_extract_folder)
    return create_firmware_file_list(
        sub_extract_folder,
        partition_name,
        relative_root=destination_dir,
        save=save,
    )


def extract_third_layer(firmware_file_list,
                        destination_dir,
                        extracted_archive_dir_path,
                        partition_name,
                        save=True):
    """
    Extract firmware files within the firmware itself (third layer), such as .apex and .capex.
    Extracts and indexes only the newly extracted APEX/CAPEX directories in parallel.

    :param destination_dir: str - path to the directory where the data is extracted to.
    :param firmware_file_list: list(class:"FirmwareFile") - list of firmware files to extract.
    :param extracted_archive_dir_path: str - path to the directory where the extracted files are stored.
    :param partition_name: str - name of the partition.
    :param save: bool - whether to persist created FirmwareFile documents immediately.

    :return: list(class:"FirmwareFile") - list of newly extracted firmware files.
    """
    logging.info(f"Extracting third layer of the firmware archive: {len(firmware_file_list)} files")
    target_files = [
        fw_file for fw_file in firmware_file_list
        if not fw_file.is_directory
        and any(fw_file.name.endswith(ext) for ext in THIRD_LAYER_SUPPORT_FILE_TYPES)
    ]
    if not target_files:
        return []

    all_firmware_files_extracted_list = []
    max_workers = min(4, len(target_files))
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [
            executor.submit(_extract_single_third_layer_file, fw_file, destination_dir, partition_name, save)
            for fw_file in target_files
        ]
        for future in as_completed(futures):
            try:
                all_firmware_files_extracted_list.extend(future.result())
            except Exception as err:
                logging.warning(f"Third layer extraction failed for an item in {partition_name}: {err}")

    return all_firmware_files_extracted_list


def attempt_sparse_img_convertion(android_sparse_img_path, destination_dir):
    is_success = False
    raw_image_path = None
    try:
        raw_image_path = run_simg2img_convert(android_sparse_img_path, destination_dir)
        is_success = True
    except Exception as err:
        logging.debug(err)
    return is_success, raw_image_path


def remove_fmd_temp_directories(search_path):
    """
    Deletes all temporary directories with a prefix of "fmd_extract_" and moves the files one level up.
    Targeted cleanup: Only checks for and removes ".unknown" files in the exact folders
    where an unblob "_extract" directory was found.

    :param search_path: str - path to the directory to search in.
    """
    for root, dirs, files in os.walk(search_path, followlinks=False):
        # Flag to track if we found an unblob folder in this specific 'root'
        clean_unblob_files = False

        for directory in dirs[:]:
            temp_dir = os.path.join(root, directory)

            # Check directory existence
            dirs_are_valid = os.path.isdir(temp_dir) and os.path.isdir(root)

            # Check naming conditions
            is_fmd = directory.startswith("fmd_extract")
            is_numeric = directory.endswith("_extract") and re.match(r'^\d+[-\d\.]', directory) and not "apex" in directory.lower()

            if dirs_are_valid and (is_fmd or is_numeric):
                if is_numeric:
                    clean_unblob_files = True

                move_all_files_and_folders(temp_dir, root)
                logging.info(f"Removing temporary directory: {temp_dir}")
                shutil.rmtree(temp_dir, ignore_errors=True)
                dirs.remove(directory)

        if clean_unblob_files:
            for file in files:
                if file.endswith(".unknown") and re.match(r'^\d+[-\d\.]', file):
                    file_path = os.path.join(root, file)
                    logging.info(f"Removing unextracted unblob file: {file_path}")
                    try:
                        os.remove(file_path)
                    except OSError as err:
                        logging.error(f"Failed to remove {file_path}: {err}")


def detect_image_format(image_path):
    """
    Detect filesystem / container format from magic bytes in the first 2 KB.

    :param image_path: str - path to the image file.
    :return: str - one of 'sparse', 'erofs', 'ext4', 'f2fs', 'squashfs', or 'unknown'.
    """
    try:
        with open(image_path, "rb") as f:
            header = f.read(2048)
    except OSError:
        return "unknown"

    if len(header) >= 4 and header[0:4] == b"\x3a\xff\x26\xed":
        return "sparse"
    if len(header) >= 4 and header[0:4] in (b"hsqs", b"sqsh"):
        return "squashfs"
    if len(header) >= 1028:
        if header[1024:1028] == b"\xe2\xe1\xf5\xe0":
            return "erofs"
        if header[1024:1028] == b"\x10\x20\xf5\xf2":
            return "f2fs"
    if len(header) >= 1082 and header[1080:1082] == b"\x53\xef":
        return "ext4"
    return "unknown"


def _extract_erofs_direct(image_path, extract_dir_path):
    """Extract an EROFS image directly via fsck.erofs without sudo/mounting."""
    fsck_bin = shutil.which("fsck.erofs")
    if not fsck_bin:
        return False
    os.makedirs(extract_dir_path, exist_ok=True)
    try:
        res = subprocess.run(
            [fsck_bin, f"--device={image_path}", f"--extract={extract_dir_path}", "--no-preserve"],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        return res.returncode == 0
    except Exception as err:
        logging.warning(f"fsck.erofs failed for {image_path}: {err}")
        return False


def _extract_squashfs_direct(image_path, extract_dir_path):
    """Extract a SquashFS image directly via unsquashfs."""
    unsquashfs_bin = shutil.which("unsquashfs")
    if not unsquashfs_bin:
        return False
    os.makedirs(extract_dir_path, exist_ok=True)
    try:
        res = subprocess.run(
            [unsquashfs_bin, "-f", "-d", extract_dir_path, image_path],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        return res.returncode == 0
    except Exception as err:
        logging.warning(f"unsquashfs failed for {image_path}: {err}")
        return False


def _extract_f2fs_direct(image_path, extract_dir_path):
    """Extract an F2FS image in userspace via f2fs-extractor without kernel mounting."""
    f2fs_bin = shutil.which("f2fs-extractor")
    if not f2fs_bin:
        return False
    os.makedirs(extract_dir_path, exist_ok=True)
    try:
        res = subprocess.run(
            [f2fs_bin, "extract", image_path, extract_dir_path],
            capture_output=True,
            text=True,
            timeout=1800,
        )
        if res.returncode != 0:
            logging.warning(f"f2fs-extractor failed for {image_path} (rc={res.returncode}): {res.stderr.strip()}")
            return False
        return True
    except Exception as err:
        logging.warning(f"f2fs-extractor failed for {image_path}: {err}")
        return False


def _extract_raw_image_by_format(raw_image_path, extract_dir_path, fs_format):
    """
    Mount-first, format-aware extraction for a non-sparse raw filesystem image.
    Preserves metadata/symlinks by mounting first when possible, then falls back to
    fast native C tools (fsck.erofs, debugfs, unsquashfs) before pure-Python/unblob/binwalk.
    """
    if fs_format == "erofs":
        if _extract_erofs_direct(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with fsck.erofs")
            return True
        if mount_extract(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with mount extractor")
            return True
    elif fs_format == "ext4":
        if mount_extract(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with mount extractor")
            return True
        if extract_ext4_debugfs(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with debugfs")
            return True
        if extract_ext4(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with ext4extractor")
            return True
    elif fs_format == "f2fs":
        # A kernel mount is correct whenever it succeeds: kernels without F2FS compression
        # support refuse to mount images that use it.
        if mount_extract(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with mount extractor (F2FS)")
            return True
        if f2fs_has_compression(raw_image_path):
            # Userspace F2FS readers and unblob/binwalk would copy compressed clusters without
            # decompressing them, i.e. store corrupted files. Only a kernel can read these images.
            if extract_f2fs_with_guestfs(raw_image_path, extract_dir_path):
                logging.debug("Image extraction successful with libguestfs (compressed F2FS)")
                return True
            logging.error(f"Compressed F2FS image could not be extracted (mount and libguestfs failed): "
                          f"{raw_image_path}")
            return False
        if _extract_f2fs_direct(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with f2fs-extractor")
            return True
    elif fs_format == "squashfs":
        if _extract_squashfs_direct(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with unsquashfs")
            return True
    else:
        if mount_extract(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with mount extractor")
            return True
        if extract_ext4_debugfs(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with debugfs")
            return True
        if extract_ext4(raw_image_path, extract_dir_path):
            logging.debug("Image extraction successful with ext4extractor")
            return True

    if unblob_extract(raw_image_path, extract_dir_path, depth=25):
        logging.debug("Image extraction successful with unblob extraction suite")
        return True
    if binwalk_extract(raw_image_path, extract_dir_path, recursive_extraction=True):
        logging.debug("Image extraction successful with binwalk extraction suite")
        return True
    return False


def extract_image_file(image_path, extract_dir_path):
    image_path = os.path.abspath(image_path)
    extract_dir_path = os.path.abspath(extract_dir_path)
    fs_format = detect_image_format(image_path)
    logging.info(f"Attempt to extract image ({fs_format}): {image_path} to: {extract_dir_path}")

    if fs_format == "sparse":
        with tempfile.TemporaryDirectory(dir=extract_dir_path, prefix="fmd_simg_raw_") as temp_raw_dir:
            try:
                raw_image_path = run_simg2img_convert(image_path, temp_raw_dir)
                raw_format = detect_image_format(raw_image_path)
                logging.info(f"Converted sparse image once to {raw_image_path} (detected inner format: {raw_format})")
                if _extract_raw_image_by_format(raw_image_path, extract_dir_path, raw_format):
                    return
            except Exception as err:
                logging.warning(f"Sparse image conversion/extraction failed for {image_path}: {err}")
    else:
        if _extract_raw_image_by_format(image_path, extract_dir_path, fs_format):
            return

    raise RuntimeError(f"Could not extract data from image: {image_path} Maybe unknown format or mount error.")


def is_enough_extracted(file_path):
    logging.info(f"is_enough_extracted: {file_path}")
    FOLDER_NAMES = ["system", "vendor", "product"]
    result = True
    try:
        if not os.path.isdir(file_path):
            logging.debug(f"is_already_extracted: path is not a directory: {file_path}")
            result = False
        else:
            for folder in FOLDER_NAMES:
                if not result:
                    break
                folder_path = os.path.join(file_path, folder)
                if not os.path.isdir(folder_path):
                    logging.debug(f"is_already_extracted: missing folder: {folder_path}")
                    result = False
                    break

                # Check recursively if there is at least one regular file inside the folder
                has_file = False
                for root, dirs, files in os.walk(folder_path, followlinks=True):
                    if files:
                        has_file = True
                        break
                if not has_file:
                    logging.debug(f"is_already_extracted: folder exists but contains no files: {folder_path}")
                    result = False
                    break

        if result:
            logging.info(f"is_already_extracted: all required folders present and non-empty under {file_path}")
    except Exception as err:
        logging.warning(f"is_already_extracted error for {file_path}: {err}")
        result = False

    return result


def extract_list_of_files(file_path_list,
                          destination_dir,
                          delete_compressed_file,
                          unblob_depth=1):
    """
    Extract the compressed file to the destination directory.

    :param file_path_list: list(str) - paths to be processed.
    :param destination_dir: str - path to the folder where the data is extracted to.
    :param delete_compressed_file: bool - delete the compressed file after extraction.
    :param unblob_depth: int - depth of unblob extraction.

    :return: list(str) - list of paths to the extracted files.
    """
    extracted_files_path_list = []
    for file_path in file_path_list:
        if not os.path.exists(file_path):
            #logging.warning(f"File does not exist: {file_path}")
            continue
        if os.path.isfile(file_path):
            with EXTRACTION_SEMAPHORE:
                extracted_files_for_current_path = process_single_file_path(file_path,
                                                                            destination_dir,
                                                                            delete_compressed_file,
                                                                            unblob_depth)
                for extract_file_path in extracted_files_for_current_path:
                    if os.path.exists(extract_file_path):
                        extracted_files_path_list.append(extract_file_path)
    return extracted_files_path_list


def process_directory(current_path, queue, failed_extractions, processed_files):
    for filename in os.listdir(current_path):
        next_path = os.path.join(current_path, filename)
        if next_path not in failed_extractions and next_path not in processed_files:
            queue.append(next_path)


def dircmp_equal(dcmp):
    # Check for structural differences (missing files, uniquely named files, etc.)
    if dcmp.left_only or dcmp.right_only or dcmp.diff_files or dcmp.funny_files:
        return False

    # filecmp.dircmp considers files "same" based on shallow os.stat metadata.
    # We must explicitly do a deep comparison (shallow=False) on these files.
    for name in dcmp.same_files:
        file_left = os.path.join(dcmp.left, name)
        file_right = os.path.join(dcmp.right, name)
        if not filecmp.cmp(file_left, file_right, shallow=False):
            return False

    # Recursively check subdirectories
    for sub in dcmp.subdirs.values():
        if not dircmp_equal(sub):
            return False

    return True


def are_paths_identical(src, dst):
    try:
        # symlink equality: same exact link target string
        if os.path.islink(src) or os.path.islink(dst):
            return (os.path.islink(src) and
                    os.path.islink(dst) and
                    os.readlink(src) == os.readlink(dst))

        # individual file equality: deep byte-by-byte check
        if os.path.isfile(src) and os.path.isfile(dst):
            return filecmp.cmp(src, dst, shallow=False)

        # directory equality: deep structural and file content check
        if os.path.isdir(src) and os.path.isdir(dst):
            dcmp = filecmp.dircmp(src, dst)
            return dircmp_equal(dcmp)

    except Exception as err:
        logging.debug(f"are_paths_identical error: {err}")

    return False


def move_all_files_and_folders(src_dir, dest_dir):
    if not os.path.exists(dest_dir):
        os.makedirs(dest_dir)

    if not os.path.isdir(dest_dir) or not os.path.isdir(src_dir):
        raise ValueError(f"Destination and source must be a directory. Src: {src_dir}, Dest: {dest_dir}")

    for item in os.listdir(src_dir):
        src_item = os.path.join(src_dir, item)
        dest_item = os.path.join(dest_dir, item)
        logging.debug(f"Moving: {src_item} to {dest_item}")

        try:
            if os.path.lexists(dest_item):
                # 1. MERGE LOGIC: If both items are standard directories, merge them recursively
                if (os.path.isdir(src_item) and not os.path.islink(src_item) and
                        os.path.isdir(dest_item) and not os.path.islink(dest_item)):

                    logging.info(f"Merging directory {src_item} into {dest_item}")
                    move_all_files_and_folders(src_item, dest_item)

                    # Clean up the source directory if it's empty after the merge
                    try:
                        os.rmdir(src_item)
                    except OSError as e:
                        logging.warning(
                            f"Could not remove source dir {src_item} after merge (it may not be empty): {e}")

                    continue

                # 2. IDENTICAL FILE/LINK LOGIC: If they are the exact same, just delete the source
                if are_paths_identical(src_item, dest_item):
                    logging.debug(f"Identical item exists at destination; removing source: {src_item}")
                    if os.path.isdir(src_item) and not os.path.islink(src_item):
                        shutil.rmtree(src_item, ignore_errors=True)
                    else:
                        try:
                            os.remove(src_item)
                        except FileNotFoundError:
                            pass
                    continue

                # 3. COLLISION LOGIC: Different files/symlinks (or a file replacing a dir), rename source
                base_name, ext = os.path.splitext(item)
                counter = 1
                while os.path.lexists(dest_item):
                    new_item = f"{base_name}_{counter}{ext}"
                    dest_item = os.path.join(dest_dir, new_item)
                    counter += 1

                logging.info(f"Collision resolved: renaming target to {dest_item}")

            # Move the item (happens if it didn't exist at destination, or after renaming)
            shutil.move(src_item, dest_item)

        except Exception as err:
            logging.error(f"Failed to move {src_item} to {dest_item}: {err}")


def process_file(current_path,
                 destination_dir,
                 unblob_depth,
                 delete_compressed_file):
    filename = os.path.basename(current_path)
    file_extension = os.path.splitext(current_path.lower())[1].lower()
    is_success = False

    if file_extension is None or file_extension == "":
        logging.info(f"File extension is None for: {current_path}. Assuming zip file...")
        file_extension = ".zip"

    if file_extension in EXTRACT_FUNCTION_MAP_DICT.keys():
        for extraction_function in EXTRACT_FUNCTION_MAP_DICT[file_extension]:
            temp_extract_dir = tempfile.mkdtemp(dir=destination_dir,
                                                prefix=f"fmd_extract_{extraction_function.__name__}_")
            temp_extract_dir = os.path.abspath(temp_extract_dir)
            try:
                logging.info(f"Extracting with: {extraction_function.__name__} {current_path} {temp_extract_dir} ")
                is_success = extraction_function(current_path, temp_extract_dir)
                if is_success:
                    move_all_files_and_folders(temp_extract_dir, destination_dir)
                    break
            finally:
                shutil.rmtree(temp_extract_dir, ignore_errors=True)

    is_generic_extract_success = False
    if not is_success and any([filename.endswith(pattern) for pattern in SKIP_FILE_PATTERN_LIST]):
        temp_extract_dir = tempfile.mkdtemp(dir=destination_dir, prefix="fmd_extract_unblob_")
        temp_extract_dir = os.path.abspath(temp_extract_dir)
        for name, generic_extraction_function in GENERIC_EXTRACT_FUNC_DICT.items():
            if name == "binwalk":
                logging.info(f"Extracting with binwalk: {current_path} {temp_extract_dir} ")
                args = {"compressed_file_path": current_path,
                        "destination_dir": temp_extract_dir,
                        "recursive_extraction": False}
            else:
                logging.info(f"Extracting with unblob: {current_path} {temp_extract_dir} ")
                args = {"compressed_file_path": current_path,
                        "destination_dir": temp_extract_dir,
                        "depth": unblob_depth}
            is_generic_extract_success = generic_extraction_function(**args)
            if is_generic_extract_success:
                move_all_files_and_folders(temp_extract_dir, destination_dir)
                shutil.rmtree(temp_extract_dir, ignore_errors=True)
                break

    if delete_compressed_file and (is_success or is_generic_extract_success):
        logging.info(f"Success extracting. Deleting compressed file: {current_path}")
        delete_file_safely(current_path)
    elif is_success or is_generic_extract_success:
        logging.info(f"Extraction successful for: {current_path}")
    else:
        logging.warning(f"Expand Archive: Extraction failed for: {current_path}")
        if not current_path.endswith(".failed"):
            new_file_location = current_path + ".failed"
            shutil.move(current_path, new_file_location)
        else:
            logging.warning(f"File already marked as failed, likely some config error in "
                            f"the extensions allowed to extract: {current_path}")


def process_single_file_path(file_path,
                             destination_dir,
                             delete_compressed_file,
                             unblob_depth=1):
    file_path = os.path.abspath(file_path)
    destination_dir = os.path.abspath(destination_dir)
    logging.info(f"Extracting: {file_path}, destination: {destination_dir}, delete: {delete_compressed_file}")
    process_file(file_path, destination_dir, unblob_depth, delete_compressed_file)
    logging.info(f"Extraction finished for: {file_path}")

    extracted_file_list = get_file_list(destination_dir)
    logging.info(f"Extracted files: {len(extracted_file_list)}")
    return extracted_file_list

