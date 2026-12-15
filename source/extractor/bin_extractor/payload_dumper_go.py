"""Wrapper around payload-dumper-go for Android A/B OTA ``payload.bin`` files.

External tool: https://github.com/ssut/payload-dumper-go (installed by docker/base/Dockerfile_extractor).
Version 2.x is required for Android 15+ payloads that use the REPLACE_ZSTD operation (type 14);
1.2.2 logged "Unhandled operation type: 14", wrote no images and still exited with 0.
"""
import logging
import os
import subprocess
from pathlib import Path

PATH_PAYLOAD_DUMPER_GO = "/opt/firmwaredroid/payload_dumper-go/payload-dumper-go"
PAYLOAD_DUMPER_TIMEOUT_SECONDS = 3600


def payload_dumper_go_extractor(source_file_path: str, destination_dir: str) -> bool:
    """
    Extract the partition images of an OTA ``payload.bin`` into ``destination_dir``.

    Options are passed before the payload path: the tool uses Go's ``flag`` package, which stops
    parsing at the first positional argument, so a trailing ``-o`` would be ignored and the images
    written to ``./extracted_<timestamp>`` in the working directory instead.

    :param source_file_path: str - path to the payload file (untrusted firmware data).
    :param destination_dir: str - existing directory the ``*.img`` files are written to.

    :return: bool - True only if the tool exited with 0 and wrote at least one ``.img`` file.
             Exit code 0 alone is not trusted: older releases exit 0 for unsupported operations.
    """
    logging.info(f"Extracting firmware with payload dumper go: {source_file_path} to {destination_dir}")
    if not os.path.exists(PATH_PAYLOAD_DUMPER_GO):
        logging.error(f"Path to payload dumper go not found: {PATH_PAYLOAD_DUMPER_GO}")
        return False

    destination = Path(destination_dir).resolve()
    command = [PATH_PAYLOAD_DUMPER_GO, "-q", "-o", str(destination), os.path.abspath(source_file_path)]
    try:
        response = subprocess.run(command,
                                  capture_output=True,
                                  text=True,
                                  timeout=PAYLOAD_DUMPER_TIMEOUT_SECONDS,
                                  cwd=str(destination))
    except subprocess.TimeoutExpired:
        logging.warning(f"payload-dumper-go timed out after {PAYLOAD_DUMPER_TIMEOUT_SECONDS}s: {source_file_path}")
        return False
    except OSError as err:
        logging.warning(f"payload-dumper-go could not be started for {source_file_path}: {err}")
        return False

    if response.returncode != 0:
        logging.warning(f"Command '{command}' returned non-zero exit status {response.returncode}.")
        logging.warning(f"Error output: {response.stderr[-4000:]}")
        return False

    image_list = [path for path in destination.rglob("*.img") if path.is_file() and not path.is_symlink()]
    if not image_list:
        logging.warning(f"payload-dumper-go exited with 0 but wrote no .img files for {source_file_path}. "
                        f"Output: {(response.stdout + response.stderr)[-4000:]}")
        return False
    return True
