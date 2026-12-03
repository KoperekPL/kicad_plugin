# -*- coding: utf-8 -*-
"""Trace Width from CSV - KiCad PCB Editor ActionPlugin (KiCad 7.0 - 10.0, SWIG API).

KiCad imports this package at start-up (or via Tools > External Plugins >
Refresh Plugins). Import errors are intentionally NOT swallowed so they show
up in Preferences > PCB Editor > Plugins > "Show plugin errors".
"""
from .plugin import TraceWidthPlugin

TraceWidthPlugin().register()
