# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
import logging
import os
import stat
from multiprocessing import Lock
from bson import ObjectId
from model import FirmwareFile, FirmwareFileSet
from hashing import md5_from_file
from utils.file_utils.file_util import get_file_libmagic

lock = Lock()
FIRMWARE_FILE_SET_CHUNK_SIZE = 1000
FIRMWARE_FILE_INSERT_BATCH_SIZE = 1000


def create_firmware_file_list(scan_directory, partition_name, relative_root=None, save=True):
    """
    Creates a list of firmware files from the given directory using os.scandir
    and batched database inserts.

    :param scan_directory: str - path to the directory to scan.
    :param partition_name: str - name of the partition.
    :param relative_root: str | None - base directory for computing relative_path.
                          Defaults to scan_directory.
    :param save: bool - if True, batch-inserts created FirmwareFile documents into MongoDB.
    :return: list(class:'FirmwareFile')

    """
    scan_directory = os.path.realpath(os.path.abspath(scan_directory))
    base_root = os.path.realpath(os.path.abspath(relative_root)) if relative_root else scan_directory
    base_root_stripped = base_root.rstrip(os.sep)

    result_firmware_file_list = []
    dir_stack = [scan_directory]

    while dir_stack:
        current_dir = dir_stack.pop()
        parent_name = get_parent_name(current_dir, base_root)
        rel_dir = current_dir[len(base_root_stripped):] if current_dir.startswith(base_root_stripped) else ""

        try:
            with os.scandir(current_dir) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            dir_stack.append(entry.path)
                            relative_dir_path = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
                            firmware_file = create_firmware_file(
                                name=entry.name,
                                parent_name=parent_name,
                                is_directory=True,
                                relative_file_path=relative_dir_path,
                                absolute_store_path=normalize_file_path(entry.path),
                                partition_name=partition_name,
                                md5=None,
                                is_symlink=False,
                                save=False,
                            )
                            result_firmware_file_list.append(firmware_file)
                        elif entry.is_file(follow_symlinks=False):
                            stat_info = entry.stat(follow_symlinks=False)
                            md5_file = md5_from_file(entry.path)
                            relative_file_path = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
                            posix_meta = {
                                "mode_octal": oct(stat.S_IMODE(stat_info.st_mode)),
                                "is_suid": bool(stat_info.st_mode & stat.S_ISUID),
                                "is_sgid": bool(stat_info.st_mode & stat.S_ISGID),
                                "is_world_writable": bool(stat_info.st_mode & stat.S_IWOTH),
                                "uid": stat_info.st_uid,
                                "gid": stat_info.st_gid,
                            }
                            firmware_file = create_firmware_file(
                                name=entry.name,
                                parent_name=parent_name,
                                is_directory=False,
                                file_size_bytes=stat_info.st_size,
                                relative_file_path=relative_file_path,
                                absolute_store_path=normalize_file_path(entry.path),
                                partition_name=partition_name,
                                meta_dict={
                                    "libmagic": get_file_libmagic(entry.path),
                                    "posix": posix_meta,
                                },
                                md5=md5_file,
                                is_symlink=False,
                                save=False,
                            )
                            result_firmware_file_list.append(firmware_file)
                    except Exception as err:
                        logging.warning(err)
        except OSError as err:
            logging.warning(f"Failed to scan directory {current_dir}: {err}")

    if save and result_firmware_file_list:
        bulk_insert_firmware_files(result_firmware_file_list)

    return result_firmware_file_list


def bulk_insert_firmware_files(firmware_file_list, batch_size=FIRMWARE_FILE_INSERT_BATCH_SIZE):
    """
    Batch-inserts unsaved FirmwareFile documents into MongoDB using insert_many.

    :param firmware_file_list: list(class:'FirmwareFile')
    :param batch_size: int - number of documents per insert_many batch.
    """
    collection = FirmwareFile._get_collection()
    for i in range(0, len(firmware_file_list), batch_size):
        batch = firmware_file_list[i:i + batch_size]
        docs = []
        for fw_file in batch:
            if not fw_file.id:
                fw_file.id = ObjectId()
            mongo_doc = fw_file.to_mongo()
            mongo_doc["_id"] = fw_file.id
            docs.append(mongo_doc)
        if docs:
            collection.insert_many(docs, ordered=False)
            for fw_file in batch:
                fw_file._created = False


def normalize_file_path(file_path):
    """
    Normalize and escape the file path.

    :param file_path: str - path to the file.

    :return: str - normalized and escaped file path.

    """
    file_path = file_path.strip()
    file_path = os.path.normpath(file_path)
    return file_path


def get_parent_name(root, scan_directory):
    """
    Get the name of the parent directory.

    :param root: str - path to the current directory
    :param scan_directory: str - path to the directory to scan

    :return: str - name of the parent directory.

    """
    parent_name = os.path.basename(root) if os.path.basename(root) else "/"
    if parent_name == os.path.basename(scan_directory):
        parent_name = "/"
    return parent_name


