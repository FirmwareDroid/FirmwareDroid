# -*- coding: utf-8 -*-
# This file is part of FirmwareDroid - https://github.com/FirmwareDroid/FirmwareDroid/blob/main/LICENSE.md
# See the file 'LICENSE' for copying permission.
import logging
import os
import re

# "<partition>_<slot>.<rest>", e.g. "vendor_a.img", "system_b.img_sparsechunk.3".
SLOT_IMAGE_NAME_PATTERN = re.compile(r"^(?P<stem>.+?)_(?P<slot>[ab])(?P<rest>[.].+)$", re.IGNORECASE)
SPARSECHUNK_SUFFIX_PATTERN = re.compile(r"_sparsechunk[.][0-9]+$")


def find_image_firmware_file(firmware_file_list, image_filename_pattern_list, partition_name):
    """
    Checks within the given file list if there is a mountable system partition.

    :param partition_name: str - the name of the partition.
    :param image_filename_pattern_list: str - a list of regex pattern for searching the images' filename.
    :param firmware_file_list: The files which will be checked for their names.
    :raise ValueError: Exception raised when the file could not be found.

    :return: list(class:'FirmwareFile') - potential image files that match the regex pattern.

    """
    potential_image_files = []
    for firmware_file in firmware_file_list:
        filename = firmware_file.name.lower()
        pattern_match_count = 0
        for pattern in image_filename_pattern_list:
            pattern_match_count += 1
            if (not firmware_file.is_directory
                    and re.search(pattern, filename)
                    and not filename.startswith("._")):
                if "vbmeta" not in filename and "patch" not in filename:
                    logging.debug(f"Found potential image file:{firmware_file.name} for pattern: {pattern}")
                    if partition_name == "system" and ("system_other" in filename or "system_ext" in filename):
                        continue
                    potential_image_files.append(firmware_file)
                    # good match already
                    if pattern_match_count < 3:
                        break
    if not potential_image_files:
        raise ValueError(f"Could not find image file in the filelist based on the patterns: "
                         f"{' '.join(image_filename_pattern_list)}")
    potential_image_files = prefer_slot_a(list(set(potential_image_files)))
    return potential_image_files


def prefer_slot_a(image_files):
    """
    Keep one A/B slot per partition image: extracting both slots into one partition folder would
    mix two system versions. Slot a is used unless it is missing or empty; then slot b is used.
    Images without slot suffix are kept unchanged.

    :param image_files: list(class:'FirmwareFile') - candidate images (need ``name`` and
                        ``absolute_store_path``).
    :return: list(class:'FirmwareFile') - candidates without the unused slot.
    """
    slots = {}
    for image_file in image_files:
        match = SLOT_IMAGE_NAME_PATTERN.match(image_file.name)
        if match:
            # All sparse chunks of one image share the key, so a slot is chosen per image.
            rest = SPARSECHUNK_SUFFIX_PATTERN.sub("", match.group("rest").lower())
            key = (os.path.dirname(image_file.absolute_store_path or ""), match.group("stem").lower(), rest)
            slots.setdefault(key, {}).setdefault(match.group("slot").lower(), []).append(image_file)

    dropped = set()
    for key, by_slot in slots.items():
        if "a" in by_slot and "b" in by_slot:
            unused = "a" if _all_empty(by_slot["a"]) and not _all_empty(by_slot["b"]) else "b"
            logging.info(f"Using slot {'b' if unused == 'a' else 'a'} of {key[1]}: skipping "
                         f"{sorted(f.name for f in by_slot[unused])}")
            dropped.update(id(image_file) for image_file in by_slot[unused])
    return [image_file for image_file in image_files if id(image_file) not in dropped]


def _all_empty(image_files):
    """:return: bool - True if every file is empty (0 bytes); unreadable files count as non-empty."""
    for image_file in image_files:
        try:
            if os.path.getsize(image_file.absolute_store_path) != 0:
                return False
        except (OSError, TypeError):
            return False
    return True
