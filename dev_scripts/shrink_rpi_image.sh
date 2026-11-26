#!/bin/bash
# Shrink a Raspberry Pi .img so cloning writes only real content, not the
# stale free-block garbage a running card leaves behind.
#
# usage: shrink_rpi_image.sh <src.img> <out.img> [rootfs_gib=8]
#
# Writes out.img, never modifies src.img. Needs docker (privileged, loop devices).
# The image must use the standard Pi layout: p1 = FAT boot, p2 = ext4 rootfs.
set -euo pipefail

SRC=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
OUT=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
GIB=${3:-8}

[ -f "$SRC" ] || { echo "missing $SRC" >&2; exit 1; }
[ ! -e "$OUT" ] || { echo "$OUT already exists, refusing to overwrite" >&2; exit 1; }

cp "$SRC" "$OUT"
trap 'rm -f "$OUT"' ERR

# Everything below runs in the container because macOS has no sfdisk/resize2fs.
docker run --rm --privileged -v "$OUT":/out.img -e GIB="$GIB" debian:stable-slim sh -euc '
apt-get -qq update >/dev/null 2>&1
apt-get -qq install -y e2fsprogs util-linux fdisk dosfstools >/dev/null 2>&1

# p2 start sector and size, from the MBR. Standard Pi layout is p1=16384.. .
set -- $(sfdisk -d /out.img | awk -F"[=, ]+" "/out.img2/ {print \$4, \$6}")
P2_START=$1
echo "rootfs starts at sector $P2_START"

# A stock Raspbian image auto-expands on first boot, which would undo the shrink.
BP=$(losetup -f)
losetup --offset 8388608 --sizelimit 536870912 $BP /out.img
mkdir -p /boot
mount -o ro $BP /boot || { echo "cannot read boot partition" >&2; exit 1; }
for f in init_resize.sh resize2fs_once firstrun.sh; do
  if [ -e "/boot/$f" ]; then
    echo "refusing: /boot/$f present, image re-expands on first boot" >&2
    exit 1
  fi
done
umount /boot
losetup -d $BP

NEW_SECTORS=$((GIB * 1024 * 1024 * 2))   # 512-byte sectors in GIB
losetup -D 2>/dev/null || true
L=$(losetup -f)
losetup --offset $((P2_START * 512)) $L /out.img
e2fsck -f -y $L >/dev/null 2>&1 || true
resize2fs -f $L $((NEW_SECTORS / 8))     # 4 KiB blocks
echo "--- fsck after shrink"
e2fsck -f -y $L 2>&1 | tail -2
losetup -d $L

echo "--- partition table"
echo ",$NEW_SECTORS" | sfdisk --force -N 2 /out.img >/dev/null
sfdisk -d /out.img | grep out.img

# Cut the file at the partition end; anything past it is unreadable padding.
truncate -s $(( (P2_START + NEW_SECTORS) * 512 )) /out.img
echo "--- final bytes: $(stat -c %s /out.img)"
'

echo "src $(stat -f %z "$SRC") -> out $(stat -f %z "$OUT")"
# macOS writes .Spotlight-V100/.fseventsd into any vfat volume it mounts, which
# ends up on the card. Attach with -readonly and never let Finder see bootfs.
echo "note: flash with raw dd only. Mounting bootfs in Finder pollutes the card."
