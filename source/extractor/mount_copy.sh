#!/bin/bash
set -u

FILE_PATH=$1
MOUNT_PATH=$2
EXTRACTED_PATH=$3
MOUNTED_BY_FUSE=0
MOUNTED=0

echo "MOUNT_PATH: $MOUNT_PATH EXTRACTED_PATH: $EXTRACTED_PATH FILE_PATH: $FILE_PATH"

cleanup() {
    if [ "$MOUNTED" -eq 1 ]; then
        if [ "$MOUNTED_BY_FUSE" -eq 1 ] && command -v fusermount >/dev/null 2>&1; then
            fusermount -u "$MOUNT_PATH" >/dev/null 2>&1 || umount -l "$MOUNT_PATH" >/dev/null 2>&1 || true
        else
            umount "$MOUNT_PATH" >/dev/null 2>&1 || umount -l "$MOUNT_PATH" >/dev/null 2>&1 || true
        fi
    fi
}
trap cleanup EXIT

mkdir -p "$MOUNT_PATH" "$EXTRACTED_PATH"

extract_files() {
    local fs_info
    local mount_err=""
    fs_info=$(file -b "$FILE_PATH" 2>/dev/null || echo "")

    if echo "$fs_info" | grep -qi "F2FS"; then
        if command -v modprobe >/dev/null 2>&1; then
            modprobe f2fs >/dev/null 2>&1 || true
        fi
        if mount_err=$(mount -t f2fs -o loop,ro,norecovery "$FILE_PATH" "$MOUNT_PATH" 2>&1); then
            MOUNTED=1
        elif mount_err=$(mount -t f2fs -o loop,ro "$FILE_PATH" "$MOUNT_PATH" 2>&1); then
            MOUNTED=1
        fi
    fi

    if [ "$MOUNTED" -eq 0 ]; then
        if mount_err=$(mount -o loop,ro "$FILE_PATH" "$MOUNT_PATH" 2>&1); then
            MOUNTED=1
        elif mount_err=$(mount -o ro "$FILE_PATH" "$MOUNT_PATH" 2>&1); then
            MOUNTED=1
        elif command -v fuse2fs >/dev/null 2>&1 && mount_err=$(fuse2fs -o ro "$FILE_PATH" "$MOUNT_PATH" 2>&1); then
            MOUNTED=1
            MOUNTED_BY_FUSE=1
        fi
    fi

    if [ "$MOUNTED" -eq 0 ]; then
        echo "Error: Failed to mount $FILE_PATH to $MOUNT_PATH: $mount_err" >&2
        exit 1
    fi

    # Copy all contents including hidden files and empty directories while preserving metadata/symlinks.
    # Succeeds cleanly even if the mounted filesystem (e.g., factory userdata.img) is empty.
    cp -a "$MOUNT_PATH/." "$EXTRACTED_PATH/"
    if [ $? -ne 0 ]; then
        echo "Warning: cp -a returned non-zero for $MOUNT_PATH (partial copy)"
    fi
    chown -RP www:www "$EXTRACTED_PATH" >/dev/null 2>&1 || true
}

if file -b "$FILE_PATH" 2>/dev/null | grep -qi "EROFS"; then
    echo "$FILE_PATH is an EROFS file."
    if command -v fsck.erofs >/dev/null 2>&1 && fsck.erofs --device="$FILE_PATH" --extract="$EXTRACTED_PATH" --no-preserve; then
        echo "fsck.erofs completed successfully."
    else
        extract_files
    fi
else
    extract_files
fi

echo "Successfully extracted files from $FILE_PATH to $EXTRACTED_PATH"
exit 0
