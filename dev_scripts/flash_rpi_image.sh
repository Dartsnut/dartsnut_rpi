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

# Transfer in chunks so progress can be counted. IMG_BYTES is 512-aligned
# (guarded above), so a short final chunk is still a whole number of sectors
# and the raw device accepts it.
CHUNK=$(( 128 * 1024 * 1024 ))
CHUNKS=$(( (IMG_BYTES + CHUNK - 1) / CHUNK ))

progress() {  # label done_bytes start_epoch; renders to stderr
  local label=$1 done=$2 start=$3 pct fill width=28 elapsed
  pct=$(( done * 100 / IMG_BYTES ))
  fill=$(( pct * width / 100 ))
  elapsed=$(( $(date +%s) - start )); [ "$elapsed" -gt 0 ] || elapsed=1
  printf '\r  %-9s [%s%s] %3d%%  %d/%d MiB  %d MiB/s' "$label" \
    "$(printf '%*s' "$fill" '' | tr ' ' '#')" \
    "$(printf '%*s' $(( width - fill )) '')" \
    "$pct" $(( done / 1048576 )) $(( IMG_BYTES / 1048576 )) \
    $(( done / 1048576 / elapsed )) >&2
}

echo "writing"
START=$(date +%s)
# Hold the raw device open for the whole transfer. Closing it between chunks
# lets DiskArbitration probe and mount the half-written card, and the next
# write then fails on a busy device.
if ! exec 3>"$RAW"; then
  echo "cannot open $RAW for writing. Is the card locked or already mounted?" >&2
  exit 1
fi
for ((i = 0; i < CHUNKS; i++)); do
  if ! dd if="$IMG" bs=$CHUNK skip=$i count=1 2>/dev/null >&3; then
    echo >&2
    echo "write failed at chunk $i (offset $(( i * CHUNK )) bytes)" >&2
    if mount | grep -q "${DISK}s"; then
      echo "macOS mounted the card mid-write. Run 'diskutil unmountDisk force $DISK'" >&2
      echo "first, then retry. Replugging the card also clears it." >&2
    else
      echo "the card may have dropped off the bus; replug and retry." >&2
    fi
    exit 1
  fi
  done_bytes=$(( (i + 1) * CHUNK ))
  [ "$done_bytes" -le "$IMG_BYTES" ] || done_bytes=$IMG_BYTES
  progress writing "$done_bytes" "$START"
done
exec 3>&-
sync; sync
printf '\n  wrote in %ss\n' $(( $(date +%s) - START ))

if [ $VERIFY -eq 1 ]; then
  echo "verifying (reads the card back; never mounts it)"
  VSTART=$(date +%s)
  # Last chunk may be short: read only the remaining bytes, or the hash picks
  # up whatever sits past the image on the card.
  LAST=$(( IMG_BYTES % CHUNK )); [ "$LAST" -ne 0 ] || LAST=$CHUNK
  CARD=$( { for ((i = 0; i < CHUNKS; i++)); do
              if [ "$i" -eq $(( CHUNKS - 1 )) ] && [ "$LAST" -ne "$CHUNK" ]; then
                dd if="$RAW" bs=512 skip=$(( i * CHUNK / 512 )) count=$(( LAST / 512 )) 2>/dev/null
                n=$LAST
              else
                dd if="$RAW" bs=$CHUNK skip=$i count=1 2>/dev/null
                n=$CHUNK
              fi
              progress verifying $(( i * CHUNK + n )) "$VSTART"
            done; } | shasum -a 256 | cut -d' ' -f1 )
  printf '\n'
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
