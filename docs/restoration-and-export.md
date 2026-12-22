# Restoration, conversion and export

This is the engine behind Milestone 5. It lives in `capture.restoration` and
`capture.conversion`, has no Qt dependency, and can be driven from the window,
from tests, or from the command line (`python -m capture.conversion.cli`).

## What is verified, and where

| Area | Status |
|---|---|
| Commands, filter order, recipes, queue, validation | Automated tests, cloud, FFmpeg 6.1, 8.1 and 9.0 |
| H.264 profiles | Tested with x264 where it exists, and with OpenH264 (FFmpeg 8.1 and 9.0, and Fedora's `ffmpeg-free` in CI). **Pending**: playback of OpenH264 files on real players |
| H.265 profile | Tested where libx265 exists. Fedora's `ffmpeg-free` has no H.265 encoder; the profile is reported as unavailable there, with how to get it, rather than failing mid-job |
| QTGMC | Pipe plumbing tested with a stand-in. **Pending**: a real run on a machine with VapourSynth and havsfunc |
| NVIDIA and AV1 encoders | Commands built and unit-tested. **Pending**: a run on hardware/builds that have them |
| Restoration quality (denoise, chroma shift, hum, presets) | **Pending real VHS footage.** The built-in presets are starting points, not tuned corrections |
| Playback across representative players | **Pending** (needs televisions and devices) |

## Three output categories

`Recipe.category` is enforced by `Recipe.problems()`:

- **preservation**: FFV1 or straight stream copy, 16-bit PCM, Matroska,
  original interlacing, resolution and timing. No filter of any kind is put on
  the command line, and the finished file is compared hash-for-hash with the
  same section of the master.
- **restored**: FFV1 (or H.264/H.265 at quality 16 or better) with lossless
  audio, carrying deinterlacing and restoration.
- **viewing**: H.264, H.265 or AV1 for televisions and computers.

## Export profiles

| Id | Output |
|---|---|
| `preservation-copy` | Stream copy of the whole master into a new MKV |
| `lossless-edit` | A section as FFV1 + PCM, frame- and sample-identical to the master |
| `restored-hq` | FFV1 10-bit 4:2:2, 24-bit PCM, BWDIF 50p |
| `viewing-h264` | H.264 CRF 17 slow, 50p, AAC 192k, MP4 |
| `viewing-h265` | H.265 CRF 20 slow, 50p, AAC 192k, MP4 (`hvc1`) |
| `viewing-pal-50p` | H.264 CRF 19 medium, 720x576 50p: a quicker everyday copy |
| `viewing-compatible` | H.264, 768x576 square pixels, 25p, level 3.1 |
| `custom` | Starts from `viewing-h264` |

Viewing profiles mask the bottom 8 lines (head-switching noise) with a black
border so the frame keeps its standard size.

## Encoders on stock Fedora

Fedora's own FFmpeg (`ffmpeg-free`) has no x264 and no x265. It does have OpenH264
(H.264) and SVT-AV1.

- **H.264 profiles** fall back to OpenH264 automatically when x264 is missing
  (`Capabilities.adapt`). The Convert tab and the command line say so before the job is
  queued, the queue shows "OpenH264" beside the profile, and the conversion record stores
  the recipe that really ran. Trade-offs: a noticeably bigger file for the same quality,
  no speed setting, no chosen H.264 level, and progressive 8-bit 4:2:0 only. OpenH264 has
  no CRF, so quality is a fixed quantiser (14 to 36, lower is better); an x264 quality
  number is moved up by 4, which errs towards quality. Interlaced, 4:2:2, 10-bit and
  restored-category H.264 are never swapped; those need x264.
- **H.265** has no stand-in. The app explains that it is missing and offers the encoders
  that are present (H.264 or AV1).
- **To get x264 and x265**: enable the RPM Fusion free repository, then run
  `sudo dnf swap ffmpeg-free ffmpeg --allowerasing`. Capture picks them up on the next start.

## The master is never at risk

- The master is only ever named after `-i`. FFmpeg runs with `-n`.
- Output goes to `<name>.partial.<ext>`, is validated, and is then given its
  final name with a hard link, which cannot replace an existing file.
- The master's size and modification time are recorded before and after; a
  change fails the job.
- On failure or cancel, only the job's own `.partial` file is removed.

## Field order

Field order belongs to the recording, not the profile. `SourceInfo.field_order`
is `tff`, `bff` or `unknown`. A recipe with an unknown order refuses to
deinterlace (and refuses interlaced H.264, which must state an order) instead
of inheriting a guess. Interlaced x264 output gets the order through
`-x264-params`, because x264 ignores the frame flags.

## Picture filter order

Fixed, and recorded in every conversion record:

1. `setfield` (state the field order)
2. crop (crop edges plus the edges to be masked; even line counts keep field parity)
3. deinterlace (BWDIF default; YADIF, W3FDIF, ESTDIF; single or double rate)
4. raise to 10-bit when the output is 10-bit
5. chroma shift, noise reduction (`hqdn3d`, separate luma/chroma, spatial/temporal), sharpening.
   When the video stays interlaced these run per field (`il`).
6. levels and colour: one `lutyuv` table (black/white points, brightness,
   contrast, gamma, saturation, temperature, tint). Exact, bit-depth aware,
   no RGB round trip.
7. pad the masked edges back (black or mirrored)
8. optional BT.709 conversion, square-pixel resize, pixel format
   (`interl=1` when interlaced so each field keeps its own chroma)
9. `setsar`, colour tags

Every setting defaults to "no filter". With everything neutral, a
kept-interlaced 4:2:2 export decodes bit-identically to the master (tested).

## Sound

Order: drift, offset, channels, hum, noise reduction, loudness, limiter.

- **Sign convention**: offset = audio cue time minus video cue time; positive
  means late audio. Late audio is advanced by reading it from later in the
  master; early audio is delayed with silence (or with real audio when a
  section is exported from inside the tape).
- **Drift** is corrected by exact rational resampling, accurate to a few
  microseconds per hour, never by time-stretching.
- **Loudness** is two-pass EBU R128: the runner measures first, stores the
  measurement in the recipe, and applies linear gain. The stored measurement
  makes the result reproducible.
- **Clipping detection**: `capture.restoration.analysis.measure_levels`.

## Colour and aspect

Masters carry no colour tags, so the interpretation is recorded as an
assumption per standard (PAL: primaries and matrix `bt470bg`, transfer
`smpte170m`, limited range) and can be overridden per recording. Outputs are
tagged both in the stream and the container, and validation reads the tags
back. PAL pixel shape follows the capture engine: 16:15 for 4:3, 64:45 for 16:9.

NTSC and SECAM exist in the standards table for the future and are marked
unsupported until verified on hardware.

## Queue

`ConversionQueue` is one JSON file, rewritten atomically on every change. It
supports add, cancel, retry, remove, reorder, pause/resume, time-remaining and
size estimates. A job found "running" at start-up was interrupted: its partial
file is removed and it restarts from the beginning. A damaged queue file is
moved aside, never deleted. `QueueWorker.pause()` freezes the FFmpeg process at
once and is the hook for keeping recording ahead of background work; jobs run
at low priority.

## Records

Beside each output: `<name>.convert.json` (recipe with any loudness
measurement, exact commands, FFmpeg version and build, source identity,
validation report) and `<name>.convert.log`. The record is also appended to
`reports/conversion-history.json` in the recording's folder.
`runner.spec_from_record` rebuilds the job to reproduce an output.

## Known limits

- QTGMC reads the master as constant frame rate; a master with dropped frames
  should use a built-in deinterlacer.
- Per-field filtering (`il`) can bleed one line between fields at the very
  top and bottom edge of the picture.
- Size estimates before a job starts are rough; they are replaced by a
  projection from real progress once 2% is done.
