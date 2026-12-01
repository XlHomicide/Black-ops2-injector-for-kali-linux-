"""Shared pytest configuration.

Only sets the offscreen Qt platform for environments with no display (CI,
this sandbox); on a desktop Kali session WITH a display, DISPLAY/WAYLAND
vars are already set and we leave QT_QPA_PLATFORM alone so the GUI tests
still run against the real platform plugin if you want to watch them.
"""
import os

if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
