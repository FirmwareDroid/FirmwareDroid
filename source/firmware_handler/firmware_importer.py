# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
import re
import stat
import tempfile
import threading
import logging
import os
import shutil
from queue import Empty
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashing.fuzzy_hash_creator import add_fuzzy_hashes
from model import AndroidFirmware, FirmwareFile, AndroidApp, BuildPropFile
from threading import Thread
from firmware_handler.image_importer import find_image_firmware_file
from context.context_creator import create_db_context, create_log_context
from firmware_handler.firmware_file_indexer import create_firmware_file_list, add_firmware_file_references
from firmware_handler.const_regex_patterns import BUILD_PROP_PATTERN_LIST, EXT_IMAGE_PATTERNS_DICT
from android_app_importer.android_app_import import store_android_apps_from_firmware
from firmware_handler.build_prop_parser import BuildPropParser
from hashing.standard_hash_generator import create_checksums_from_file, md5_from_file, sha1_from_file, sha256_from_file
from extractor.expand_archives import extract_first_layer, extract_second_layer, extract_third_layer
from extractor.sparsechunk_merger import (SparseChunkError, group_sparsechunks, merge_sparsechunks,
                                          parse_sparsechunk_name, sparsechunk_group_key)
from model.FirmwareImporterSetting import get_firmware_importer_setting
from model.StoreSetting import get_active_store_by_index
from utils.file_utils.file_util import get_filenames
from firmware_handler.firmware_version_detect import detect_by_build_prop
from processing.standalone_python_worker import create_multi_threading_queue
from bson import ObjectId
from firmware_handler.firmware_os_detect import detect_vendor_by_build_prop
from typing import List

ALLOWED_ARCHIVE_FILE_EXTENSIONS = [".zip", ".tar", ".gz", ".bz2", ".md5", ".lz4", ".tgz", ".rar", ".7z", "lzma", ".xz",
                                   ".ozip"]
NAME_PARTITION_EXPORT_FOLDER = "firmware_extract"
NAME_INTERMEDIATE_EXPORT_FOLDER = "intermediate_extractions"
lock = threading.Lock()



@create_db_context
@create_log_context
def start_firmware_mass_import(create_fuzzy_hashes, storage_index=0, keep_files_on_disk=True, scan_modules=None):
    """
    Imports all .zip files from the import folder.

    :param keep_files_on_disk: boolean indicating whether to keep all files on disk or just index the files
    :param storage_index: int - the index of the StoreSetting to use.
    :param create_fuzzy_hashes: bool - true if fuzzy hash index should be created.
    :param scan_modules: list of scanner module names to automatically run after import.

    :return: list of string with the status (errors/success) of every file.
    """
    logging.info(f"Firmware extractor starting...Storage index: {storage_index}")
    store_setting = get_active_store_by_index(storage_index)
    import_firmware_from_store(store_setting, create_fuzzy_hashes, keep_files_on_disk, scan_modules)


def import_firmware_from_store(store_setting, create_fuzzy_hashes, keep_files_on_disk, scan_modules=None):
    store_path, firmware_archives_queue, num_threads = pre_process_firmware_import(store_setting)
    start_import_threads(num_threads, firmware_archives_queue, create_fuzzy_hashes, store_path, keep_files_on_disk, scan_modules)


def pre_process_firmware_import(store_setting):
    store_path = store_setting.store_options_dict[store_setting.uuid]["paths"]
    firmware_archives_queue, file_count = create_file_import_queue(store_path)
    if file_count <= 10:
        num_threads = file_count
    else:
        firmware_importer_settings = get_firmware_importer_setting()
        num_threads = firmware_importer_settings.number_of_importer_threads
    return store_path, firmware_archives_queue, num_threads


def start_import_threads(num_threads, firmware_archives_queue, create_fuzzy_hashes, store_path, keep_files_on_disk, scan_modules=None):
    for i in range(num_threads):
        logging.debug(f"Start importer thread {i} of {num_threads}")
        worker = Thread(target=prepare_firmware_import, args=(firmware_archives_queue, create_fuzzy_hashes, store_path, keep_files_on_disk, scan_modules))
        worker.daemon = True
        worker.start()
    firmware_archives_queue.join()


def create_file_import_queue(store_path):
    """
    Create a queue of firmware files from the import folder.

    :return: multi threading queue object containing the paths to the firmware archives to import.
    """
    firmware_import_folder_path = store_path["FIRMWARE_FOLDER_IMPORT"]
    filename_list = get_filenames(firmware_import_folder_path)
    filename_list = list(filter(lambda x: any(x.endswith(ext) for ext in ALLOWED_ARCHIVE_FILE_EXTENSIONS),
                                filename_list))
    logging.info(f"{len(filename_list)} files to import from {firmware_import_folder_path}:"
                 f"\n{';'.join(map(str, filename_list))}")
    if len(filename_list) == 0:
        logging.error(f"No files to import ({len(filename_list)} files in {firmware_import_folder_path}")
        raise ValueError("No files in import folder")
    file_queue = create_multi_threading_queue(filename_list)
    logging.info(
        f"Approximate number of files to import ({len(filename_list)} {file_queue.qsize()}) "
        f"from {firmware_import_folder_path}")
    return file_queue, len(filename_list)


