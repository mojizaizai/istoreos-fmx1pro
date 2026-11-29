#!/usr/bin/env python3
"""Repack an OpenWrt/iStoreOS rockchip sysupgrade image for FMX1 Pro.

Replaces the untested mainline U-Boot + LZMA FIT bootm chain with the
hardware-verified three-stage Rockchip bootloader (idbloader + uboot.img +
trust.img) and a standard FAT32 boot partition loading uncompressed ARM64
Image + fmx1-pro.dtb via booti.

Usage:
  python3 device/repack-booti.py <input.img[.gz]> [output.img[.gz]]
"""
import gzip
import lzma
import os
import platform
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BOOTLOADER_DIR = os.path.join(SCRIPT_DIR, "bootloader")

PART1_LBA = 32768
PART1_SECTORS = 131072  # 64 MB
PART2_LBA = 165888


def extract_fit_parts(img_path: str) -> dict:
    """Extract kernel-1 and fdt-1 payloads from the OpenWrt FIT kernel.img in Part1."""
    with open(img_path, "rb") as f:
        f.seek(PART1_LBA * 512)
        p1 = f.read(32 * 1024 * 1024)
    idx = p1.find(b"\xd0\x0d\xfe\xed")
    if idx == -1:
        raise RuntimeError("FIT header (0xd00dfeed) not found in Partition 1")
    totalsize = struct.unpack(">I", p1[idx + 4 : idx + 8])[0]
    blob = p1[idx : idx + totalsize]
    magic, _, off_struct, off_strings, _, _, _, _, _, sz_struct = struct.unpack(">10I", blob[:40])
    if magic != 0xD00DFEED:
        raise RuntimeError(f"Bad FIT magic: {hex(magic)}")

    pos = off_struct
    path = []
    out = {}
    while pos < off_struct + sz_struct:
        tok = struct.unpack(">I", blob[pos : pos + 4])[0]
        pos += 4
        if tok == 1:  # FDT_BEGIN_NODE
            end = blob.index(b"\x00", pos)
            path.append(blob[pos:end].decode("ascii", errors="ignore"))
            pos = (end + 4) & ~3
        elif tok == 2:  # FDT_END_NODE
            path.pop()
        elif tok == 3:  # FDT_PROP
            plen, nameoff = struct.unpack(">II", blob[pos : pos + 8])
            pos += 8
            pval = blob[pos : pos + plen]
            pos = (pos + plen + 3) & ~3
            nend = blob.index(b"\x00", off_strings + nameoff)
            pname = blob[off_strings + nameoff : nend].decode("ascii", errors="ignore")
            if pname == "data" and len(path) >= 3:
                out[path[-1]] = pval
        elif tok == 9:  # FDT_END
            break
    if "kernel-1" not in out or "fdt-1" not in out:
        raise RuntimeError(f"FIT missing kernel-1/fdt-1 (found: {list(out.keys())})")
    return out


def make_uboot_boot_scr(script_text: str) -> bytes:
    """Create a U-Boot legacy script image (mkimage -A arm -O linux -T script -C none)."""
    script_bytes = script_text.encode("ascii")
    payload = struct.pack(">II", len(script_bytes), 0) + script_bytes
    dcrc = zlib.crc32(payload) & 0xFFFFFFFF
    ts = int(time.time())
    name = b"istoreos-fmx1-boot".ljust(32, b"\x00")[:32]
    hdr_no_crc = struct.pack(
        ">IIIIIIIBBBB32s",
        0x27051956,  # IH_MAGIC
        0,           # ih_hcrc placeholder
        ts,
        len(payload),
        0,
        0,
        dcrc,
        5,           # IH_OS_LINUX
        2,           # IH_ARCH_ARM
        6,           # IH_TYPE_SCRIPT
        0,           # IH_COMP_NONE
        name,
    )
    hcrc = zlib.crc32(hdr_no_crc) & 0xFFFFFFFF
    hdr = hdr_no_crc[:4] + struct.pack(">I", hcrc) + hdr_no_crc[8:]
    # Self-verify CRCs
    assert (zlib.crc32(hdr[:4] + b"\x00\x00\x00\x00" + hdr[8:]) & 0xFFFFFFFF) == hcrc
    assert (zlib.crc32(payload) & 0xFFFFFFFF) == dcrc
    return hdr + payload


