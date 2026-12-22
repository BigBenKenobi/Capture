# Restoration

Restoration improves how a recording looks and sounds. It is always applied to a **copy**.
The preservation master keeps the tape exactly as it was captured, so you can restore it
again, differently or better, at any time.

**Status:** the restoration tools are built and their commands are tested automatically.
**How good the results look has not yet been judged on real VHS footage**, so the built-in
presets are starting points, not tuned corrections.

## What can be adjusted

**Picture**

| Tool | What it is for |
|---|---|
| Deinterlacing | Turns interlaced fields into whole frames. BWDIF is the default; it can keep full motion (50 pictures a second) or halve it (25) |
| Noise reduction | Separately for colour noise, brightness noise, and noise over time |
| Chroma shift | Moves colour that sits to one side of its outline, common on VHS |
| Colour | Colour balance, saturation, brightness, contrast, black and white levels, gamma |
| Sharpening | Gentle and limited; heavy sharpening exaggerates tape noise |
| Head-switching mask | Covers the flickering line at the very bottom of a VHS picture with black, keeping the standard frame size |
| Crop and borders | Removes ragged edges |

**Sound**

| Tool | What it is for |
|---|---|
| Offset and drift correction | Applies the measurement from [Audio synchronisation](audio-sync.md) |
| Hum removal | Mains hum at 50 Hz and its harmonics |
| Noise reduction | Tape hiss |
| Channel balance, mono and stereo handling | For tapes recorded in mono or with one weak channel |
| Loudness normalisation and peak limiting | A consistent, comfortable level without clipping |

Filters are always applied in the same fixed order, so the same settings give the same
result every time.

## Reproducible by design

Every restored copy is saved with a **recipe**: the complete settings, the exact commands,
the FFmpeg version and the identity of the master it came from. The recipe sits beside the
output, and the copy can be remade from it.

Settings you like can be saved as presets and reused on other tapes.

## Deinterlacing choices

- **BWDIF** (default): fast and good. Needs the tape's field order
  ([Calibrating for VHS](vhs-calibration.md)); Capture refuses to deinterlace with an
  unknown field order rather than guess.
- **QTGMC** (optional, advanced): slower and often better on noisy tape. It needs
  VapourSynth and its plugins, installed separately. Capture works fully without it and
  says so if it is not installed. A real QTGMC run has not been verified yet.

## The master is never at risk

- The master is only ever opened for reading.
- Output is written under a temporary name, checked, and only then given its final name.
- An existing file is never replaced.
- The master's size and date are compared before and after each job; any change fails the
  job.

## Where to find it

On the **Convert** tab, the **Picture** and **Sound** pages hold these settings, each with
its own **Reset**. **Restoration preset** with **Save as…** and **Delete** keeps settings you
want to reuse. The preview shows before and after side by side as you change them. See
[Making viewing copies](conversion.md) for the rest of the tab.