def process_directories(dir_list, root, scan_directory, partition_name, result_firmware_file_list):
    """
    Process the directories in the given directory.

    :param dir_list: list(str) - list of directories
    :param root: str - path to the current directory
    :param scan_directory: str - path to the directory to scan
    :param partition_name: str - name of the partition.
    :param result_firmware_file_list: list(class:'FirmwareFile') - list of firmware files

    :return: list(class:'FirmwareFile') - list of firmware files

    """
    for directory in dir_list:
        absolute_path = os.path.join(root, directory)
        if os.path.exists(absolute_path) and os.path.isdir(absolute_path):
            relative_dir_path = os.path.join(root.replace(scan_directory, ""), directory)
            parent_name = get_parent_name(root, scan_directory)
            firmware_file = create_firmware_file(name=directory,
                                                 parent_name=parent_name,
                                                 is_directory=True,
                                                 relative_file_path=relative_dir_path,
                                                 absolute_store_path=absolute_path,
                                                 partition_name=partition_name,
                                                 md5=None)
            result_firmware_file_list.append(firmware_file)
    return result_firmware_file_list


def process_files(file_list, root, scan_directory, partition_name, result_firmware_file_list):
    """
    Process the files in the given directory.

    :param file_list: list(str) - list of files
    :param root: str - path to the current directory
    :param scan_directory: str - path to the directory to scan
    :param partition_name: str - name of the partition.
    :param result_firmware_file_list: list(class:'FirmwareFile') - list of firmware files

    :return: list(class:'FirmwareFile') - list of firmware files

    """
    for filename in file_list:
        relative_file_path = os.path.join(root.replace(scan_directory, ""), filename)
        filename_path = os.path.join(root, filename)
        if os.path.isfile(filename_path) and os.path.exists(filename_path):
            try:
                md5_file = md5_from_file(filename_path)
                file_size_bytes = os.path.getsize(filename_path)
                parent_name = get_parent_name(root, scan_directory)
                filename_abs_path = os.path.abspath(str(filename_path))
                filename_abs_path = os.path.realpath(filename_abs_path)
                filename_abs_path = normalize_file_path(filename_abs_path)
                if not os.path.exists(filename_abs_path) or not os.path.isfile(filename_abs_path):
                    raise ValueError(f"Firmware File could not be created because file does not exist: "
                                     f"{filename_abs_path}")

                firmware_file = create_firmware_file(name=filename,
                                                     parent_name=parent_name,
                                                     is_directory=False,
                                                     file_size_bytes=file_size_bytes,
                                                     relative_file_path=relative_file_path,
                                                     absolute_store_path=filename_abs_path,
                                                     partition_name=partition_name,
                                                     meta_dict={"libmagic": get_file_libmagic(filename_path)},
                                                     md5=md5_file)
                result_firmware_file_list.append(firmware_file)
            except Exception as err:
                logging.warning(err)
    return result_firmware_file_list


def create_firmware_file(name,
                         parent_name,
                         is_directory,
                         relative_file_path,
                         absolute_store_path,
                         partition_name,
                         md5,
                         file_size_bytes=None,
                         meta_dict=None,
                         is_symlink=None,
                         save=True):
    """
    Creates a class:'FirmwareFile' document.

    :param absolute_store_path: str - absolute path to the file.
    :param meta_dict: dict - metadata for the file.
    :param file_size_bytes: int - file size in bytes
    :param partition_name: str - name of the partition.
    :param name: str - name of file or directory
    :param parent_name: str - name of the parent directory
    :param is_directory: bool - true if it is a directory
    :param relative_file_path: str - relative path within the firmware
    :param md5: str - md5 digest of the file.
    :param is_symlink: bool | None - whether the path is a symlink.
    :param save: bool - whether to save immediately to MongoDB.

    :return: class:'FirmwareFile' - instance of FirmwareFile

    """
    if meta_dict is None:
        meta_dict = {}
    if is_symlink is None:
        is_symlink = os.path.islink(absolute_store_path)
    fw_file = FirmwareFile(name=name,
                           parent_dir=parent_name,
                           is_directory=is_directory,
                           is_symlink=is_symlink,
                           file_size_bytes=file_size_bytes,
                           absolute_store_path=absolute_store_path,
                           relative_path=relative_file_path,
                           partition_name=partition_name,
                           meta_dict=meta_dict,
                           md5=md5)
    if save:
        return fw_file.save()
    fw_file.id = ObjectId()
    return fw_file


