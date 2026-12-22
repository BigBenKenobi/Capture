# Making viewing copies

The preservation master is large and interlaced, and many televisions and phones will not
play it. A **viewing copy** is a smaller file made from the master for watching and sharing.
You can make as many as you like, and remake them whenever you want; the master is never
changed.

## In the app

1. In the **Library**, select a recording and press **Convert…**, or open the **Convert**
   tab and press **Choose master…**.
2. Check **Field order** and **Shape** (4:3 or 16:9) under Source. They come from the
   recording; set the field order on the Calibrate tab if it is unknown.
3. Choose a **Profile** on the **Output** page. The **Picture** and **Sound** pages hold the
   restoration settings ([Restoration](restoration.md)); each has a **Reset** button.
4. Use the **Preview** to compare before and after at any point in the recording. **Play
   original** and **Play processed** let you hear the difference, and **Check for clipping**
   looks for distorted sound.
5. Press **Add to queue**, then **Start queue**.

Tick **Convert automatically after each good recording** to have every recording that
passes its checks added to the queue with the current settings.

## Which format?

| You want | Choose | Needs |
|---|---|---|
| Plays almost anywhere, including older televisions | H.264 | Nothing extra (OpenH264); smaller files with the extra codecs from RPM Fusion |
| Smaller files for newer televisions, computers and phones | H.265 | The extra codecs from RPM Fusion |
| Smallest files for modern devices | AV1 | Included in Fedora's own FFmpeg |
| A high-quality copy for further editing | Restored copy (lossless) | Nothing extra |

Fedora's own FFmpeg package (`ffmpeg-free`) leaves out the x264 and x265 encoders. H.264 copies
are then made with OpenH264, which plays in the same places but makes larger files; H.265 is
unavailable.
**Diagnostics > Check this computer…** tells you which you have. To add them, enable RPM Fusion and run:

```
sudo dnf install libavcodec-freeworld
```

This adds the encoders beside the FFmpeg you already have. FFmpeg then prints
"WARNING: library configuration mismatch" when run in a terminal; that is expected and
harmless. If you already use RPM Fusion's full `ffmpeg` package, you need nothing more.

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

Conversions wait in a queue that **survives closing the app**. **Cancel**, **Retry**,
**Remove**, **Up**, **Down** and **Clear finished** manage it. A job that was running when
the app closed or the computer lost power starts again from the beginning; its half-written
file is removed, never left looking finished.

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

The Convert tab, profiles, queue and output checks are tested automatically. Playback on a
range of real televisions and devices has not been checked yet, and the NVIDIA and AV1
encoders have not been run on hardware that has them.
