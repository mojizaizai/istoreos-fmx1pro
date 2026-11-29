# iStoreOS for FMX1 Pro (RK3399)

Native-style device port of **iStoreOS** to the **FMX1 Pro** board (Board A:
RK3399, 4GB LPDDR3, 32GB eMMC, 1x GbE + USB 3.0), verified on real hardware:

- Source: official [istoreos/istoreos](https://github.com/istoreos/istoreos),
  branch `istoreos-24.10` (the actively maintained stable branch).
- Build config: official rockchip armv8 config published on the koolcenter CDN
  (`easepi-r1` baseline: `config.buildinfo` + `feeds.conf`), switched to
  single-device `rockchip_fmx1-pro` with full Chinese iStoreOS UI
  (`quickstart` dashboard/network wizard, `luci-mod-admin-full`, DiskMan,
  ttyd, Argon, iStore) and `kmod-usb-net-rtl8152` (USB 2.5G NIC) verified in
  final `.config`.
- Device bring-up (`device/apply-device.sh`):
  - `Device/rockchip_fmx1-pro` definition appended to
    `target/linux/rockchip/image/armv8.mk`.
  - Board DTS `device/rk3399-fmx1-pro.dts`: derived from the board's Armbian
    DTB, with `compatible = "rockchip,fmx1-pro"` and the upstream USB 3.0 bug
    fixed (`u2phy0_otg`/`u2phy1_otg` set to `status = "okay"`, bogus
    `host-otg` and `extcon` removed — tested at 2500Mb/s Full Duplex on USB
    3.0 with Realtek RTL8156B/BG).
  - Board defaults: `02_network` sets onboard `eth0` as LAN (DHCP
    bypass-router mode), `01_leds` maps `r88:green:led`, and `98-fmx1-lang`
    defaults LuCI to Simplified Chinese (`zh_cn`).
- Bootloader & boot partition (`device/repack-booti.py` + `device/bootloader/`):
  - Mainline open-source U-Boot TPL + LZMA FIT `bootm` did not boot on real
    FMX1 Pro hardware. The CI repack step replaces the boot stages with the
    hardware-verified three-stage Rockchip DDR v1.25 bootloader
    (`idbloader.img` @ sector 64, `uboot.img` @ sector 16384, `trust.img` @
    sector 24576) and converts Partition 1 into a 64 MB FAT32 `/boot`
    partition booting uncompressed ARM64 `Image` + `fmx1-pro.dtb` via `booti`.

## Build

Actions → **Build iStoreOS for FMX1 Pro** → Run workflow.
The repacked, ready-to-flash firmware is attached as an artifact and published
as a Release.

## Online update (device pulls from this repo)

The firmware's **update address points at this repo**, not the official
servers:

- Every build publishes a Release and refreshes `update/update.json`
  (version + asset URL + sha256) on the `main` branch.
- The firmware ships with `/usr/bin/fmx-update`. Run it in the device
  terminal: it reads the manifest, downloads the image, verifies the
  sha256, checks the board name (`rockchip,fmx1-pro`), and runs `sysupgrade`
  keeping your config. `fmx-update check` only checks; a cron job checks
  every Monday 04:00 and leaves a note in `/tmp/fmx1-update-available`.
- The official iStoreOS **opkg feeds stay official** on purpose, and this
  repo does not host a package feed. Userspace apps and LuCI plugins from
  the official feeds install fine. Kernel modules (`kmod-*`) are not
  guaranteed to match upstream vermagic (the build tracks moving
  `istoreos-24.10` and customizes `.config`); anything kernel-related that
  matters should be compiled into the firmware.

## Flash

### Option 1: Flash directly to eMMC with `rkdeveloptool` (verified)

Decompress the `.img.gz` first, enter MaskROM mode, then run one by one:

```bash
gunzip -k istoreos-rockchip-armv8-rockchip_fmx1-pro-squashfs-sysupgrade.img.gz
rkdeveloptool db rk3399_loader_v1.27.126.bin
rkdeveloptool wl 0 istoreos-rockchip-armv8-rockchip_fmx1-pro-squashfs-sysupgrade.img
rkdeveloptool rd
```

### Option 2: Boot from TF card

Write the image to a TF card with balenaEtcher / Rufus / `dd` (note: RK3399
BootROM prefers eMMC over TF if eMMC already contains a bootloader).

### First login & USB 2.5G NIC

1. Plug onboard `eth0` into your router and find the device IP in your
   router's DHCP client list (iStoreOS 6.6 kernel does **not** include HDMI
   display drivers, so a blank monitor is normal).
2. Open `http://<device-ip>/` in a browser (default `root` / `password`, or
   set password on first login).
3. To manage via a USB 2.5G NIC (`eth1`, plugged into the blue USB 3.0 port)
   while keeping onboard `eth0` as a fallback management port:
   ```sh
   uci add_list network.@device[0].ports='eth1'
   uci commit network
   /etc/init.d/network reload
   ```
   Then move the Ethernet cable from `eth0` to the USB 2.5G NIC.

## Hardware validation status

Verified on FMX1 Pro (Board A):
- Boots from eMMC with verified bootloader + `booti` (`/rom` SquashFS,
  `/overlay` ext4, `/boot` FAT32 all mount cleanly).
- Onboard Gigabit Ethernet (`eth0`, RTL8211E) works out of the box.
- USB 3.0 + Realtek RTL8156B/BG USB 2.5G NIC (`eth1`) runs at 2500Mb/s Full
  Duplex.
- Onboard Wi-Fi/Bluetooth (`wireless-wlan` / `bluetooth-platdata`) is not
  expected to work under mainline Linux 6.6; HDMI has no console output.

Unofficial port for personal use; firmware comes from the official iStoreOS
source tree with FMX1 Pro device bring-up and verified boot repacking added.