def allow_import(firmware_file_path, md5):
    """
    Checks if the pre-conditions for an import are met.

    :return: (boolean, str) - True if pre-conditions are met. In case of false a string with the reason is returned.
    """
    reason = ""
    is_allowed = True
    _, file_extension = os.path.splitext(firmware_file_path)

    if file_extension not in ALLOWED_ARCHIVE_FILE_EXTENSIONS:
        is_allowed = False
        reason = "File extension of root archive is not supported."

    if AndroidFirmware.objects(md5=md5) or (AndroidFirmware.objects(md5=md5) is None):
        is_allowed = False
        reason = f"Skipped file - Already in database. MD5: {md5}"

    return is_allowed, reason


@create_db_context
def prepare_firmware_import(firmware_file_queue, create_fuzzy_hashes, store_path, keep_files_on_disk, scan_modules=None):
    """
    A multithreaded import script that extracts meta information of a firmware file from the system.img.
    Stores a firmware into the database if it is not already stored.

    :param store_path: dict(str, str) - paths of the store setting.
    :param create_fuzzy_hashes: bool - true if fuzzy hash index should be created.
    :param firmware_file_queue: The queue of files to import.

    :return: A dict of the errors and success messages for every file.

    """
    while True:
        try:
            filename = firmware_file_queue.get(block=False, timeout=300)
        except Empty:
            logging.info("No more files to import. Exiting.")
            break

        logging.info(f"Attempt to import: {str(filename)}")
        try:
            firmware_file_path = os.path.join(store_path["FIRMWARE_FOLDER_IMPORT"], filename)
            md5 = md5_from_file(firmware_file_path)
            is_allowed, reason = allow_import(firmware_file_path, md5)
            if is_allowed:
                import_firmware(filename, md5, firmware_file_path, create_fuzzy_hashes, store_path, keep_files_on_disk, scan_modules)
            else:
                shutil.move(str(firmware_file_path), store_path["FIRMWARE_FOLDER_IMPORT_FAILED"])
                raise ValueError(reason)
        except Exception as err:
            logging.error(str(err))
        firmware_file_queue.task_done()


def open_firmware(firmware_archive_file_path, temp_extract_dir, save=True):
    """
    Extracts a firmware to the given folder.

    :param firmware_archive_file_path: str - path to the firmware to extract.
    :param temp_extract_dir: str - destination folder to extract the firmware to.
    :param save: bool - whether to persist created FirmwareFile documents immediately.

    :return: list(class:FirmwareFile)

    """
    extract_first_layer(firmware_archive_file_path, temp_extract_dir)
    archive_firmware_file_list = get_firmware_archive_content(temp_extract_dir, save=save)
    return archive_firmware_file_list


def create_partition_file_index(partition_name,
                                file_pattern_list,
                                archive_firmware_file_list,
                                temp_extract_dir,
                                partition_temp_dir,
                                save=True,
                                check_already_extracted=True):
    """
    Gets a list of all files found in a specific partition.

    :param partition_name: str - name of the partition.
    :param file_pattern_list: list(str) - a list of known name patterns for partitions.
    :param archive_firmware_file_list: list(class:'FirmwareFile') - a list of the root elements found in the
    firmware archive.
    :param temp_extract_dir: str - path to the extraction directory.
    :param partition_temp_dir: str - path where the partition is read from.
    :param save: bool - whether to persist created FirmwareFile documents immediately.
    :param check_already_extracted: bool - whether to probe for pre-extracted partition folders.

    :return: list(class:'FirmwareFile') - with all found firmware files within a particular partition.
    """
    partition_firmware_file_list, is_successful = create_partition_firmware_files(
        archive_firmware_file_list=archive_firmware_file_list,
        extracted_archive_dir_path=temp_extract_dir,
        file_pattern_list=file_pattern_list,
        partition_name=partition_name,
        temp_dir_path=partition_temp_dir,
        save=save,
        check_already_extracted=check_already_extracted,
    )
    return partition_firmware_file_list, is_successful


def _move_dir_fast(src_dir, dst_dir):
    """
    Moves src_dir to dst_dir using shutil.move (O(1) rename on same filesystem),
    falling back to copytree if needed.
    """
    os.makedirs(os.path.dirname(dst_dir), exist_ok=True)
    if os.path.exists(dst_dir):
        shutil.rmtree(dst_dir, ignore_errors=True)
    try:
        shutil.move(src_dir, dst_dir)
        os.makedirs(src_dir, exist_ok=True)
    except Exception:
        shutil.copytree(
            src_dir,
            dst_dir,
            dirs_exist_ok=True,
            symlinks=True,
            ignore_dangling_symlinks=True,
        )


