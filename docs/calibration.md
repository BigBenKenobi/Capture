# Calibration and VHS readiness

Capture's calibration tools measure how a capture chain really behaves: which field comes
first, whether sound and picture line up, and what happened during a recording. They read
recordings and add small evidence files beside a session. **They never write to a master.**

Status on 22 December 2026:

| Area | Implemented | Automated tests (generated clips) | USB-Live2 hardware | Real VHS |
|---|---|---|---|---|
| Field-order measurement and decision | yes | passed | pending | pending |
| TFF/BFF side-by-side preview (command builder) | yes | passed | pending | pending |
| Audio offset, drift and jump measurement | yes | passed | pending | pending |
| Sync correction for derived copies | yes | passed | pending | pending |
| Device profiles, per-tape overrides | yes | passed | pending | n/a |
| End-of-tape monitor | yes | passed | pending | pending |
| Master scans and quality timeline model | yes | passed | pending | pending |
| Calibrate tab (preview player, cue picking, timeline, profiles) | yes | passed (offscreen) | pending | pending |
| End-of-tape controls on the Record tab | yes | passed (offscreen) | pending | pending |

Generated clips prove that the tools measure correctly. They say nothing about a deck, a
tape or the USB-Live2; those rows stay pending until they are run on the hardware. The field
order of one real tape has been measured since; see the end of this page.

## The Calibrate tab

Choose a recording at the top of the **Calibrate** tab (or open any video file), then:

- **Field order**: the same passage plays as TFF on the left and BFF on the right, one
  picture per field. Use Play, the speed list (down to one tenth) and the Field and Frame
  step buttons; drag the slider to another passage. *Measure field order* runs the
  measurement. *For this tape* overrides it for this tape only.
- **Audio sync**: *Measure automatically* looks for flashes and clicks at the beginning,
  middle and end. To pick cues by hand, step to the frame where the event is first seen,
  press *This frame is the picture cue*, click the start of its sound in the waveform, and
  *Add cue pair*; repeat near the beginning, middle and end, then *Measure from these
  pairs*. *Save this result* stores the evidence and sets the tape's sync state. The
  *Correction* box overrides the correction used for this tape's copies.
- **Quality timeline**: every event on a bar and in a list. Click an event or the bar to see
  the picture there, step between events, add bookmarks, *Scan recording* to examine a
  finished master, and *Export report*.
- **Device profiles**: *Save this tape's calibration* stores the tape's field order and saved
  sync measurement in a named profile, with the device details from the recording's
  provenance record. *Use for this device* makes that profile the flagged stand-in for
  tapes that give no field-order verdict. Import and export share profiles between machines.

The same tools are available from the command line:

```sh
python3 -m capture.calibration self-test          # check the tools on this machine's FFmpeg
python3 -m capture.calibration field-order SESSION --save
python3 -m capture.calibration review-clips SESSION --start 120 --slow-motion 4
python3 -m capture.calibration set-field-order SESSION bff     # or tff, or auto
python3 -m capture.calibration sync SESSION --save
python3 -m capture.calibration scan SESSION
python3 -m capture.calibration events SESSION --output events.csv
```

`SESSION` is a session folder (containing `master.mkv`) or any recording file.

## Field order

An interlaced frame carries two fields recorded 1/50 s apart. Shown in the wrong order,
motion judders. The container's field-order flag is only what the driver claimed, so
Capture measures the picture instead.

**How it is measured.** For each pair of consecutive frames, the bottom field of one is
compared with the top field of the next, and the other way round. The true neighbours in
time differ less under motion. Each frame pair with clear motion votes TFF or BFF.

**When it stays unknown.** The result is `unknown`, with the reason, when:

- there is too little motion (fewer than 25 moving frame pairs);
- the picture moves but both fields show the same instant (film, a paused game, a console
  menu): there is no field-order evidence in such material;
- the votes conflict (the winner has under 90 %).

**How the decision is made**, in order of authority:

1. A manual override for this tape.
2. A conclusive measurement of this recording.
3. The capture device's calibrated order, only as a stand-in, always flagged "needs review".
4. Otherwise unknown.

The previous tape's result is never used. If a conclusive measurement disagrees with the
device profile or with a manual override, the decision is flagged for review.

**Checking by eye.** `review-clips` writes the same passage as TFF and as BFF at 50 pictures
a second (optionally slowed). The correct one moves smoothly. `field_order.comparison_command`
produces the side-by-side stream the app preview will show; frame and field stepping use
`field_order.field_sequence`.

## Audio synchronisation

### Sign convention

    offset = audio cue time − video cue time

**Positive means late audio** (heard after it is seen). Negative means early audio. Drift is
how fast the offset grows: +10 ppm means the audio falls a further 36 ms behind each hour.
Every file, report and screen uses this convention.

### Three conditions, reported separately

- **Constant offset**: the same error throughout.
- **Drift**: the error grows steadily. Reported in ppm and ms per hour, with the offset at
  the start and the end of the recording.
