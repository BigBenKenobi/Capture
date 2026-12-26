# Connecting the hardware

## What you need

- A Hauppauge **USB-Live2** capture device.
- A player with **composite video** (yellow) and **stereo audio** (white and red) outputs.
  A SCART-only player needs a SCART-to-RCA adaptor switched to **output**.
- Three RCA cables, or the combined yellow/white/red cable.

## Wiring

| From the player | To the USB-Live2 |
|---|---|
| Video out (yellow) | Composite video in (yellow) |
| Audio out left (white) | Audio in left (white) |
| Audio out right (red) | Audio in right (red) |

A mono player has one audio output. Connect it to the white (left) input; the right channel
will be silent, which Capture reports as silence on that channel rather than as a fault.

Then:

1. Plug the USB-Live2 **directly into a USB port on the computer**. Avoid unpowered hubs and
   long extension cables; video capture needs the full bandwidth of the port.
2. Start Capture. The Record tab shows the device name at the top right of the preview.
3. Play a tape. The preview shows the picture and the meters under it show the sound.

## Choosing the input

The **Input** list on the Record tab chooses between the USB-Live2's inputs. Composite is
input 0 and S-Video is input 1 on current units. Only composite has been tested.

## If the device is not found

Open **Diagnostics > Check this computer…**. It tells you whether the device is missing or
present but not permitted, and what to do. The usual fixes are:

- Unplug the USB-Live2 and plug it into a different port on the computer itself.
- Log out and log in again after plugging it in for the first time.
- If Capture says your account is not allowed to use the device, run the command the check
  shows (it adds your account to the `video` or `audio` group), then log out and in again.

## Video standard

Capture records **PAL** (720×576, 25 frames per second). NTSC and SECAM are not supported
yet. A PAL player must be used with PAL tapes.

## What has been tested

The USB-Live2 has been tested on the Fedora workstation with a PAL PlayStation 2 on the
composite input, including 30-minute recordings. With a VHS player it has made **one
five-minute recording of a real tape** so far. See [Supported hardware](supported-hardware.md).
