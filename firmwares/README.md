# Firmware Variants

All files in this directory are modified versions of the original Godox C100 firmware version 1.0.0.

| File | Modification |
| --- | --- |
| `gp_cardvr_upgrade (0.1 sound volume).bin` | Reduces the device sound volume to 10% of the original level. |
| `gp_cardvr_upgrade (no sound).bin` | Disables the device sounds completely. |

## How to Update

1. Make sure the Godox C100 has enough battery power to complete the update.
2. Choose one of the firmware variants listed above.
3. Rename the selected file to `gp_cardvr_upgrade.bin`.
4. Copy `gp_cardvr_upgrade.bin` to the root directory of the SD card, not inside a folder. You can use a card reader or connect the Godox C100 to your computer with a USB cable and copy the file directly to its SD card.
5. Safely eject the SD card or disconnect the USB cable. If you used a card reader, insert the card into the device.
6. Restart the Godox C100. The device will detect the file and begin the firmware update.
7. Wait until the update has finished and the device has restarted.

Do not turn off the device, remove the SD card, or disconnect its power while the firmware is being updated.