- **Discontinuous**: the error jumps. Each jump is listed with its size and position. A
  jump cannot be corrected by one offset or rate; inspect the capture around it.

### Making a measurement

The measurement needs events that are sharp in both picture and sound:

- **Flash-and-click clip.** `python3 -m capture.calibration test-clip flash-click cue.mkv`
  writes a clip with a one-frame white flash and a 2 ms click every two seconds. Play it
  from a camcorder or media player into the same composite and audio inputs used for tapes,
  record it, and run `sync` on the recording. This measures the capture chain from the
  player's outputs onward. It includes the player's own audio/video offset, so use a player
  you trust or measure with two different players.
- **Clapperboard or hand clap on a tape.** Any tape with a visible clap works.
- **Hand-picked cues.** `sync SESSION --pair VIDEO_SECONDS,AUDIO_SECONDS` (repeat for each
  pair) for material with no automatic cues, for example a door slam.

By default `sync` analyses 60 seconds at the beginning, middle and end. `--whole` analyses
everything, which also finds jumps between those stretches.

A flash is placed to within one frame (40 ms), or one field (20 ms) with `--field-order`.
Sounds are placed to the sample. Many cues average the picture uncertainty down; the
reported ± figures say how far.

### Verdict and tolerance

| Verdict | Meaning | Session state |
|---|---|---|
| verified | start and end offsets are inside tolerance, cues span at least half the recording | Physical sync: verified |
| correction required | outside tolerance, or timing jumps | Physical sync: correction required |
| unverified | too few cues, cues only in one part of the recording, or cues that disagree | unchanged |

Default tolerance: audio no more than **40 ms early or 60 ms late** (EBU R37). ITU-R BT.1359
puts detectability at roughly 45 ms early and 125 ms late, so the default is the stricter
figure. Change it with `--early-ms` / `--late-ms`; the tolerance used is stored with each
measurement. These defaults are to be confirmed or revised during formal VHS validation.

### Correction

The preservation master is never retimed. For viewing and restored copies,
`capture.calibration.session.correction_for(session)` returns the audio filters that undo a
measured constant offset (trim or delay) and, when drift was established, a rate change of a
few parts per million. A per-tape override takes priority. Jumps and unverified
measurements produce no correction.

## Device profiles

A profile records, for one capture device and input: hardware identification (USB IDs,
serial, driver), video standard, video and audio input, capture settings, the validated
field order, the measured audio offset and drift, and the date and confidence of each
calibration. Profiles are JSON files in `~/.config/capture/device-profiles/` and can be
exported and imported (`python3 -m capture.calibration profile …`).

Per-tape choices live in `<session>/calibration/overrides.json` and apply to that tape only.
Every measurement is kept as a timestamped file in `<session>/calibration/`; earlier
evidence is never replaced.

## End-of-tape monitoring

| Mode | Behaviour |
|---|---|
| Monitor only (default) | Reports a possible end of tape. Never stops the recording. |
| Automatic stop | After a sustained blank, blue or lost picture (default 2 minutes), counts down (default 60 seconds) and stops unless cancelled or the picture returns. |
| Fixed duration | Stops at the set recording length. |

A blank stretch is not assumed to be the end of the tape: a returning picture is logged as
a gap and resets everything. Blank sections stay in the master. Every decision is logged
and appears on the quality timeline.

On the Record tab, the "End of tape" row chooses between "Monitor only" and "Stop
automatically" and sets how long the picture must stay blank. Fixed duration is the "Stop
after" timer on the same tab. While recording, the app judges the live preview picture once
a second. A suspected end of tape is shown under the row; in automatic mode a countdown
appears with a "Keep recording" button that cancels the stop for that blank stretch. The
stop itself is the same graceful stop as the Stop button. A preview that falls behind is
not treated as lost signal, because the preview is separate from the capture. The decision
log is saved as `end-of-tape-events.json` in the session (times are on the capture clock,
so they are marked approximate) and appears on the timeline.

## Quality events and the timeline

Events come from four places and are shown together:

- `evidence/signal-events.json`: written while recording by the live detectors.
- `quality-events.json`: written by `scan`, which examines the finished master. It makes a
  timeline available for recordings made before live detection existed.
- `end-of-tape-events.json`: what the end-of-tape monitor decided while recording.
- `bookmarks.json`: your own bookmarks.

Each event has a kind, start, end, severity (info, warning, severe) and whether it is
**proven** (timestamp gaps, clipped samples) or only **suspected** (blank picture, silence,
repeated frames: a fade, a quiet scene or a still menu look the same). Reports export as
text, Markdown, CSV or JSON and never replace an existing file.

## Still to be validated on real tapes (plan section 3.6)

The first real recording, five minutes of one tape on 23 December 2026, measured as top field
first. One tape does not settle any item here.

All still pending: field order on moving
interlaced footage, physical audio sync and drift over a full tape, tracking disturbances,
head-switching noise, blank sections between recordings, programme boundaries, signal
recovery, degraded footage, end-of-tape behaviour, and one full-length tape. Findings and
limitations will be recorded here.
