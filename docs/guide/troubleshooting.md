# Troubleshooting

Start with **Diagnostics > Check this computer…** (or `capture setup-check` in a terminal).
It checks the most common causes and says what to do about each.

## Capture will not start

| Symptom | Try |
|---|---|
| Nothing happens from the application list | Run `capture` in a terminal and read the message |
| "Capture is already open" | Only one window can be open at a time, so that two cannot disturb each other's work. The open window comes forward; use that one |
| "The Capture window needs PySide6" | `sudo dnf install python3-pyside6` |
| A message about a damaged settings file | Capture has set the damaged file aside and started with defaults. Your recordings are not affected. The old file is in `~/.config/capture/` with `.damaged-` in its name |

## No picture or no sound

| Symptom | Try |
|---|---|
| The check says no USB-Live2 is connected | Plug it into a port on the computer itself, not a hub. Try another port |
| The device is connected but your account is not allowed to use it | Log out and in again. If that is not enough, run the command the check shows to add your account to the `video` or `audio` group, then log out and in |
| Black or blue preview | Is the tape playing? Is the yellow lead in the player's video **output**? A SCART adaptor must be switched to output. Check **Input** is Composite |
| Picture but no sound | Check the white and red leads are in the player's audio **outputs**. A mono player uses white only |
| Rolling or black-and-white picture | The tape or player may be NTSC. Capture records PAL only |
| Preview stutters | The preview is separate from the recording and has lower priority. Look at **Missing frames** in the Status panel: if it stays at zero, the recording is fine |

## Recording problems

| Symptom | Try |
|---|---|
| Capture will not start recording: not enough space | Free up space, choose another folder under **Save to**, or pick a shorter time. An hour needs about 12 GB |
| "This drive is formatted as FAT32" | FAT32 cannot hold a file over 4 GB, about 20 minutes of tape. Record to a drive with another format, or set a short time under **Stop after** |
| "The recording did not start" | The message gives the reason, such as the device being unplugged or in use by another program. Nothing was recorded; fix it and press **Record** again |
| A low disk space warning during recording | Capture will stop safely before the disk is full. Free space on that drive if you can do so without disturbing the recording |
| A signal warning during recording | It is recorded as an event and the recording continues. Look at that moment afterwards on the quality timeline |
| Recording stopped by itself | Read the message on the Record tab. Causes: the timer, end-of-tape set to stop automatically, low disk space, or the device disappearing |
| "Interrupted" after a crash or power cut | See [Recovering an interrupted recording](recovery.md) |
| "Interrupted" after the USB-Live2 was unplugged, and no Recover button | Expected. The file was finished properly up to the moment of unplugging, so nothing needs recovering |
| "Checks failed" after the USB-Live2 was unplugged | A sound file now reads "Recording was interrupted. What was saved passed its checks". If it still says "Checks failed", the check found a problem the unplugging does not explain, and the result names it. Recordings checked by an older version keep their old result |
| Checks failed | See [Checking a recording](recording-verification.md). The master is kept |

## Copies and conversion

| Symptom | Try |
|---|---|
| H.265 presets are unavailable, or H.264 copies are large | Fedora's `ffmpeg-free` has no x264 or x265 (H.264 uses OpenH264 instead). Enable RPM Fusion, then `sudo dnf install libavcodec-freeworld` |
| Motion in a copy judders back and forth | The field order is wrong for that tape. Fix it on the Calibrate tab and make the copy again |
| Sound is out of step in a copy | Measure it ([Audio synchronisation](audio-sync.md)) and make the copy again |
| The picture looks squashed or stretched on a television | Use the "compatible 4:3 square-pixel" profile |
| A copy is refused because the field order is unknown | Settle the field order first ([Calibrating for VHS](vhs-calibration.md)) |

## Backup

| Symptom | Try |
|---|---|
| The backup is refused because the folder does not exist | Connect the drive and create the folder on it. Capture does not create it, so that an unplugged drive is never mistaken for a backup |
| Not enough space on the backup drive | Nothing was written. Free space or use another drive |
| A backup file is reported damaged | Run the backup with `--repair` from a good original; the damaged file is kept beside the new one |

## Settings

| Task | How |
|---|---|
| Put everything back to defaults | **Settings > Restore all defaults…**, or `capture settings reset` |
| Move settings to another computer | **Settings > Export…** there, **Import…** here |
| See where the settings file is | `capture settings path` |

## Getting help

**Diagnostics > Export diagnostic report…** saves a zip containing version details, the
logs and the selected recording's reports. It does not include video or sound. **Copy
technical details** puts a shorter summary on the clipboard.

Logs are kept in `~/.local/state/capture/`. **Diagnostics > Open log folder** opens it.

## Removing Capture

`sudo dnf remove capture-vhs` removes the program only. Your recordings
(`~/Videos/Capture` or the folder you chose), settings (`~/.config/capture`) and logs
(`~/.local/state/capture`) are left exactly as they are.
