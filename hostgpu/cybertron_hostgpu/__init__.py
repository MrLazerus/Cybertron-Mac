"""The GPU service: the part of "Use GPU" that runs on the computer itself, outside the programs' machine.

It trains models for programs, one job at a time, and only what the owner approved. It uses the standard library and
``cybertron_common.hostgpu``, the interface both sides share.
"""
