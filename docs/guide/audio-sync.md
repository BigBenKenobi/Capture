# Audio synchronisation

Capture's integrity check proves that the master holds picture and sound exactly as the
capture device delivered them. It cannot know whether the **player** or the cables delayed
one of them. This guide measures that.

**Status:** tested with generated clips. Not yet validated on a VHS player and real tapes.

## Three different problems

| Problem | What you notice | Can it be corrected? |
|---|---|---|
| **Constant offset** | Sound is early or late by the same amount throughout | Yes, by shifting the sound in copies |
| **Drift** | In sync at the start, gradually worse towards the end | Yes, by a tiny speed change in copies |
| **Jumps** | Suddenly out of sync from some point | Not by one setting. Look at the recording around the jump |

Capture reports the three separately.

**Sign convention:** the offset is the sound's time minus the picture's time. **Positive
means the sound is late.**

## Measuring

You need events that are sharp in both picture and sound.

- **Best:** a flash-and-click test clip played into the same inputs you use for tapes.
  Create one with `python3 -m capture.calibration test-clip flash-click cue.mkv`, play it
  from a camcorder or media player, and record it. This measures your capture chain, and
  includes that player's own delay.
- **On a real tape:** a clapperboard, a hand clap, a door slamming, a ball being hit.

On the **Calibrate** tab, choose the recording, then under **Audio sync**:

- **Measure automatically** looks for flashes and clicks near the beginning, middle and end.
- To pick by hand: step to the frame where the event first appears and press **This frame
  is the picture cue**; click the start of its sound in the waveform; press **Add cue
  pair**. Do this near the beginning, the middle and the end, then **Measure from these
  pairs**.
- **Save this result** stores the measurement and its evidence with the recording.

Measuring at the beginning, middle and end is what separates a constant offset from drift.

## Reading the result

| Verdict | Meaning |
|---|---|
| **Verified** | The offset at the start and the end is within tolerance, and the cues cover at least half the recording |
| **Correction required** | Outside tolerance, or the timing jumps |
| **Unverified** | Too few cues, cues in only one part of the recording, or cues that disagree. Nothing is assumed |

The default tolerance is sound no more than **40 ms early or 60 ms late**, the broadcast
recommendation (EBU R37). Most people start to notice at about 45 ms early or 125 ms late.

## Correcting

**The preservation master is never retimed.** A correction is applied only to restored and
viewing copies made from it, and it is recorded in each copy's recipe so the result can be
reproduced.

The **Correction** box on the Calibrate tab overrides the correction for one tape. Leave it
alone to use the measured value. Jumps and unverified measurements produce no automatic
correction.
