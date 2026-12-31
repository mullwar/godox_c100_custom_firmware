⚠️ Archived

This repository is no longer maintained.

For an actively maintained alternative, I recommend checking out:

https://github.com/kelleyvanevert/godox_c100
https://github.com/holofermes/godox-c100-mods

Thanks!

# Godox C100 Custom Firmware

This repository contains custom firmware variants based on the original Godox C100 firmware.

## Ready-to-Use Firmware

- [Low-volume firmware (10%)](<firmwares/gp_cardvr_upgrade (0.1 sound volume).bin>) — reduces all device sounds to 10% of their original volume.
- [Silent firmware](<firmwares/gp_cardvr_upgrade (no sound).bin>) — disables all device sounds completely.

## Firmware Tool

`godox_c100_firmware_tool.py` is a conservative command-line tool for inspecting, verifying, unpacking, modifying, and rebuilding Godox C100 firmware images. It requires Python 3.10 or newer and has no mandatory third-party dependencies.

First, extract the original firmware image from the archive:

```bash
unzip original_firmwares/Godox_Firmware_C100_V1.0.0.zip gp_cardvr_upgrade.bin -d original_firmwares/extracted
```

Show the firmware resource map:

```bash
python3 godox_c100_firmware_tool.py info original_firmwares/extracted/gp_cardvr_upgrade.bin
```

Validate a firmware image:

```bash
python3 godox_c100_firmware_tool.py verify original_firmwares/extracted/gp_cardvr_upgrade.bin
```

Add `--verbose` to display every resource while validating:

```bash
python3 godox_c100_firmware_tool.py verify --verbose original_firmwares/extracted/gp_cardvr_upgrade.bin
```

Extract all editable resources into a new directory:

```bash
python3 godox_c100_firmware_tool.py unpack original_firmwares/extracted/gp_cardvr_upgrade.bin unpacked_firmware
```

Edit the files inside `unpacked_firmware/resources`, then rebuild the firmware:

```bash
python3 godox_c100_firmware_tool.py pack unpacked_firmware custom_firmware.bin
python3 godox_c100_firmware_tool.py verify custom_firmware.bin
```

Replacement resources must fit inside their original fixed-size slots. The tool preserves the base firmware layout and refuses to overwrite existing output unless `--force` is specified.

Rename the final image to `gp_cardvr_upgrade.bin` before installing it on the device.

## Installation

1. Choose one of the firmware files from the `firmwares` directory.
2. Copy it to the root directory of the SD card. You can either use a card reader or connect the Godox C100 to your computer with a USB cable and copy the file directly to the device's SD card.
3. Rename the copied file to `gp_cardvr_upgrade.bin`.
4. If you used a card reader, insert the SD card into the Godox C100. Then restart the device to begin the firmware update.

Do not turn off the device or remove the SD card while the firmware is being updated.

If this project helped you, you can [buy me a coffee](https://ko-fi.com/mullwar).