def add_firmware_file_references(firmware, firmware_file_list):
    """
    Add the firmware references for the given files. Saves the reference in the database.

    :param firmware: class:'AndroidFirmware'
    :param firmware_file_list: list of class:'FirmwareFile'

    """
    if len(firmware_file_list) > 0:
        logging.debug(f"Add file references for: {firmware.id}")
        from pymongo import UpdateOne
        firmware_file_ids = []
        unsaved_files = []
        bulk_ops = []
        for firmware_file in firmware_file_list:
            firmware_file.firmware_id_reference = firmware.id
            is_on_disk = getattr(firmware_file, "is_on_disk", False) is True
            firmware_file.is_on_disk = is_on_disk
            if getattr(firmware_file, "_created", True):
                if not firmware_file.id:
                    firmware_file.id = ObjectId()
                firmware_file_ids.append(firmware_file.id)
                unsaved_files.append(firmware_file)
            else:
                firmware_file_ids.append(firmware_file.id)
                bulk_ops.append(
                    UpdateOne(
                        {"_id": firmware_file.id},
                        {
                            "$set": {
                                "firmware_id_reference": firmware.id,
                                "is_on_disk": is_on_disk,
                                "absolute_store_path": firmware_file.absolute_store_path,
                            }
                        }
                    )
                )
                if len(bulk_ops) >= FIRMWARE_FILE_INSERT_BATCH_SIZE:
                    try:
                        FirmwareFile._get_collection().bulk_write(bulk_ops, ordered=False)
                    except Exception as e:
                        logging.warning(f"bulk_write failed during add_firmware_file_references: {e}")
                    bulk_ops = []

        if unsaved_files:
            bulk_insert_firmware_files(unsaved_files)

        if bulk_ops:
            try:
                FirmwareFile._get_collection().bulk_write(bulk_ops, ordered=False)
            except Exception as e:
                logging.warning(f"bulk_write failed during add_firmware_file_references: {e}")

        firmware_file_set_docs = []
        firmware_file_set_list = []
        for i in range(0, len(firmware_file_ids), FIRMWARE_FILE_SET_CHUNK_SIZE):
            fs_id = ObjectId()
            firmware_file_set = FirmwareFileSet(
                id=fs_id,
                firmware_id_reference=firmware.id,
                firmware_file_id_list=firmware_file_ids[i:i + FIRMWARE_FILE_SET_CHUNK_SIZE],
            )
            mongo_doc = firmware_file_set.to_mongo()
            mongo_doc["_id"] = fs_id
            firmware_file_set_docs.append(mongo_doc)
            firmware_file_set_list.append(fs_id)
        if firmware_file_set_docs:
            FirmwareFileSet._get_collection().insert_many(firmware_file_set_docs, ordered=False)
        firmware.firmware_file_set_list = firmware_file_set_list
        firmware.has_file_index = True
        firmware.save()
        logging.debug(f"Successfully added firmware file references: {firmware.id} {len(firmware_file_list)}")
    else:
        raise ValueError(f"No firmware file references added: firmware-id {firmware.id} {len(firmware_file_list)}")


def reconcile_extracted_firmware_files(firmware=None):
    """
    Scans firmware files on disk for imported firmwares and reconciles the
    database records so that is_on_disk and absolute_store_path match actual disk state.
    """
    from model.AndroidFirmware import AndroidFirmware
    from pymongo import UpdateOne

    firmwares = [firmware] if firmware else AndroidFirmware.objects()
    total_updated = 0

    for fw in firmwares:
        try:
            store_setting = fw.get_store_setting()
            if not store_setting:
                continue
            store_paths = store_setting.get_store_paths()
            file_extract_base = store_paths.get("FIRMWARE_FOLDER_FILE_EXTRACT")
            if not file_extract_base or not os.path.isdir(file_extract_base):
                continue

            extract_base = os.path.join(file_extract_base, "firmware_extract", fw.md5)
            export_base = os.path.join(file_extract_base, "firmware_file_export", str(fw.id))

            has_extract = os.path.isdir(extract_base)
            has_export = os.path.isdir(export_base)
            if not has_extract and not has_export:
                continue

            files = FirmwareFile.objects(firmware_id_reference=fw.id)
            bulk_ops = []
            for f in files:
                rel = f.relative_path.lstrip("/")
                candidates = []
                if has_extract:
                    if f.partition_name in ["/", "root", "archive", None]:
                        candidates.append(os.path.join(extract_base, "intermediate_extractions", rel))
                    else:
                        candidates.append(os.path.join(extract_base, f.partition_name, rel))
                if has_export:
                    candidates.append(os.path.join(export_base, f.partition_name or "root", rel))

                matched_path = None
                for cand in candidates:
                    if os.path.exists(cand):
                        matched_path = os.path.realpath(cand)
                        break

                if matched_path:
                    if not f.is_on_disk or f.absolute_store_path != matched_path:
                        bulk_ops.append(
                            UpdateOne(
                                {"_id": f.id},
                                {
                                    "$set": {
                                        "is_on_disk": True,
                                        "absolute_store_path": matched_path,
                                    }
                                }
                            )
                        )
                        total_updated += 1
                        if len(bulk_ops) >= 1000:
                            FirmwareFile._get_collection().bulk_write(bulk_ops, ordered=False)
                            bulk_ops = []
            if bulk_ops:
                FirmwareFile._get_collection().bulk_write(bulk_ops, ordered=False)
        except Exception as err:
            logging.error(f"Error during reconcile_extracted_firmware_files for firmware {getattr(fw, 'id', None)}: {err}")

    logging.info(f"reconcile_extracted_firmware_files completed. Total files updated: {total_updated}")
    return total_updated
