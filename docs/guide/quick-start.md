# Quick start

You need a computer running Fedora Linux, a Hauppauge USB-Live2, and a video player (VHS
deck, camcorder or similar) with composite video and stereo audio outputs.

## 1. Install

There is no packaged release to download yet. Until there is, build the Fedora package
yourself. In a terminal:

```
sudo dnf install git rpm-build python3-devel python3-pip python3-setuptools python3-wheel \
                 python3-numpy desktop-file-utils appstream
git clone https://github.com/BigBenKenobi/Capture.git
cd Capture
packaging/build-rpm.sh
sudo dnf install dist/rpm/capture-vhs-*.noarch.rpm
```

`dnf` installs everything else Capture needs. Capture then appears in the application list.

Installing, upgrading or removing Capture never touches your recordings or settings.

## 2. Connect

Plug the USB-Live2 into the computer and the player into the USB-Live2: yellow to yellow,
white to white, red to red. Details: [Connecting the hardware](hardware-connection.md).

## 3. Let Capture check the computer

Start Capture. The first time, a setup window checks FFmpeg, the capture device, your
permissions, the recording folder and the free disk space, and tells you in plain language
what to do about anything that is not ready. Press **Make a test recording** to record ten
seconds and have Capture check the result.

You can run these checks again at any time from **Diagnostics > Check this computer…**, or
with `capture setup-check` in a terminal.

## 4. Record

On the **Record** tab:

1. Type a **Tape name**.
2. Start the tape playing. You should see the picture and the sound meters move.
3. Press **Record**.
4. Press **Stop** when the tape ends, or choose a time under **Stop after** beforehand.

When the recording stops, Capture reads the whole master back and compares it with what the
device delivered. A long tape takes a while. You can start the next tape meanwhile, and if
you close the app the check starts again the next time you open it.

A lossless recording needs about **12 GB per hour**. Capture warns you before you start if
the disk is too small for the time you chose.

## 5. Keep it safe

On the **Library** tab, select the recording and press **Back up…** to make a verified copy
on another drive. See [Backing up](archival-backup.md).

## 6. Make a copy to watch

On the **Convert** tab, choose the recording and a preset, and add it to the queue. See
[Making viewing copies](conversion.md).

## Trying Capture without a capture device

On the Record tab, set **Source** to "Test signal (no hardware)". It records generated colour bars and
tones so you can try every step. It is not a tape recording and proves nothing about your
hardware.
