#!/bin/bash
# Flash a prepared Raspberry Pi image to an SD card, then verify it.
#
#   flash_rpi_image.sh <image.img> <whole-disk> [--no-verify] [--yes]
#
# Re-execs under sudo for the raw write. Refuses internal disks, partitions,
# and anything holding an APFS/HFS volume. Never mounts the result afterwards:
# macOS writes .Spotlight-V100 into any vfat volume it mounts.
set -euo pipefail

[ "$(id -u)" -eq 0 ] || exec sudo -- "$0" "$@"

IMG=${1:-}; DISK=${2:-}
[ -n "$IMG" ] && [ -n "$DISK" ] || { sed -n '2,4p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
shift 2
VERIFY=1; ASSUME_YES=0
for a in "$@"; do
  case $a in
    --no-verify) VERIFY=0 ;;
    --yes|-y) ASSUME_YES=1 ;;
    *) echo "unknown option: $a" >&2; exit 2 ;;
  esac
done

[ -f "$IMG" ] || { echo "no such image: $IMG" >&2; exit 1; }
IMG_BYTES=$(stat -f %z "$IMG")
if [ $(( IMG_BYTES % 512 )) -ne 0 ]; then
  echo "refusing: $IMG is $IMG_BYTES bytes, not a multiple of 512." >&2
  echo "raw disks cannot take a partial sector; is this a truncated download?" >&2
  exit 1
fi

case "$DISK" in
  /dev/disk[0-9]*) ;;
  *) echo "target must be a whole disk like /dev/disk30, got: $DISK" >&2; exit 1 ;;
esac
[ "$DISK" = "${DISK%%s[0-9]*}" ] || { echo "refusing: $DISK is a partition, not the whole card" >&2; exit 1; }
[ -e "$DISK" ] || { echo "no such device: $DISK; plug the card in and check 'diskutil list'" >&2; exit 1; }

INFO=$(diskutil info "$DISK")
if grep -q 'Device Location: *Internal' <<<"$INFO"; then
  echo "refusing: $DISK is built into this Mac" >&2; exit 1
fi
if grep -q 'Virtual: *Yes' <<<"$INFO"; then
  echo "refusing: $DISK is a synthesized/virtual disk, not a physical card" >&2; exit 1
fi
if diskutil list "$DISK" | grep -qE 'APFS|HFS'; then
  echo "refusing: $DISK holds an APFS/HFS volume, so it is not a blank SD card" >&2
  diskutil list "$DISK" | sed 's/^/  /' >&2
  exit 1
fi

DISK_BYTES=$(sed -n 's/.*(\([0-9][0-9]*\) Bytes).*/\1/p' <<<"$INFO")
DISK_BYTES=${DISK_BYTES%%$'\n'*}
[ -n "${DISK_BYTES:-}" ] || { echo "cannot read the size of $DISK" >&2; exit 1; }
if [ "$DISK_BYTES" -lt "$IMG_BYTES" ]; then
  echo "refusing: image needs $IMG_BYTES bytes, $DISK is only $DISK_BYTES" >&2; exit 1
fi

echo "image : $IMG ($IMG_BYTES bytes)"
echo "target: $DISK ($DISK_BYTES bytes)"
diskutil list "$DISK" | sed 's/^/  /'
if [ $ASSUME_YES -eq 0 ]; then
  printf 'This ERASES %s. Type "yes" to continue: ' "$DISK"
  read -r reply
  [ "$reply" = yes ] || { echo "aborted"; exit 1; }
fi

RAW=${DISK/disk/rdisk}
diskutil unmountDisk force "$DISK" >/dev/null 2>&1 || true

echo "writing"
START=$(date +%s)
dd if="$IMG" of="$RAW" bs=4194304 2>/dev/null
sync; sync
echo "  wrote in $(( $(date +%s) - START ))s"

if [ $VERIFY -eq 1 ]; then
  echo "verifying (reads the card back; never mounts it)"
  VSTART=$(date +%s)
  # 4 MiB reads: fast on the card, and IMG_BYTES is a whole number of 512-byte
  # sectors but not necessarily of 4 MiB, so trim the last partial block.
  BLOCKS=$(( IMG_BYTES / 4194304 ))
  REM=$(( IMG_BYTES % 4194304 ))
  if [ "$REM" -eq 0 ]; then
    CARD=$(dd if="$RAW" bs=4194304 count="$BLOCKS" 2>/dev/null | shasum -a 256 | cut -d' ' -f1)
  else
    CARD=$( { dd if="$RAW" bs=4194304 count="$BLOCKS" 2>/dev/null; \
              dd if="$RAW" bs=512 skip=$(( BLOCKS * 8192 )) count=$(( REM / 512 )) 2>/dev/null; } \
            | shasum -a 256 | cut -d' ' -f1)
  fi
  WANT=$(shasum -a 256 "$IMG" | cut -d' ' -f1)
  if [ "$CARD" != "$WANT" ]; then
    echo "VERIFY FAILED: card $CARD != image $WANT" >&2
    echo "the write did not land correctly; re-run before using this card" >&2
    exit 1
  fi
  echo "  verified $CARD in $(( $(date +%s) - VSTART ))s"
fi

diskutil eject "$DISK" >/dev/null
echo "done: $DISK is flashed and ejected. Leave it out of Finder until it is in the Pi."
