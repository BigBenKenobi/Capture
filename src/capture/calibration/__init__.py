"""Hardware calibration and VHS readiness tools (Milestone 3).

- ``field_order``: measure, preview and decide field order.
- ``audio_sync``: measure audio offset, drift and timing jumps; describe corrections for
  derived copies.
- ``profiles``: per-device calibration profiles and per-tape overrides.
- ``end_of_tape``: end-of-tape monitoring with optional, cancellable automatic stop.
- ``scan``: after-the-fact scans of a master that produce quality events.
- ``synthetic``: generated test material with known answers.

Everything reads recordings and never writes to a master. The picture and sound analysis
needs NumPy; the profile, decision and event code does not.
"""