def _process_single_partition(partition_name,
                              file_pattern_list,
                              temp_extract_dir,
                              archive_firmware_file_list,
                              create_fuzzy_hashes,
                              md5,
                              store_paths,
                              keep_files_on_disk,
                              check_already_extracted):
    firmware_app_list = []
    build_prop_list = []
    partition_firmware_file_list = []
    is_successful = False

    with tempfile.TemporaryDirectory(dir=store_paths["FIRMWARE_FOLDER_CACHE"],
                                     suffix=f"fmd_extract_root_{partition_name}") as partition_temp_dir:
        partition_firmware_file_list, is_successful = create_partition_file_index(
            partition_name=partition_name,
            file_pattern_list=file_pattern_list,
            archive_firmware_file_list=archive_firmware_file_list,
            temp_extract_dir=temp_extract_dir,
            partition_temp_dir=partition_temp_dir,
            save=False,
            check_already_extracted=check_already_extracted,
        )
        if is_successful and partition_name != "super":
            if len(partition_firmware_file_list) > 0:
                firmware_app_store = os.path.join(store_paths["FIRMWARE_FOLDER_APP_EXTRACT"],
                                                  md5,
                                                  partition_name)
                firmware_app_list = store_android_apps_from_firmware(partition_temp_dir,
                                                                     firmware_app_store,
                                                                     partition_firmware_file_list,
                                                                     partition_name)
                build_prop_list = extract_build_prop(partition_firmware_file_list, partition_temp_dir)
                try:
                    from firmware_security.pipeline import analyze_partition_directory
                    partition_security_results = analyze_partition_directory(partition_name, partition_temp_dir)
                except Exception as sec_err:
                    logging.warning(f"Partition security analysis failed for {partition_name}: {sec_err}")
                    partition_security_results = {}
            else:
                partition_security_results = {}
            if create_fuzzy_hashes:
                add_fuzzy_hashes(partition_firmware_file_list)

            if keep_files_on_disk:
                partition_store_path = os.path.join(store_paths["FIRMWARE_FOLDER_FILE_EXTRACT"],
                                                    NAME_PARTITION_EXPORT_FOLDER,
                                                    md5,
                                                    partition_name)
                try:
                    _move_dir_fast(partition_temp_dir, partition_store_path)
                    logging.info(f"Partition stored at {partition_store_path}: {partition_name}")
                    for fw_file in partition_firmware_file_list:
                        fw_file.is_on_disk = True
                        fw_file.absolute_store_path = os.path.join(
                            partition_store_path,
                            fw_file.relative_path.lstrip("/")
                        )
                except Exception as e:
                    logging.error(f"Partition storing error for {partition_store_path} - {partition_name} with error: {e}")
        else:
            partition_security_results = {}

    partition_info = {
        "is_import_success": is_successful,
        "firmware_file_count": len(partition_firmware_file_list),
        "android_app_count": len(firmware_app_list),
        "build_prop_count": len(build_prop_list),
    }
    return (partition_name, is_successful, partition_firmware_file_list,
            firmware_app_list, build_prop_list, partition_info, partition_security_results)


def index_partitions(temp_extract_dir, files_dict, create_fuzzy_hashes, md5, store_paths, keep_files_on_disk):
    """
    Creates for every readable partition an index of all files. Special files (apk, build_properties, etc.)
    are indexed in separated lists for further processing. Unpacks 'super' first, then processes
    independent partitions in parallel.

    :param keep_files_on_disk: If true, extracted partition files will be stored in the FIRMWARE_FOLDER_FILE_EXTRACT.
    :param store_paths: dict(str, str) - paths of the store setting.
    :param temp_extract_dir: str - path to the directory where the files have been extracted.
    :param files_dict: dict - containing the different file lists.
    :param create_fuzzy_hashes: boolean - create fuzzy hashes index.
    :param md5: str - md5 hash of the firmware

    :return: dict - extensions of the original dict with all newly found files.
    """
    partition_info_dict = {}
    has_pre_extracted = is_already_extracted(temp_extract_dir, None) is not None

    if "super" in EXT_IMAGE_PATTERNS_DICT:
        (_, is_successful, super_files, _, _, super_info, _) = _process_single_partition(
            "super",
            EXT_IMAGE_PATTERNS_DICT["super"],
            temp_extract_dir,
            files_dict["archive_firmware_file_list"],
            create_fuzzy_hashes,
            md5,
            store_paths,
            keep_files_on_disk,
            has_pre_extracted,
        )
        partition_info_dict["super"] = super_info
        if is_successful:
            files_dict["archive_firmware_file_list"].extend(super_files)

    remaining_partitions = [
        (name, patterns)
        for name, patterns in EXT_IMAGE_PATTERNS_DICT.items()
        if name != "super"
    ]
    archive_snapshot = list(files_dict["archive_firmware_file_list"])
    max_workers = min(4, len(remaining_partitions)) or 1

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(
                _process_single_partition,
                partition_name,
                file_pattern_list,
                temp_extract_dir,
                archive_snapshot,
                create_fuzzy_hashes,
                md5,
                store_paths,
                keep_files_on_disk,
                has_pre_extracted,
            ): partition_name
            for partition_name, file_pattern_list in remaining_partitions
        }
        for future in as_completed(futures):
            p_name = futures[future]
            try:
                (_, is_successful, p_files, p_apps, p_props, p_info, p_sec_results) = future.result()
                partition_info_dict[p_name] = p_info
                if is_successful:
                    files_dict["firmware_file_list"].extend(p_files)
                    files_dict["firmware_app_list"].extend(p_apps)
                    files_dict["build_prop_file_list"].extend(p_props)
                    if p_sec_results:
                        files_dict.setdefault("partition_security_results", []).append(p_sec_results)
            except Exception as err:
                logging.error(f"Partition processing failed for {p_name}: {err}")
                partition_info_dict[p_name] = {
                    "is_import_success": False,
                    "firmware_file_count": 0,
                    "android_app_count": 0,
                    "build_prop_count": 0,
                }

    return files_dict, partition_info_dict


def create_firmware_store_path(store_path, version_detected, md5):
    firmware_archive_store_path = Path(os.path.join(str(store_path["FIRMWARE_FOLDER_STORE"]),
                                                    version_detected,
                                                    md5))
    try:
        if not firmware_archive_store_path.exists():
            firmware_archive_store_path.mkdir(parents=True, exist_ok=True)
        if not os.path.exists(firmware_archive_store_path):
            os.makedirs(firmware_archive_store_path)
    except OSError as e:
        logging.error(f"Error creating firmware store path: {e}")
        raise
    return firmware_archive_store_path


