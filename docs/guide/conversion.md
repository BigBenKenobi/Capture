# Making viewing copies

The preservation master is large and interlaced, and many televisions and phones will not
play it. A **viewing copy** is a smaller file made from the master for watching and sharing.
You can make as many as you like, and remake them whenever you want; the master is never
changed.

## In the app

1. In the **Library**, select a recording and press **Convert…**, or open the **Convert**
   tab and choose a master.
2. Choose a preset.
3. Check the before-and-after preview.
4. Add it to the queue. Several conversions can wait in the queue, and you can keep
   recording while they wait.

## Which format?

| You want | Choose | Needs |
|---|---|---|
| Plays almost anywhere, including older televisions | H.264 | The full FFmpeg from RPM Fusion |
| Smaller files for newer televisions, computers and phones | H.265 | The full FFmpeg from RPM Fusion |
| Smallest files for modern devices | AV1 | Included in Fedora's own FFmpeg |
| A high-quality copy for further editing | Restored copy (lossless) | Nothing extra |

Fedora's own FFmpeg package (`ffmpeg-free`) leaves out the H.264 and H.265 encoders.
**Diagnostics > Check this computer…** tells you which you have and how to switch:

```
sudo dnf swap ffmpeg-free ffmpeg --allowerasing      # after enabling RPM Fusion
```

Presets that your FFmpeg cannot make are shown as unavailable rather than failing halfway.

## Export profiles

| Profile | Result |
|---|---|
| Preservation master copy | An exact copy of the whole master in a new file |
| Lossless edited export | A section of the master, identical frame for frame and sample for sample |
| High-quality restored copy | Lossless video with deinterlacing and restoration, 24-bit sound |
| High-quality H.264 viewing copy | Smooth 50 pictures a second, MP4 |
| High-efficiency H.265 viewing copy | As above, smaller |
| PAL 50p viewing copy | A quicker everyday copy |
| Compatible 4:3 square-pixel copy | 768×576, for players that ignore the shape information in the file |
| Custom | Your own settings |

Things worth knowing:

- **Field order** comes from the recording, not the preset. If it is unknown, settle it
  first ([Calibrating for VHS](vhs-calibration.md)).
- **Shape.** PAL video is stored as 720×576 but shown as 4:3. Copies carry that information;
  the "compatible" profile also resizes to square pixels for players that ignore it.
- **Sound timing.** A saved sync measurement is applied to copies automatically
  ([Audio synchronisation](audio-sync.md)).

## The queue

Conversions wait in a queue that **survives closing the app**. You can pause, cancel, retry
and reorder jobs. A job that was running when the app closed or the computer lost power
starts again from the beginning; its half-written file is removed, never left looking
finished.

Each finished file is checked before it gets its final name: that it opens, has the
expected length, picture and sound, and the right shape and colour information.

Conversions run at low priority so that a recording in progress comes first.

## From a terminal

```
python3 -m capture.conversion.cli profiles
python3 -m capture.conversion.cli capabilities
python3 -m capture.conversion.cli convert MASTER.mkv --profile viewing-h264 --field-order bff
```

## Where the copies go

Into the `derivatives/` folder inside the recording's folder, each with its recipe (the
exact settings and commands used) and a log, so any copy can be reproduced.

## Status

The conversion engine, profiles, queue and output checks are complete and tested
automatically. The Convert tab is being moved onto this engine; until that release it offers
its original four presets with deinterlacing, cropping and denoising. Playback on a range of
real televisions and devices has not been checked yet.
