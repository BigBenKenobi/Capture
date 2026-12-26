# Calibrating for VHS

Calibration answers questions about the **physical** setup that no automatic file check can:
which field comes first, and whether sound and picture line up. This guide covers field
order, end-of-tape detection and the quality timeline. Sound timing has its own guide:
[Audio synchronisation](audio-sync.md).

**Status:** every tool here has been tested with generated clips. **None has yet been
validated on real tapes**, beyond measuring the field order of one. Treat the first results on your own tapes as
measurements to check by eye.

## Field order

Analogue video is interlaced: each frame is two fields, captured a fiftieth of a second
apart. A copy made for a television or phone must put them back in the right order. Wrong
order shows as juddering, back-and-forth motion.

The master always keeps both fields exactly as captured. Field order only affects the
preview and the copies made from the master, so a wrong choice can always be corrected.

On the **Calibrate** tab, choose a recording, then under **Field order**:

1. Find a passage with steady sideways movement: a pan, a car, someone walking.
2. The same passage plays twice, **TFF** (top field first) on the left and **BFF** (bottom
   field first) on the right, one picture per field. Use **Play**, the speed list (down to
   one tenth) and the **Field** and **Frame** step buttons.
3. The side where movement is smooth is correct. The wrong side jerks backwards and
   forwards.
4. **Measure field order** runs the automatic measurement and reports its confidence.
5. **For this tape** sets the order for this tape only.

If there is not enough movement to tell, Capture says **unknown**. It does not guess, and a
tape never silently inherits the previous tape's answer. Copies that need deinterlacing
will ask you to settle the field order first.

![Calibrate tab: the same generated picture shown top field first and bottom field first, with the measured result](../assets/app-field-order.png)

## Device profiles

Once you trust a result, **Save this tape's calibration** stores the field order and any
saved sync measurement in a named profile, with the details of the capture device. **Use
for this device** makes that profile the stand-in for tapes that give no clear field-order
verdict; such tapes are flagged as using the profile rather than their own measurement.
Profiles can be exported and imported to share between computers.

## End-of-tape detection

On the Record tab, **End of tape** has two modes:

| Mode | Behaviour |
|---|---|
| **Monitor only** (default) | Tells you when the picture has been blank, blue, static (snow) or lost for a long time. Never stops the recording |
| **Stop automatically** | After a sustained blank (two minutes by default), counts down for a minute, then stops, unless you press **Keep recording** or the picture comes back |

A blank stretch is not assumed to be the end of the tape; home recordings often have gaps
between programmes. If the picture returns, the gap is noted and the countdown resets.
Blank sections are kept in the master. To stop at a known length instead, use **Stop
after**.

## The quality timeline

The **Quality timeline** on the Calibrate tab shows everything noticed during a recording
on one bar: signal loss and return, silence, clipping, timestamp gaps, suspected repeated
frames, end-of-tape decisions and your own bookmarks.

- Click an event to see the picture at that moment; step between events.
- **Scan recording** examines a finished master, which also gives older recordings a
  timeline.
- **Export report** saves the list as text, Markdown, CSV or JSON.

Each event is marked **proven** (for example a gap in the timestamps) or **suspected** (for
example a blank picture, which might simply be a fade to black).

## What to check on your first real tapes

These are the planned validation steps; until they are done they remain open:

- [ ] Field order confirmed on moving footage from your player.
- [ ] Head-switching noise at the bottom of the picture looks as expected.
- [ ] Tracking disturbances appear on the timeline where you see them.
- [ ] A blank section between two programmes does not stop the recording unexpectedly.
- [ ] The end of the tape is detected.
