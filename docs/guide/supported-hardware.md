# Supported hardware

## Capture device

| Device | Status |
|---|---|
| Hauppauge USB-Live2, USB ID 2040:c220 (em28xx driver) | **Supported.** Tested on the Fedora workstation with a PAL composite source |
| Hauppauge USB-Live2, USB ID 2040:c200 (cx231xx driver) | Expected to work; the code handles it, but it has not been tested on hardware |
| Any other V4L2 capture device | Not supported in this release. Capture is built so that others can be added later |

The em28xx version of the USB-Live2 always delivers 25 frames per second for PAL and stereo
sound at 48 kHz, and Capture records exactly that.

## Video sources and standards

| Source | Status |
|---|---|
| PAL composite video with stereo audio | Supported and hardware-tested (PlayStation 2) |
| PAL VHS player with real tapes | One five-minute recording made; **the rest of real-tape validation is pending** |
| S-Video input | Selectable; untested |
| NTSC, SECAM | Not supported yet |

## Computer

| Requirement | Detail |
|---|---|
| Operating system | Fedora Linux. Built and tested on Fedora 45 |
| FFmpeg | 7.1 or newer. Fedora's own `ffmpeg-free` is enough for recording and checking |
| Disk space | About 12 GB per hour of tape; a four-hour tape needs about 58 GB with a safety margin |
| Disk type | A local SSD or hard drive, not formatted as FAT32, which cannot hold a file over 4 GB. Recording directly to a network drive is not recommended |
| USB | A port on the computer itself, not an unpowered hub |

For H.265 viewing copies, and smaller H.264 ones, you need RPM Fusion's `libavcodec-freeworld` (or its full `ffmpeg`);
the setup check explains this. Recording does not need it.

## How far the testing has gone

| Evidence | What it covers | Status |
|---|---|---|
| Automated tests | The whole recording, checking, recovery, backup, editing and conversion path with generated signals | Passing on every change |
| Hardware tests with the USB-Live2 | 60-second and 30-minute PAL captures from a PlayStation 2; stopping from the command line and in the app; refusing to close while recording; the timer; unplugging the USB-Live2; removing the video lead | Done |
| Hardware tests still to do | Silence warning, continuing a tape after a restart, checking after a crash, three-hour and four-hour recordings, suspend prevention | Pending |
| Real VHS tapes | One five-minute recording: every frame present, field order measured | Done |
| Real VHS tapes still to do | Audio sync, field order on more tapes, tracking noise, blank sections, end of tape, a full-length tape | Pending |

Until the pending rows are done, treat Capture as **not yet proven for irreplaceable tapes**
without checking the results yourself. The recording checks described in
[Checking a recording](recording-verification.md) still apply to every recording you make.