def store_firmware_archive(firmware_archive_file_path, md5, version_detected, store_path):
    """
    Renames and moves the firmware archive to the permanent storage.

    :param store_path: dict(str, str) - paths of the store setting.
    :param firmware_archive_file_path: str - path to the firmware archive.
    :param md5: str - md5 hash of the firmware archive.
    :param version_detected: str - version of the firmware if known.

    :return: str, str - name of the firmware within the permanent storage and path to the storage.
    """
    firmware_archive_store_path = create_firmware_store_path(store_path, version_detected, md5)
    if not os.path.exists(firmware_archive_store_path):
        raise FileNotFoundError(f"Path {firmware_archive_store_path} does not exist.")

    store_filename = md5
    try:
        logging.info(f"Storing firmware archive {firmware_archive_file_path} to {firmware_archive_store_path}")
        firmware_store_path = Path(os.path.join(firmware_archive_store_path.absolute().as_posix(), store_filename))
        copy_and_remove_source(firmware_archive_file_path, firmware_store_path.absolute().as_posix())
    except Exception as e:
        logging.error(f"Error storing firmware archive: {e}")
        raise

    return store_filename, firmware_store_path.absolute().as_posix()


def check_if_successful_import(partition_info_dict):
    """
    Checks if one partition was successfully imported.
    :param partition_info_dict:
    :return: bool - true if at least one partition was successfully imported.
    """
    for partition_name, partition_info in partition_info_dict.items():
        if partition_info["is_import_success"]:
            return True
    return False


