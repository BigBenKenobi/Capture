"""Recording reliability: disk protection, signal events, health, devices, suspend and background work.

Standard library only, and independent of the capture engine: each module is
fed plain values (packet times, preview frames, free space), so it can be
tested without hardware and wired into the recorder without changing how the
recorder captures.
"""