def build_fat32_boot_partition(boot_img: str, files_dir: str, size_bytes: int):
    """Build a 64 MB FAT32 partition image populated with files from files_dir."""
    with open(boot_img, "wb") as f:
        f.truncate(size_bytes)

    if shutil.which("mkfs.vfat") and shutil.which("mcopy"):
        subprocess.check_call(["mkfs.vfat", "-F", "32", "-n", "BOOT", boot_img])
        for fn in sorted(os.listdir(files_dir)):
            subprocess.check_call(["mcopy", "-i", boot_img, os.path.join(files_dir, fn), f"::/{fn}"])
        return

    if platform.system() == "Darwin":
        mnt = tempfile.mkdtemp(prefix="fmx_boot_")
        dev = None
        try:
            out = subprocess.check_output(
                ["hdiutil", "attach", "-imagekey", "diskimage-class=CRawDiskImage", "-nomount", boot_img],
                text=True,
            ).strip()
            dev = out.split()[0]
            subprocess.check_call(["/sbin/newfs_msdos", "-F", "32", "-v", "BOOT", dev])
            subprocess.check_call(["hdiutil", "detach", dev])
            dev = None
            out2 = subprocess.check_output(
                ["hdiutil", "attach", "-imagekey", "diskimage-class=CRawDiskImage", "-mountpoint", mnt, boot_img],
                text=True,
            ).strip()
            dev = out2.split()[0]
            for fn in sorted(os.listdir(files_dir)):
                shutil.copyfile(os.path.join(files_dir, fn), os.path.join(mnt, fn))
        finally:
            if dev:
                subprocess.run(["hdiutil", "detach", dev], check=False)
            try:
                os.rmdir(mnt)
            except OSError:
                pass
        return

    raise RuntimeError("Need mkfs.vfat + mcopy (dosfstools + mtools) to build FAT32 boot partition")


def keep_fwtool_metadata_only(trailing: bytes) -> bytes:
    """Keep OpenWrt fwtool metadata trailer (type=1), strip stale signature (type=0)."""
    # OpenWrt appends one or more trailers: [payload][FWx0 (4B)][crc32 (4B)][type (4B)][size (4B)]
    # where size includes the 16-byte trailer itself.
    end = len(trailing)
    kept = []
    while end >= 16 and trailing[end - 16 : end - 12] == b"FWx0":
        _, _crc, ttype, tsize = struct.unpack(">4sIII", trailing[end - 16 : end])
        if tsize < 16 or tsize > end:
            break
        block = trailing[end - tsize : end]
        end -= tsize
        if ttype != 0:  # drop type=0 (usign/ucert signature of old gzip), keep type=1 (JSON metadata)
            kept.append(block)
    kept.reverse()
    return b"".join(kept)


def decompress_gzip_preserving_trailer(gz_path: str, out_raw: str) -> bytes:
    """Decompress single-member OpenWrt .img.gz and return trailing fwtool metadata bytes."""
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    trailing = bytearray()
    with open(gz_path, "rb") as src, open(out_raw, "wb") as dst:
        while True:
            chunk = src.read(4 * 1024 * 1024)
            if not chunk:
                break
            if not dec.eof:
                out = dec.decompress(chunk)
                if out:
                    dst.write(out)
                if dec.eof:
                    tail = dec.flush()
                    if tail:
                        dst.write(tail)
                    if dec.unused_data:
                        trailing.extend(dec.unused_data)
            else:
                trailing.extend(chunk)
        if not dec.eof:
            tail = dec.flush()
            if tail:
                dst.write(tail)
    return bytes(trailing)