def ensure_file_readable(file_path):
    try:
        if not os.access(file_path, os.R_OK):
            os.chmod(file_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    except PermissionError as e:
        logging.error(f"Failed to change permissions for {file_path}: {e}")
        raise e


def copy_and_remove_source(src, dst):
    try:
        shutil.copy(src, dst, follow_symlinks=False)

        if os.path.exists(dst) and os.path.getsize(src) == os.path.getsize(dst):
            os.remove(src)
            logging.info(f"File copied successfully to {dst} and source file '{src}' removed.")
        else:
            logging.info(f"File copy failed or size mismatch: '{src}' to '{dst}'")
    except Exception as e:
        logging.error(f"An error occurred coping the file {src} to {dst}: {e}")


def import_firmware(original_filename,
                    md5,
                    firmware_archive_file_path,
                    create_fuzzy_hashes,
                    store_paths,
                    keep_files_on_disk,
                    scan_modules=None):
    """
    Attempts to store a firmware archive into the database.

    :param keep_files_on_disk: If true, keeps file on disk and does not remove the files after indexing.
    :param store_paths: dict(str, str) - paths of the store setting.
    :param create_fuzzy_hashes: boolean - create a fuzzy hash index for all files in the firmware.
    :param original_filename: str - name of the file to import.
    :param md5: md5 - checksum of the file to check.
    :param firmware_archive_file_path: str - path of the firmware archive.

    """
    with tempfile.TemporaryDirectory(dir=store_paths["FIRMWARE_FOLDER_CACHE"],
                                     suffix="_extract") as temp_extract_dir:
        temp_extract_dir = os.path.abspath(temp_extract_dir)
        files_dict = {
            "firmware_app_list": [],
            "build_prop_file_list": [],
            "firmware_file_list": [],
            "archive_firmware_file_list": []
        }
        firmware_extract_path = os.path.join(store_paths["FIRMWARE_FOLDER_FILE_EXTRACT"],
                                             NAME_PARTITION_EXPORT_FOLDER,
                                             md5)
        if os.path.exists(firmware_extract_path):
            try:
                shutil.rmtree(firmware_extract_path)
            except Exception as e:
                logging.error(f"Failed to remove {firmware_extract_path}: {e}")
        try:
            _, sha1, sha256 = create_checksums_from_file(firmware_archive_file_path)
            ensure_file_readable(firmware_archive_file_path)
            try:
                file_size = os.stat(firmware_archive_file_path).st_size
            except PermissionError as e:
                file_size = -1
                logging.warning(f"Failed to get file size for {firmware_archive_file_path}: {e}")

            archive_firmware_file_list = open_firmware(firmware_archive_file_path, temp_extract_dir, save=False)
            files_dict["archive_firmware_file_list"].extend(archive_firmware_file_list)
            files_dict["firmware_file_list"].extend(archive_firmware_file_list)

            temp_extract_dir = os.path.abspath(temp_extract_dir)
            files_dict, partition_info_dict = index_partitions(temp_extract_dir,
                                                               files_dict,
                                                               create_fuzzy_hashes,
                                                               md5,
                                                               store_paths,
                                                               keep_files_on_disk)

            version_detected = detect_by_build_prop(files_dict["build_prop_file_list"])
            os_vendor = detect_vendor_by_build_prop(files_dict["build_prop_file_list"])

            if not check_if_successful_import(partition_info_dict):
                raise ValueError("No partition was successfully imported.")

            if keep_files_on_disk:
                try:
                    intermediate_extraction_path = os.path.join(firmware_extract_path, NAME_INTERMEDIATE_EXPORT_FOLDER)
                    logging.info(f"Storing extracted firmware files to {intermediate_extraction_path}")
                    _move_dir_fast(temp_extract_dir, intermediate_extraction_path)
                    for fw_file in files_dict.get("archive_firmware_file_list", []):
                        fw_file.is_on_disk = True
                        fw_file.absolute_store_path = os.path.join(
                            intermediate_extraction_path,
                            fw_file.relative_path.lstrip("/")
                        )
                except Exception as e:
                    logging.error(f"Failed to store extracted firmware files to {intermediate_extraction_path}. Error: {e}")

            store_filename, firmware_store_path = store_firmware_archive(firmware_archive_file_path,
                                                                         md5,
                                                                         version_detected,
                                                                         store_paths)
            firmware_obj = store_firmware_object(store_filename=store_filename,
                                  original_filename=original_filename,
                                  firmware_store_path=firmware_store_path,
                                  md5=md5,
                                  sha256=sha256,
                                  sha1=sha1,
                                  android_app_list=files_dict["firmware_app_list"],
                                  file_size=file_size,
                                  build_prop_file_id_list=files_dict["build_prop_file_list"],
                                  version_detected=version_detected,
                                  os_vendor=os_vendor,
                                  firmware_file_list=files_dict["firmware_file_list"],
                                  has_fuzzy_hash_index=create_fuzzy_hashes,
                                  partition_info_dict=partition_info_dict)
            try:
                from firmware_security.pipeline import finalize_import_security_reports
                finalize_import_security_reports(firmware_obj, temp_extract_dir, files_dict, save=True)
            except Exception as sec_err:
                logging.exception(f"Firmware security posture analysis failed for {original_filename}: {sec_err}")
            logging.info(f"Firmware import success for file: {original_filename}")

            if scan_modules and files_dict.get("firmware_app_list"):
                try:
                    enqueue_post_import_scans(files_dict["firmware_app_list"], scan_modules)
                except Exception as scan_err:
                    logging.exception(f"Failed to enqueue post-import scans for {original_filename}: {scan_err}")

        except Exception as error:
            logging.exception(f"Firmware Import failed: {original_filename} error: {str(error)}")

            try:
                if files_dict["firmware_file_list"] and len(files_dict["firmware_file_list"]) > 0:
                    firmware_file_id_object_list = [
                        ObjectId(firmware_file.id)
                        for firmware_file in files_dict["firmware_file_list"]
                        if firmware_file.id and not getattr(firmware_file, "_created", True)
                    ]
                    if firmware_file_id_object_list:
                        FirmwareFile.objects(pk__in=firmware_file_id_object_list).delete()
                        logging.info("Cleanup: Removed firmware-files from DB")

                if files_dict["firmware_app_list"] and len(files_dict["firmware_app_list"]) > 0:
                    android_app_id_object_list = []
                    for android_app in files_dict["firmware_app_list"]:
                        android_app_id_object_list.append(ObjectId(android_app.id))
                    AndroidApp.objects(pk__in=android_app_id_object_list).delete()
                    logging.info("Cleanup: Removed android apps from DB")
            except Exception as e:
                logging.error(f"Cleanup: Failed to remove firmware files and android apps from DB: {e}")
            finally:
                dst_file_path = os.path.join(store_paths["FIRMWARE_FOLDER_IMPORT_FAILED"], original_filename)
                if os.path.exists(dst_file_path):
                    md5_target = md5_from_file(dst_file_path)
                    md5_source = md5_from_file(firmware_archive_file_path)
                    if md5_target != md5_source:
                        logging.warning(f"File with same name already exists in failed folder but has different content. "
                                        f"Source MD5: {md5_source} Target MD5: {md5_target}. "
                                        f"Renaming file to avoid overwrite.")
                        dst_file_path = os.path.join(store_paths["FIRMWARE_FOLDER_IMPORT_FAILED"], md5_source)
                shutil.move(firmware_archive_file_path, str(dst_file_path))
                logging.info(f"Cleanup: Firmware file moved to failed folder: {original_filename}")


def get_firmware_archive_content(cache_temp_file_dir_path, save=True):
    """
    Creates an index of the files within the firmware.

    :param cache_temp_file_dir_path: str - dir path in which the extracted files are.
    :param save: bool - whether to persist created FirmwareFile documents immediately.

    :return: list class:'FirmwareFile'
    """
    firmware_files = []
    top_level_firmware_files = create_firmware_file_list(cache_temp_file_dir_path, "/", save=save)
    firmware_files.extend(top_level_firmware_files)
    return firmware_files


def is_already_extracted(root_path, partition_name=None):
    """Determine whether firmware was already extracted.

    Search is limited to `root_path` and its subdirectories up to a maximum depth of 3.

    If `partition_name` is provided, the function searches for a directory (within the
    allowed depth) that contains all required folders (FOLDER_NAMES) and also contains
    the requested partition folder. If found, returns the absolute path to that
    partition (os.path.join(candidate_dir, partition_name)). The partition folder
    must contain at least MIN_PARTITION_SIZE_BYTES bytes (default 500 MB).

    If `partition_name` is None, the function searches for any directory within the
    allowed depth that contains all required folders and each of those folders has at
    least one file; if found it returns that directory's absolute path.

    Returns:
        str | None: path to partition or matching directory if satisfied, otherwise None.
    """
    FOLDER_NAMES = ["system"]
    MIN_PARTITION_SIZE_BYTES = 500 * 1024 * 1024  # 500 MB
    result = None
    try:
        if not os.path.isdir(root_path):
            logging.debug(f"is_already_extracted: path is not a directory: {root_path}")
            result = None
            return result

        # base depth for limiting search (count of separators)
        base_depth = root_path.rstrip(os.sep).count(os.sep)
        max_rel_depth = 3

        for dirpath, dirnames, filenames in os.walk(root_path, followlinks=True):
            # compute relative depth from root_path
            rel_depth = dirpath.rstrip(os.sep).count(os.sep) - base_depth
            # prune deeper traversal for performance
            if rel_depth > max_rel_depth:
                dirnames[:] = []
                continue

            # candidate directory to check is dirpath
            candidate = dirpath
            candidate_ok = True

            for folder in FOLDER_NAMES:
                folder_path = os.path.join(candidate, folder)
                if not os.path.isdir(folder_path):
                    candidate_ok = False
                    break
                # ensure the folder contains at least one file (non-empty)
                has_file = False
                for _r, _d, files in os.walk(folder_path, followlinks=True):
                    if files:
                        has_file = True
                        break
                if not has_file:
                    candidate_ok = False
                    break

            if not candidate_ok:
                continue

            # candidate contains required folders and they are non-empty
            if partition_name:
                partition_path = os.path.join(candidate, partition_name)
                if not os.path.isdir(partition_path):
                    logging.debug(f"is_already_extracted: candidate missing partition {partition_path}")
                    continue

                # compute total size of partition_path (skip counting directories themselves)
                total_size = 0
                try:
                    for root_dir, _, files in os.walk(partition_path, followlinks=True):
                        for fname in files:
                            fpath = os.path.join(root_dir, fname)
                            try:
                                # skip broken symlinks
                                if os.path.islink(fpath) and not os.path.exists(os.readlink(fpath)):
                                    continue
                                # use lstat to avoid following symlinks twice
                                stat_info = os.lstat(fpath)
                                # if it's a symlink, get size of link itself; prefer to include target size if exists
                                if os.path.islink(fpath):
                                    # try to add target size if it exists
                                    try:
                                        target = os.path.realpath(fpath)
                                        if os.path.exists(target) and os.path.isfile(target):
                                            total_size += os.path.getsize(target)
                                            continue
                                    except Exception:
                                        pass
                                    # fallback: add link size
                                    total_size += stat_info.st_size
                                else:
                                    total_size += stat_info.st_size
                            except FileNotFoundError:
                                # file disappeared between listing and stat
                                continue
                            except Exception as e:
                                logging.debug(f"is_already_extracted: error sizing file {fpath}: {e}")
                                continue
                except Exception as e:
                    logging.debug(f"is_already_extracted: failed to compute size for {partition_path}: {e}")
                    continue

                if total_size < MIN_PARTITION_SIZE_BYTES:
                    logging.debug(f"is_already_extracted: partition {partition_path} too small ({total_size} bytes)")
                    continue

                result = os.path.abspath(partition_path)
                logging.info(f"is_already_extracted: found extracted partition at {result} (size={total_size} bytes)")
                break
            else:
                # return the candidate directory that satisfies the folder requirements
                result = os.path.abspath(candidate)
                logging.info(f"is_already_extracted: all required folders present and non-empty under {candidate}")
                break

    except Exception as err:
        logging.warning(f"is_already_extracted error for {root_path}: {err}")
        result = None

    return result

def create_partition_firmware_files(archive_firmware_file_list,
                                    extracted_archive_dir_path,
                                    file_pattern_list,
                                    partition_name,
                                    temp_dir_path,
                                    save=True,
                                    check_already_extracted=True):
    """
    Index all ext files of the given firmware. Creates a list of class:'FirmwareFile' from an accessible partition.

    :param file_pattern_list: list(str) - list of regex patterns to detect an image file by name.
    :param temp_dir_path: str - path to the directory in which the image files will be loaded temporarily.
    :param partition_name: str - unique identifier of the partition.
    :param extracted_archive_dir_path: str - path of the root folder where the firmware archive was extracted to.
    :param archive_firmware_file_list: list(class:'FirmwareFile') - list of top level firmware files from the archive.
    :param save: bool - whether to persist created FirmwareFile documents immediately.
    :param check_already_extracted: bool - whether to probe for pre-extracted partition folders.
    :raises: RuntimeError - in case the system partition cannot be accessed.

    :return: list(class:'FirmwareFile') - list of files found in the image. In case the image could not be processed the
    method returns an empty list.
    """
    is_successful = False
    partition_firmware_files = []
    try:
        partition_folder = (
            is_already_extracted(extracted_archive_dir_path, partition_name)
            if check_already_extracted
            else None
        )
        if (partition_folder
                and os.path.exists(partition_folder)
                and os.path.isdir(partition_folder)
                and any(os.scandir(partition_folder))):
            logging.info(f"Partition {partition_name} already extracted at {partition_folder}. Skipping extraction.")
            shutil.copytree(partition_folder,
                            temp_dir_path,
                            dirs_exist_ok=True,
                            symlinks=True,
                            ignore_dangling_symlinks=True)
            firmware_file_list = create_firmware_file_list(temp_dir_path, partition_name, save=save)
            partition_firmware_files.extend(firmware_file_list)
            is_successful = True
        else:
            potential_image_files = find_image_firmware_file(archive_firmware_file_list, file_pattern_list, partition_name)
            image_paths, sparsechunk_groups = _split_sparsechunk_images(potential_image_files,
                                                                        archive_firmware_file_list)
            for image_path in image_paths:
                if _extract_partition_image(image_path, temp_dir_path, extracted_archive_dir_path, partition_name,
                                            save, partition_firmware_files):
                    is_successful = True
            for chunk_paths in sparsechunk_groups.values():
                # Each chunk covers only part of the image: merge the whole set, never extract chunks alone.
                with tempfile.TemporaryDirectory(dir=extracted_archive_dir_path,
                                                 prefix="fmd_sparsechunk_") as merge_dir:
                    image_name = parse_sparsechunk_name(os.path.basename(chunk_paths[0]))[0]
                    try:
                        merged_image_path = merge_sparsechunks(chunk_paths, os.path.join(merge_dir, image_name))
                    except SparseChunkError as err:
                        logging.error(f"Partition {partition_name}: cannot merge sparse chunks: {err}")
                        continue
                    if _extract_partition_image(merged_image_path, temp_dir_path, extracted_archive_dir_path,
                                                partition_name, save, partition_firmware_files):
                        is_successful = True
    except (RuntimeError, ValueError) as err:
        logging.warning(err)
    return partition_firmware_files, is_successful


def _split_sparsechunk_images(potential_image_files, archive_firmware_file_list):
    """
    Separate ordinary image files from split sparse images (``<name>.img_sparsechunk.<n>``).

    A chunk matched by a partition pattern stands for its whole set; the other chunks of the set
    are taken from the archive file list, so a set is never extracted incompletely by accident.

    :param potential_image_files: list(class:'FirmwareFile') - images matched for a partition.
    :param archive_firmware_file_list: list(class:'FirmwareFile') - all top-level archive files.
    :return: (list(str), dict(str, list(str))) - plain image paths, and chunk paths per split image.
    """
    archive_chunk_groups = group_sparsechunks(
        firmware_file.absolute_store_path
        for firmware_file in archive_firmware_file_list
        if not firmware_file.is_directory
    )
    image_paths = []
    sparsechunk_groups = {}
    for image_firmware_file in potential_image_files:
        image_path = image_firmware_file.absolute_store_path
        group_key = sparsechunk_group_key(image_path)
        if group_key is None:
            image_paths.append(image_path)
        elif group_key not in sparsechunk_groups:
            sparsechunk_groups[group_key] = archive_chunk_groups.get(group_key, [image_path])
    return image_paths, sparsechunk_groups


def _extract_partition_image(image_path, temp_dir_path, extracted_archive_dir_path, partition_name, save,
                             partition_firmware_files):
    """
    Extract one partition image (second and third layer) and append the indexed files.

    :param partition_firmware_files: list(class:'FirmwareFile') - extended in place.
    :return: bool - True if the image yielded at least one file.
    """
    try:
        logging.info(f"Extracting partition {partition_name} from {image_path}")
        firmware_file_list = extract_second_layer(image_path,
                                                  temp_dir_path,
                                                  extracted_archive_dir_path,
                                                  partition_name,
                                                  save=save)
        third_layer_firmware_file_list = extract_third_layer(firmware_file_list,
                                                             temp_dir_path,
                                                             extracted_archive_dir_path,
                                                             partition_name,
                                                             save=save)
        partition_firmware_files.extend(firmware_file_list)
        partition_firmware_files.extend(third_layer_firmware_file_list)
        logging.info(f"Found {len(firmware_file_list)} files in {image_path}")
        return len(firmware_file_list) > 0
    except (RuntimeError, ValueError) as err:
        logging.warning(err)
        return False


def store_firmware_object(store_filename, original_filename, firmware_store_path, md5, sha256, sha1, android_app_list,
                          file_size, build_prop_file_id_list, version_detected, os_vendor, firmware_file_list,
                          has_fuzzy_hash_index, partition_info_dict):
    """
    Creates class:'AndroidFirmware' object and saves it to the database. Creates references to other documents.

    :param partition_info_dict: dict(str, dict(str, str)) - status of the partition import.
    :param has_fuzzy_hash_index: bool - true if fuzzy hash index was created. False if fuzzy hash index was not created.
    :param version_detected: str - detected version of the firmware.
    :param os_vendor: str - detected OS vendor/manufacturer of the firmware.
    :param store_filename: str - Name of the file within the file store.
    :param original_filename: str - original filename before renaming.
    :param firmware_store_path: str - relative path within the filesystem
    :param md5: str - checksum
    :param sha256: str - checksum
    :param sha1: str - checksum
    :param android_app_list: list of class:'AndroidApp'
    :param file_size: int - size of firmware file.
    :param build_prop_file_id_list: list(class:'BuildPropFile')
    :param firmware_file_list: list(class:'FirmwareFile')

    :return: class:'AndroidFirmware'
    """
    absolute_store_path = os.path.abspath(firmware_store_path)
    logging.debug(f"firmware_store_path: {firmware_store_path} absolute_store_path: {absolute_store_path}")
    firmware = AndroidFirmware(filename=store_filename,
                               original_filename=original_filename,
                               relative_store_path=firmware_store_path,
                               absolute_store_path=absolute_store_path,
                               md5=md5,
                               sha256=sha256,
                               sha1=sha1,
                               android_app_id_list=[x.id for x in android_app_list],
                               file_size_bytes=file_size,
                               version_detected=version_detected,
                               os_vendor=os_vendor,
                               has_file_index=True,
                               has_fuzzy_hash_index=has_fuzzy_hash_index,
                               build_prop_file_id_list=build_prop_file_id_list,
                               partition_info_dict=partition_info_dict)
    firmware.save()
    logging.debug(f"Stored firmware with id {str(firmware.id)} and vendor '{os_vendor}' in database.")
    add_firmware_file_references(firmware, firmware_file_list)
    add_app_firmware_references(firmware, android_app_list)
    add_build_prop_references(firmware, build_prop_file_id_list)
    return firmware


def add_app_firmware_references(firmware, android_app_list):
    """
    Adds the firmware reference to the app using bulk_write.

    :param firmware: class:'AndroidFirmware'
    :param android_app_list: list - class:'AndroidApp'

    """
    if not android_app_list:
        return
    from pymongo import UpdateOne
    bulk_ops = []
    for app in android_app_list:
        app.firmware_id_reference = firmware
        bulk_ops.append(
            UpdateOne({"_id": app.id}, {"$set": {"firmware_id_reference": firmware.id}})
        )
    for i in range(0, len(bulk_ops), 1000):
        AndroidApp._get_collection().bulk_write(bulk_ops[i:i + 1000], ordered=False)


def add_build_prop_references(firmware, build_prop_file_list):
    """
    Adds the firmware reference to the build prop files using bulk_write.

    :param firmware: class:'AndroidFirmware'
    :param build_prop_file_list: list - class:'BuildPropFile'

    """
    if not build_prop_file_list:
        return
    from pymongo import UpdateOne
    bulk_ops = []
    for build_prop_file in build_prop_file_list:
        build_prop_file.firmware_id_reference = firmware.id
        bulk_ops.append(
            UpdateOne({"_id": build_prop_file.id}, {"$set": {"firmware_id_reference": firmware.id}})
        )
    for i in range(0, len(bulk_ops), 1000):
        BuildPropFile._get_collection().bulk_write(bulk_ops[i:i + 1000], ordered=False)


def extract_build_prop(firmware_file_list, mount_path):
    """
    Extracts the "build.prop" file from the given directory and parses it's content.

    :param mount_path: str - path where the firmware image is mounted to.
    :param firmware_file_list: list(class:'FirmwareFile') - list of firmware-files that contains a
    minimum of one "build.prop" file

    :return: list(class:'BuildPropFile') - list of BuildPropFile documents.
    """
    build_prop_firmware_file_list = find_build_prop_file_paths(firmware_file_list)
    build_prop_file_list = []
    for firmware_file in build_prop_firmware_file_list:
        try:
            build_prop_parser = BuildPropParser(firmware_file)
            build_prop_file = build_prop_parser.create_build_prop_document()
            build_prop_file_list.append(build_prop_file)
        except FileNotFoundError:
            pass
    return build_prop_file_list


def find_build_prop_file_paths(firmware_file_list):
    """
    Returns a "build.prop" file if found within the given path.

    :param firmware_file_list: list(class:FirmwareFile)

    :return: list(class:FirmwareFile) - list of "build.prop" firmware files.
    """
    build_prop_firmware_file_list = []
    for firmware_file in firmware_file_list:
        for pattern in BUILD_PROP_PATTERN_LIST:
            if re.search(pattern, firmware_file.name.lower()):
                build_prop_firmware_file_list.append(firmware_file)
    return build_prop_firmware_file_list


def enqueue_post_import_scans(android_app_list, scan_modules):
    """
    Enqueues scanner jobs for newly imported Android applications.
    Scans are enqueued sequentially in the order specified by scan_modules.
    """
    if not scan_modules or not android_app_list:
        return

    try:
        import os
        import django
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "webserver.settings")
        if not django.apps.apps.ready:
            django.setup()
    except Exception as e:
        logging.warning(f"Could not setup django for post-import scans: {e}")

    from api.v2.validators.chunking import create_object_id_chunks
    from api.v2.schema.AndroidAppSchema import import_module_function
    from api.v2.schema.RqJobsSchema import ONE_WEEK_TIMEOUT, MAX_OBJECT_ID_LIST_SIZE
    from api.v2.validators.validation import validate_module_name

    scanner_queue = None
    try:
        import django_rq
        scanner_queue = django_rq.get_queue("scanner")
    except Exception as e:
        logging.warning(f"Could not obtain scanner queue from django_rq: {e}. Falling back to direct Redis connection.")
        try:
            import os
            from rq import Queue
            from redis import Redis
            redis_host = os.environ.get("REDIS_HOST", "redis")
            redis_port = int(os.environ.get("REDIS_PORT", 6379))
            redis_password = os.environ.get("REDIS_PASSWORD", None)
            redis_conn = Redis(host=redis_host, port=redis_port, password=redis_password)
            scanner_queue = Queue("scanner", connection=redis_conn)
        except Exception as fallback_err:
            logging.error(f"Failed to connect to scanner queue: {fallback_err}")
            return

    if not scanner_queue:
        logging.error("No scanner queue available for post-import scans.")
        return

    app_ids = [str(getattr(app, "id", getattr(app, "pk", app))) for app in android_app_list]

    for module_name in scan_modules:
        try:
            validated_module = validate_module_name(module_name)
            chunks = create_object_id_chunks(app_ids, chunk_size=MAX_OBJECT_ID_LIST_SIZE)
            for chunk in chunks:
                func_to_run = import_module_function(validated_module, chunk)
                job = scanner_queue.enqueue(
                    func_to_run,
                    job_timeout=ONE_WEEK_TIMEOUT,
                    meta={"module_name": validated_module}
                )
                logging.info(f"Enqueued automated scan {validated_module} (Job ID: {job.id}) for {len(chunk)} apps")
        except Exception as e:
            logging.error(f"Failed to enqueue automated scan {module_name}: {e}")