def repack(in_path: str, out_path: str):
    in_gz = in_path.endswith(".gz")
    out_gz = out_path.endswith(".gz")

    with tempfile.TemporaryDirectory(prefix="fmx_repack_") as tmp:
        raw_img = os.path.join(tmp, "disk.img")
        trailing_meta = b""
        if in_gz:
            print(f"Decompressing {in_path} ...")
            raw_trailing = decompress_gzip_preserving_trailer(in_path, raw_img)
            trailing_meta = keep_fwtool_metadata_only(raw_trailing)
            if trailing_meta:
                print(f"Preserved OpenWrt fwtool metadata ({len(trailing_meta)} B; stripped {len(raw_trailing) - len(trailing_meta)} B stale signature)")
        else:
            shutil.copyfile(in_path, raw_img)

        # 1. Inspect MBR and verify expected partition layout
        with open(raw_img, "rb") as f:
            mbr = bytearray(f.read(512))
        if mbr[510:512] != b"\x55\xaa":
            raise RuntimeError("Invalid MBR signature")
        p1_start, p1_size = struct.unpack("<II", mbr[446 + 8 : 446 + 16])
        p2_start, _ = struct.unpack("<II", mbr[462 + 8 : 462 + 16])
        if p1_start != PART1_LBA or p1_size != PART1_SECTORS:
            raise RuntimeError(f"Unexpected Part1 geometry: start={p1_start} size={p1_size}")
        if p2_start != PART2_LBA:
            raise RuntimeError(f"Unexpected Part2 start: {p2_start}")
        disk_sig = struct.unpack("<I", mbr[440:444])[0]
        partuuid_p2 = f"{disk_sig:08x}-02"

        # 2. Extract and decompress kernel + DTB from OpenWrt FIT image
        parts = extract_fit_parts(raw_img)
        kernel_raw = lzma.decompress(parts["kernel-1"])
        dtb_bytes = parts["fdt-1"]
        if kernel_raw[0x38:0x3C] != b"ARMd":
            raise RuntimeError("Decompressed kernel is missing ARM64 Image magic ('ARMd')")
        if dtb_bytes[:4] != b"\xd0\x0d\xfe\xed" or b"rockchip,fmx1-pro\x00" not in dtb_bytes:
            raise RuntimeError("Extracted DTB missing FDT magic or 'rockchip,fmx1-pro' compatible")
        print(f"Extracted Image ({len(kernel_raw)/1048576:.2f} MB) + fmx1-pro.dtb ({len(dtb_bytes)} B), PARTUUID={partuuid_p2}")

        # 3. Generate booti boot.scr + FAT32 Part1 image
        boot_cmd = (
            'echo "=== Booting iStoreOS 24.10 on FMX1 Pro ==="\n'
            f'setenv uuid "{partuuid_p2}"\n'
            'part uuid ${devtype} ${devnum}:2 uuid\n'
            'setenv bootargs "console=ttyS2,1500000 root=PARTUUID=${uuid} rw rootwait"\n'
            'load ${devtype} ${devnum}:1 ${kernel_addr_r} Image\n'
            'load ${devtype} ${devnum}:1 ${fdt_addr_r} fmx1-pro.dtb\n'
            'booti ${kernel_addr_r} - ${fdt_addr_r}\n'
        )
        boot_scr = make_uboot_boot_scr(boot_cmd)

        files_dir = os.path.join(tmp, "boot_files")
        os.makedirs(files_dir)
        with open(os.path.join(files_dir, "Image"), "wb") as f:
            f.write(kernel_raw)
        with open(os.path.join(files_dir, "fmx1-pro.dtb"), "wb") as f:
            f.write(dtb_bytes)
        with open(os.path.join(files_dir, "boot.scr"), "wb") as f:
            f.write(boot_scr)
        with open(os.path.join(files_dir, "boot.cmd"), "w", encoding="ascii") as f:
            f.write(boot_cmd)

        boot_img = os.path.join(tmp, "boot_fat32.img")
        build_fat32_boot_partition(boot_img, files_dir, PART1_SECTORS * 512)

        # 4. Patch MBR + proven 3-stage bootloader + FAT32 Part1
        blobs = [
            ("idbloader.img.xz", 64, b"\x3b\x8c\xdc\xfc"),
            ("uboot.img.xz", 16384, b"LOAD"),
            ("trust.img.xz", 24576, b"BL3X"),
        ]
        with open(raw_img, "r+b") as fo:
            mbr[446] = 0x80      # bootable
            mbr[446 + 4] = 0x0C  # FAT32 LBA
            fo.seek(0)
            fo.write(mbr)

            # Zero bootloader window (sectors 64..32767) before writing proven blobs
            fo.seek(64 * 512)
            fo.write(b"\x00" * ((PART1_LBA - 64) * 512))

            for fname, sector, magic in blobs:
                bpath = os.path.join(BOOTLOADER_DIR, fname)
                with lzma.open(bpath, "rb") as bf:
                    data = bf.read()
                if data[:4] != magic:
                    raise RuntimeError(f"Bootloader blob {fname} bad magic: {data[:4]!r}")
                fo.seek(sector * 512)
                fo.write(data)
                print(f"Wrote {fname} ({len(data)/1024:.1f} KB) at sector {sector}")

            fo.seek(PART1_LBA * 512)
            with open(boot_img, "rb") as bp:
                shutil.copyfileobj(bp, fo, length=4 * 1024 * 1024)

        # 5. Final binary verification
        with open(raw_img, "rb") as fv:
            m = fv.read(512)
            assert m[510:512] == b"\x55\xaa" and m[446] == 0x80 and m[450] == 0x0C
            for sec, exp, lbl in [
                (64, b"\x3b\x8c\xdc\xfc", "idbloader@64"),
                (16384, b"LOAD", "uboot@16384"),
                (24576, b"BL3X", "trust@24576"),
                (PART2_LBA, b"hsqs", "rootfs@165888"),
            ]:
                fv.seek(sec * 512)
                got = fv.read(4)
                assert got == exp, f"Verify failed for {lbl}: {got!r}"
            fv.seek(PART1_LBA * 512 + 82)
            assert fv.read(5) == b"FAT32", "Verify failed: Part1 not FAT32"
        print("All image sectors verified OK.")

        # 6. Write final output (re-attaching OpenWrt fwtool metadata trailer for sysupgrade)
        if out_gz:
            tmp_out = out_path + ".tmp"
            print(f"Compressing -> {out_path} ...")
            with open(raw_img, "rb") as src, gzip.open(tmp_out, "wb", compresslevel=6) as dst:
                shutil.copyfileobj(src, dst, length=4 * 1024 * 1024)
            if trailing_meta:
                with open(tmp_out, "ab") as dst:
                    dst.write(trailing_meta)
                print(f"Re-attached fwtool metadata trailer ({len(trailing_meta)} bytes)")
            os.replace(tmp_out, out_path)
        else:
            shutil.copyfile(raw_img, out_path)
        print(f"Done: {out_path} ({os.path.getsize(out_path)/1048576:.2f} MB)")


def main():
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print(f"Usage: {sys.argv[0]} <input.img[.gz]> [output.img[.gz]]", file=sys.stderr)
        sys.exit(2)
    in_p = sys.argv[1]
    out_p = sys.argv[2] if len(sys.argv) == 3 else in_p
    repack(in_p, out_p)


if __name__ == "__main__":
    main()
