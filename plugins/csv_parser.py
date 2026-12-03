# -*- coding: utf-8 -*-
"""
csv_parser.py - CSV parsing, validation, persistence and trace-width maths
for the "Trace Width from CSV" KiCad plugin.

This module imports nothing from KiCad (pcbnew) or wxPython, so it can be unit
tested with any plain Python >= 3.7 interpreter:

    python -m unittest discover -s tests

Supported table kinds
---------------------
One CSV file may hold several tables ("blocks"). Every block starts with its
own header row. Blank lines and comment lines (starting with # or //) are
ignored.

1. Pin current table
       Ref,Pin,Current_A[,Width_mm | Width_External_mm,Width_Internal_mm][,Note]
   Pin "*" means "every pin of this reference".

2. Net current table
       Net,Current_A[,Width_mm | Width_External_mm,Width_Internal_mm][,Note]
   Net names may contain the wildcards * ? [..]; exact names win over
   patterns, and the first matching pattern (file order) wins.

3. Current -> width lookup table
       Current_A,Width_External_mm,Width_Internal_mm[,Copper_oz][,Temp_Rise_C]
   or "long" format with a layer column:
       Current_A,Layer,Width_mm[,Copper_oz][,Temp_Rise_C]     (Layer = External/Internal)
   Values between rows are linearly interpolated (or rounded up to the next
   row in conservative mode). Above the last row, or when no row matches the
   configured copper weight / temperature rise, the IPC-2221 formula is used.

Header names are matched case-insensitively and tolerate spaces, units in
brackets and common synonyms ("Current (A)", "I [mA]", "Width (mils)", "Pad",
"Designator", "Outer", "Inner", "dT", "Cu oz" ...). Header units are converted
(mil / um -> mm, mA -> A).

Delimiters , ; TAB | are auto-detected (an Excel "sep=;" first line is
honoured), decimal commas ("1,5") are accepted, and UTF-8 (with or without
BOM), UTF-16 and Windows code pages are handled when reading files.
"""
from __future__ import annotations

import csv
import fnmatch
import json
import math
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field, fields
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MM_PER_MIL = 0.0254
MIL_PER_OZ = 1.378              # 1 oz/ft^2 copper ~ 35 um ~ 1.378 mil
IPC2221_K_EXTERNAL = 0.048
IPC2221_K_INTERNAL = 0.024
IPC2221_MAX_CURRENT_A = 35.0    # upper limit of the original IPC-2221 charts
MAX_FILE_BYTES = 5 * 1024 * 1024
EPS = 1e-9

COMMENT_PREFIXES = ("#", "//")
DELIMITER_CANDIDATES = (";", "\t", ",", "|")  # priority order when scores tie
DELIMITER_NAMES = {";": "semicolon ;", "\t": "TAB", ",": "comma ,", "|": "pipe |"}
WILDCARD_CHARS = set("*?[")

ROLE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "ref": ("ref", "reference", "designator", "refdes", "ref_des", "component", "part", "comp"),
    "pin": ("pin", "pad", "pin_number", "pad_number", "pin_name", "pad_name", "pin_no",
            "pad_no", "pinnum", "pin_num", "pad_num", "terminal"),
    "net": ("net", "net_name", "netname", "signal", "net_label", "rail"),
    "current": ("current", "i", "current_max", "max_current", "imax", "i_max",
                "load_current", "current_rating", "i_load"),
    "width": ("width", "trace_width", "track_width", "w", "min_width", "trace", "track"),
    "width_ext": ("width_external", "external_width", "external", "ext", "width_ext", "ext_width",
                  "outer", "outer_width", "width_outer", "outer_layer_width",
                  "external_layer_width", "width_outer_layer", "width_external_layer",
                  "external_trace_width", "outer_trace_width", "top_bottom", "width_top_bottom"),
    "width_int": ("width_internal", "internal_width", "internal", "int", "width_int", "int_width",
                  "inner", "inner_width", "width_inner", "inner_layer_width",
                  "internal_layer_width", "width_inner_layer", "width_internal_layer",
                  "internal_trace_width", "inner_trace_width"),
    "copper_oz": ("copper", "copper_weight", "cu", "cu_weight", "copper_oz", "thickness",
                  "copper_thickness", "weight"),
    "temp_rise": ("temp_rise", "temperature_rise", "delta_t", "dt", "t_rise", "rise",
                  "delta_temp", "temp"),
    "layer": ("layer", "layer_type", "layers"),
    "note": ("note", "notes", "comment", "comments", "description", "desc", "remark", "info"),
}
_ALIAS_TO_ROLE = {alias: role for role, aliases in ROLE_ALIASES.items() for alias in aliases}

ROLE_LABELS = {
    "ref": "Ref", "pin": "Pin", "net": "Net", "current": "Current_A", "width": "Width_mm",
    "width_ext": "Width_External_mm", "width_int": "Width_Internal_mm",
    "copper_oz": "Copper_oz", "temp_rise": "Temp_Rise_C", "layer": "Layer", "note": "Note",
}

# Unit tokens recognised inside header names: token -> (kind, factor to canonical unit)
_UNIT_TOKENS = {
    "mm": ("length", 1.0),
    "mil": ("length", MM_PER_MIL), "mils": ("length", MM_PER_MIL), "thou": ("length", MM_PER_MIL),
    "um": ("length", 0.001),
    "a": ("current", 1.0), "amp": ("current", 1.0), "amps": ("current", 1.0),
    "ma": ("current", 0.001),
    "oz": ("copper", 1.0),
    "c": ("temp", 1.0), "degc": ("temp", 1.0), "deg": ("temp", 1.0), "k": ("temp", 1.0),
}
_ROLE_UNIT_KIND = {"current": "current", "width": "length", "width_ext": "length",
                   "width_int": "length", "copper_oz": "copper", "temp_rise": "temp"}
_UNIT_ONLY_ROLE = {"current": "current", "copper": "copper_oz", "temp": "temp_rise"}

_LAYER_EXT = {"ext", "external", "outer", "out", "top", "bottom", "bot", "surface", "e", "o",
              "zewnetrzna", "zewn"}
_LAYER_INT = {"int", "internal", "inner", "in", "i", "buried", "wewnetrzna", "wewn"}

_NUMBER_RE = re.compile(r"^[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


class TableError(ValueError):
    """Raised for a malformed row / file; message is user-facing."""


# ---------------------------------------------------------------------------
# Unit helpers
# ---------------------------------------------------------------------------
def mm_to_mil(mm: float) -> float:
    return mm / MM_PER_MIL


def mil_to_mm(mil: float) -> float:
    return mil * MM_PER_MIL


def parse_number(text) -> float:
    """Parse '1.5', '1,5', '1 234,5', '2A', '0.3 mm', '1e-3' -> float.

    A trailing unit is ignored (the header decides the unit). A single comma
    with no dot is treated as a decimal comma (European locales).
    """
    if text is None:
        raise ValueError("empty value")
    s = str(text).strip()
    for ch in (" ", " ", " ", "'", "_"):
        s = s.replace(ch, "")
    if not s:
        raise ValueError("empty value")
    if "," in s:
        if "." in s:
            if s.rfind(",") > s.rfind("."):      # 1.234,5  (EU thousands + decimal comma)
                s = s.replace(".", "").replace(",", ".")
            else:                                 # 1,234.5  (US thousands)
                s = s.replace(",", "")
        else:                                     # 1,5      (decimal comma)
            s = s.replace(",", ".")
    m = _NUMBER_RE.match(s)
    if not m:
        raise ValueError("not a number: %r" % (text,))
    value = float(m.group(0))
    if math.isnan(value) or math.isinf(value):
        raise ValueError("not a finite number: %r" % (text,))
    return value


def _looks_numeric(text: str) -> bool:
    try:
        parse_number(text)
        return True
    except ValueError:
        return False


def classify_header_cell(text: str) -> Tuple[Optional[str], float]:
    """Map a header cell to (role, scale-to-canonical-unit). role is None if unknown."""
    t = str(text).strip().lower()
    for a, b in (("°", " "), ("µ", "u"), ("μ", "u"), ("δ", "delta "),
                 ("∆", "delta ")):
        t = t.replace(a, b)
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", t) if tok]
    if not tokens:
        return None, 1.0
    unit = None
    base: List[str] = []
    for tok in tokens:
        if tok in _UNIT_TOKENS:
            unit = _UNIT_TOKENS[tok]
        else:
            base.append(tok)
    key = "_".join(base)
    role = _ALIAS_TO_ROLE.get(key)
    if role is None and not base and unit is not None:
        role = _UNIT_ONLY_ROLE.get(unit[0])
    scale = 1.0
    if role is not None and unit is not None and _ROLE_UNIT_KIND.get(role) == unit[0]:
        scale = unit[1]
    return role, scale


def _split(line: str, delimiter: str) -> List[str]:
    try:
        row = next(csv.reader([line], delimiter=delimiter, skipinitialspace=True), [])
    except csv.Error:
        row = line.split(delimiter)
    return [c.strip() for c in row]


def detect_delimiter(lines: List[str]) -> str:
    """Pick the delimiter that splits header rows into the most known columns."""
    sample = [l for l in lines if l.strip() and not l.strip().startswith(COMMENT_PREFIXES)][:200]
    best, best_score = ",", -1
    for delim in DELIMITER_CANDIDATES:
        score = 0
        for line in sample:
            cells = _split(line, delim)
            if len(cells) < 2:
                continue
            score += 1
            roles = sum(1 for c in cells if c and classify_header_cell(c)[0])
            if roles >= 2 and not any(_looks_numeric(c) for c in cells if c):
                score += 10 * roles        # header rows dominate the decision
        if score > best_score:             # strict ">" keeps priority order on ties
            best, best_score = delim, score
    return best


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class CurrentEntry:
    current_a: Optional[float]
    width_ext_mm: Optional[float] = None
    width_int_mm: Optional[float] = None
    line: int = 0
    label: str = ""
    note: str = ""


@dataclass
class LookupRow:
    current_a: float
    width_ext_mm: Optional[float]
    width_int_mm: Optional[float]
    copper_oz: Optional[float] = None
    temp_rise_c: Optional[float] = None
    line: int = 0


@dataclass
class _Block:
    kind: str                                   # "pin" | "net" | "lookup"
    columns: Dict[str, Tuple[int, float]]       # role -> (column index, unit scale)
    line: int
    rows: int = 0

    def describe(self) -> str:
        names = {"pin": "pin current table", "net": "net current table",
                 "lookup": "current->width lookup"}
        cols = ", ".join(ROLE_LABELS.get(r, r) for r, _ in
                         sorted(self.columns.items(), key=lambda kv: kv[1][0]))
        return "line %d: %s [%s] - %d row(s)" % (self.line, names[self.kind], cols, self.rows)


@dataclass
class TableSet:
    pin_entries: Dict[Tuple[str, str], CurrentEntry] = field(default_factory=dict)
    ref_entries: Dict[str, CurrentEntry] = field(default_factory=dict)       # Pin "*"
    net_entries: Dict[str, CurrentEntry] = field(default_factory=dict)
    net_patterns: List[Tuple[str, CurrentEntry]] = field(default_factory=list)
    lookup_rows: List[LookupRow] = field(default_factory=list)
    delimiter: str = ","
    blocks: List[_Block] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        return not (self.pin_entries or self.ref_entries or self.net_entries
                    or self.net_patterns or self.lookup_rows)

    # -- lookup table -------------------------------------------------------
    def lookup_points(self, external: bool, copper_oz: float,
                      temp_rise_c: float) -> Tuple[List[Tuple[float, float]], str]:
        """Return sorted (current, width) points valid for this layer/oz/dT.

        The second value explains why the list is empty (for the UI).
        """
        attr = "width_ext_mm" if external else "width_int_mm"
        layer_rows = [r for r in self.lookup_rows if getattr(r, attr) is not None]
        if not self.lookup_rows:
            return [], "no lookup table loaded"
        if not layer_rows:
            return [], "lookup table has no %s-layer column" % ("outer" if external else "inner")
        rows = [r for r in layer_rows
                if (r.copper_oz is None or abs(r.copper_oz - copper_oz) < 1e-6)
                and (r.temp_rise_c is None or abs(r.temp_rise_c - temp_rise_c) < 1e-6)]
        if not rows:
            return [], "no lookup rows for %g oz / dT %g C" % (copper_oz, temp_rise_c)
        dedup: Dict[float, float] = {}
        for r in rows:                      # later rows override earlier duplicates
            dedup[r.current_a] = getattr(r, attr)
        return sorted(dedup.items()), ""

    # -- report -------------------------------------------------------------
    def summary(self) -> str:
        out = ["Delimiter: %s" % DELIMITER_NAMES.get(self.delimiter, repr(self.delimiter))]
        for b in self.blocks:
            out.append("  " + b.describe())
        out.append("Pin currents : %d entr%s (+%d 'all pins' reference%s)" % (
            len(self.pin_entries), "y" if len(self.pin_entries) == 1 else "ies",
            len(self.ref_entries), "" if len(self.ref_entries) == 1 else "s"))
        out.append("Net currents : %d exact, %d wildcard pattern(s)" % (
            len(self.net_entries), len(self.net_patterns)))
        groups: Dict[Tuple[Optional[float], Optional[float]], int] = {}
        for r in self.lookup_rows:
            groups[(r.copper_oz, r.temp_rise_c)] = groups.get((r.copper_oz, r.temp_rise_c), 0) + 1
        if groups:
            desc = ", ".join("%s/%s: %d" % (
                "any oz" if oz is None else "%g oz" % oz,
                "any dT" if dt is None else "dT %g C" % dt, n)
                for (oz, dt), n in sorted(groups.items(), key=lambda kv: (kv[0][0] or 0, kv[0][1] or 0)))
            out.append("Lookup rows  : %d (%s)" % (len(self.lookup_rows), desc))
        else:
            out.append("Lookup rows  : 0 (IPC-2221 formula will be used)")
        if self.errors:
            out.append("")
            out.append("ERRORS (%d) - these rows were skipped:" % len(self.errors))
            out.extend("  " + e for e in self.errors)
        if self.warnings:
            out.append("")
            out.append("Warnings (%d):" % len(self.warnings))
            out.extend("  " + w for w in self.warnings)
        if not self.errors and not self.warnings:
            out.append("")
            out.append("OK - no problems found.")
        return "\n".join(out)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
def _detect_kind(roles: set) -> Optional[str]:
    has_width = bool(roles & {"width", "width_ext", "width_int"})
    if "ref" in roles and "pin" in roles and ("current" in roles or has_width):
        return "pin"
    if "net" in roles and ("current" in roles or has_width):
        return "net"
    if "current" in roles and has_width and not (roles & {"ref", "pin", "net"}):
        return "lookup"
    return None


def _try_header(cells: List[str], lineno: int, ts: TableSet) -> Tuple[Optional[_Block], str]:
    cols: Dict[str, Tuple[int, float]] = {}
    unknown, dups = [], []
    for idx, c in enumerate(cells):
        if not c:
            continue
        role, scale = classify_header_cell(c)
        if role is None:
            unknown.append(c)
        elif role in cols:
            dups.append(c)
        else:
            cols[role] = (idx, scale)
    kind = _detect_kind(set(cols))
    if kind is None:
        return None, ("row %s is not a recognised header. Expected e.g. 'Ref,Pin,Current_A', "
                      "'Net,Current_A' or 'Current_A,Width_External_mm,Width_Internal_mm'"
                      % ",".join(cells))
    if unknown:
        ts.warnings.append("Line %d: column(s) %s not recognised - ignored" % (
            lineno, ", ".join(repr(u) for u in unknown)))
    if dups:
        ts.warnings.append("Line %d: duplicate column(s) %s - only the first is used" % (
            lineno, ", ".join(repr(d) for d in dups)))
    if kind != "lookup" and "layer" in cols:
        ts.warnings.append("Line %d: 'Layer' column is only used in lookup tables - ignored" % lineno)
    if kind == "lookup" and "width" in cols and "layer" not in cols and not (
            {"width_ext", "width_int"} & set(cols)):
        ts.warnings.append("Line %d: lookup table has one width column and no layer column - "
                           "it is used for BOTH outer and inner layers" % lineno)
    return _Block(kind, cols, lineno), ""


def _ingest_row(ts: TableSet, block: _Block, cells: List[str], lineno: int) -> None:
    def raw(role: str) -> str:
        col = block.columns.get(role)
        if col is None or col[0] >= len(cells):
            return ""
        return cells[col[0]].strip()

    def num(role: str, allow_zero: bool = False) -> Optional[float]:
        text = raw(role)
        if not text:
            return None
        try:
            value = parse_number(text) * block.columns[role][1]
        except ValueError:
            raise TableError("%s value %r is not a number" % (ROLE_LABELS[role], text))
        if value < 0 or (value == 0 and not allow_zero):
            raise TableError("%s must be %s, got %r" % (
                ROLE_LABELS[role], ">= 0" if allow_zero else "> 0", text))
        return value

    current = num("current", allow_zero=True)
    ext, inn, generic = num("width_ext"), num("width_int"), num("width")
    if generic is not None:
        if block.kind == "lookup" and "layer" in block.columns:
            layer = raw("layer").lower().strip()
            if layer in _LAYER_EXT:
                ext = generic if ext is None else ext
            elif layer in _LAYER_INT:
                inn = generic if inn is None else inn
            else:
                raise TableError("unknown layer %r (use External/Outer or Internal/Inner)" % raw("layer"))
        else:
            ext = generic if ext is None else ext
            inn = generic if inn is None else inn
    note = raw("note")

    if block.kind in ("pin", "net") and current is None and ext is None and inn is None:
        raise TableError("needs a current or a width value")

    if block.kind == "pin":
        ref, pin = raw("ref"), raw("pin")
        if not ref or not pin:
            raise TableError("Ref and Pin must not be empty")
        key_ref = ref.upper()
        if pin == "*":
            entry = CurrentEntry(current, ext, inn, lineno, "%s (all pins)" % ref, note)
            if key_ref in ts.ref_entries:
                ts.warnings.append("Line %d: %s already defined on line %d - later entry used" % (
                    lineno, entry.label, ts.ref_entries[key_ref].line))
            ts.ref_entries[key_ref] = entry
        else:
            entry = CurrentEntry(current, ext, inn, lineno, "%s pin %s" % (ref, pin), note)
            key = (key_ref, pin.upper())
            if key in ts.pin_entries:
                ts.warnings.append("Line %d: %s already defined on line %d - later entry used" % (
                    lineno, entry.label, ts.pin_entries[key].line))
            ts.pin_entries[key] = entry
    elif block.kind == "net":
        net = raw("net")
        if not net:
            raise TableError("Net must not be empty")
        entry = CurrentEntry(current, ext, inn, lineno, "net %s" % net, note)
        if WILDCARD_CHARS & set(net):
            ts.net_patterns.append((net.lstrip("/").upper(), entry))
        else:
            key = _net_key(net)
            if key in ts.net_entries:
                ts.warnings.append("Line %d: %s already defined on line %d - later entry used" % (
                    lineno, entry.label, ts.net_entries[key].line))
            ts.net_entries[key] = entry
    else:  # lookup
        if current is None:
            raise TableError("lookup row needs a current value")
        if ext is None and inn is None:
            raise TableError("lookup row needs at least one width value")
        ts.lookup_rows.append(LookupRow(current, ext, inn, num("copper_oz"), num("temp_rise"), lineno))
    block.rows += 1


def _check_monotonic(ts: TableSet) -> None:
    groups: Dict[Tuple, List[LookupRow]] = {}
    for r in ts.lookup_rows:
        groups.setdefault((r.copper_oz, r.temp_rise_c), []).append(r)
    for (oz, dt), rows in groups.items():
        for attr, name in (("width_ext_mm", "outer"), ("width_int_mm", "inner")):
            pts = sorted((r.current_a, getattr(r, attr), r.line) for r in rows
                         if getattr(r, attr) is not None)
            for (i0, w0, l0), (i1, w1, l1) in zip(pts, pts[1:]):
                if abs(i0 - i1) < EPS:
                    ts.warnings.append("Lines %d/%d: duplicate current %g A (%s) - line %d used" % (
                        l0, l1, i0, name, max(l0, l1)))
                elif w1 + EPS < w0:
                    ts.warnings.append("Line %d: %s width %g mm at %g A is smaller than %g mm at %g A "
                                       "(line %d) - table is not monotonic" % (l1, name, w1, i1, w0, i0, l0))


def parse_table_text(text: Optional[str]) -> TableSet:
    """Parse CSV text into a TableSet. Never raises for bad content; problems
    are reported in TableSet.errors / TableSet.warnings."""
    ts = TableSet()
    text = (text or "").replace("﻿", "")
    lines = text.splitlines()

    delimiter = None
    for i, line in enumerate(lines):            # Excel "sep=;" hint on the first real line
        s = line.strip()
        if not s:
            continue
        m = re.match(r'^"?sep=(.)"?[;,\t|]*$', s, re.IGNORECASE)
        if m:
            delimiter = m.group(1)
            lines[i] = ""
        break
    ts.delimiter = delimiter or detect_delimiter(lines)

    block: Optional[_Block] = None
    orphans: List[int] = []

    def flush_orphans():
        if orphans:
            ts.errors.append("Line%s %s: %d data row(s) without a valid header row were skipped" % (
                "s" if len(orphans) > 1 else "",
                ("%d-%d" % (orphans[0], orphans[-1])) if len(orphans) > 1 else orphans[0],
                len(orphans)))
            del orphans[:]

    for lineno, line in enumerate(lines, start=1):
        s = line.strip()
        if not s or s.startswith(COMMENT_PREFIXES):
            continue
        cells = _split(line, ts.delimiter)
        while cells and not cells[-1]:
            cells.pop()
        if not cells:
            continue                             # e.g. ";;;" rows exported by Excel
        if not any(_looks_numeric(c) for c in cells if c):
            # Text-only row: a new header - or, inside a block, a data row with a
            # typo / missing number (e.g. "GND,abc") that must not end the block.
            warnings_before = len(ts.warnings)
            new_block, err = _try_header(cells, lineno, ts)
            if new_block is not None:
                flush_orphans()
                block = new_block
                ts.blocks.append(block)
                continue
            del ts.warnings[warnings_before:]
            if block is None:
                flush_orphans()
                ts.errors.append("Line %d: %s" % (lineno, err))
                continue
            # fall through: treat as a data row of the current block
        if block is None:
            orphans.append(lineno)
            continue
        try:
            _ingest_row(ts, block, cells, lineno)
        except TableError as exc:
            ts.errors.append("Line %d: %s" % (lineno, exc))
    flush_orphans()

    for b in ts.blocks:
        if b.rows == 0:
            ts.warnings.append("Line %d: header has no data rows" % b.line)
    _check_monotonic(ts)
    if not ts.blocks and text.strip():
        ts.errors.append("No header row found. See sample_table.csv for the supported formats.")
    return ts


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
def _net_key(net: str) -> str:
    return net.strip().lstrip("/").upper()


def _net_variants(net: str) -> List[str]:
    """'/power/+48V' -> ['POWER/+48V', '+48V'] so CSV may use either form."""
    full = _net_key(net)
    base = full.rsplit("/", 1)[-1] if "/" in full else full
    out = []
    for v in (full, base):
        if v and v not in out:
            out.append(v)
    return out


@dataclass
class CurrentMatch:
    entry: CurrentEntry
    source: str


def find_current(tables: TableSet, ref: str = "", pin: str = "", net: str = "") -> Optional[CurrentMatch]:
    """Priority: Ref+Pin > Ref (all pins) > exact Net > Net pattern."""
    if ref and pin:
        e = tables.pin_entries.get((ref.upper(), str(pin).upper()))
        if e:
            return CurrentMatch(e, "Ref+Pin")
    if ref:
        e = tables.ref_entries.get(ref.upper())
        if e:
            return CurrentMatch(e, "Ref (all pins)")
    if net:
        variants = _net_variants(net)
        for v in variants:
            e = tables.net_entries.get(v)
            if e:
                return CurrentMatch(e, "Net")
        for pattern, e in tables.net_patterns:
            if any(fnmatch.fnmatchcase(v, pattern) for v in variants):
                return CurrentMatch(e, "Net pattern")
    return None


# ---------------------------------------------------------------------------
# Width calculation
# ---------------------------------------------------------------------------
def ipc2221_width_mm(current_a: float, temp_rise_c: float, copper_oz: float,
                     external: bool = True) -> float:
    """IPC-2221: I = k * dT^0.44 * A^0.725  (A in mil^2, k = 0.048 ext / 0.024 int)."""
    if current_a <= 0:
        return 0.0
    if temp_rise_c <= 0 or copper_oz <= 0:
        raise ValueError("temperature rise and copper weight must be > 0")
    k = IPC2221_K_EXTERNAL if external else IPC2221_K_INTERNAL
    area_mil2 = (current_a / (k * temp_rise_c ** 0.44)) ** (1.0 / 0.725)
    return mil_to_mm(area_mil2 / (copper_oz * MIL_PER_OZ))


def interpolate_width(points: List[Tuple[float, float]], current: float,
                      mode: str = "linear") -> Tuple[Optional[float], str]:
    """Width from sorted (current, width) points. Returns (None, reason) when
    the current is above the table range (caller falls back to IPC-2221)."""
    if not points:
        return None, "no table rows"
    i_first, w_first = points[0]
    if current <= i_first + EPS:
        if abs(current - i_first) <= EPS:
            return w_first, "exact row %g A" % i_first
        return w_first, "below first row (%g A) - first row used" % i_first
    i_last = points[-1][0]
    if current > i_last + EPS:
        return None, "%g A is above the table maximum (%g A)" % (current, i_last)
    for (i0, w0), (i1, w1) in zip(points, points[1:]):
        if abs(current - i1) <= EPS:
            return w1, "exact row %g A" % i1
        if i0 < current < i1:
            if mode == "step_up":
                return w1, "rounded up to the %g A row" % i1
            t = (current - i0) / (i1 - i0)
            return w0 + t * (w1 - w0), "interpolated %g-%g A" % (i0, i1)
    return None, "lookup failed"


@dataclass
class Settings:
    copper_oz_outer: float = 1.0
    copper_oz_inner: float = 1.0
    temp_rise_c: float = 10.0
    current_factor: float = 1.0
    min_width_mm: float = 0.15
    round_step_mm: float = 0.05
    interpolation: str = "linear"          # "linear" | "step_up"
    auto_follow: bool = True
    netclass_prefix: str = "TW_"
    last_import_dir: str = ""
    auto_apply: bool = False               # set routing width when a pad is selected
    auto_layer: str = "outer"              # "outer" | "inner" width used by auto_apply
    overview_only_matched: bool = True     # Board overview: hide nets without current

    _LIMITS = {
        "copper_oz_outer": (0.1, 10.0), "copper_oz_inner": (0.1, 10.0),
        "temp_rise_c": (1.0, 200.0), "current_factor": (0.1, 10.0),
        "min_width_mm": (0.0, 50.0), "round_step_mm": (0.0, 5.0),
    }

    @classmethod
    def from_dict(cls, data) -> "Settings":
        s = cls()
        if not isinstance(data, dict):
            return s
        for f in fields(cls):
            if f.name not in data:
                continue
            default, value = getattr(s, f.name), data[f.name]
            try:
                if isinstance(default, bool):
                    value = bool(value)
                elif isinstance(default, float):
                    value = float(value)
                elif isinstance(default, str):
                    value = str(value)
            except (TypeError, ValueError):
                continue
            setattr(s, f.name, value)
        s.validate()
        return s

    def validate(self) -> None:
        for name, (lo, hi) in self._LIMITS.items():
            v = getattr(self, name)
            if math.isnan(v):
                v = getattr(Settings, name)
            setattr(self, name, min(max(v, lo), hi))
        if self.interpolation not in ("linear", "step_up"):
            self.interpolation = "linear"
        if self.auto_layer not in ("outer", "inner"):
            self.auto_layer = "outer"

    def to_dict(self) -> dict:
        return asdict(self)


def finalize_width(width_mm: float, settings: Settings) -> float:
    """Apply the minimum width and round UP to the configured step."""
    w = max(width_mm, settings.min_width_mm)
    step = settings.round_step_mm
    if step > 0:
        w = math.ceil(w / step - 1e-6) * step
    return round(w, 6)


@dataclass
class LayerResult:
    width_mm: Optional[float]
    method: str


@dataclass
class Recommendation:
    current_a: Optional[float]
    design_current_a: Optional[float]
    current_source: str
    outer: LayerResult
    inner: LayerResult
    notes: List[str] = field(default_factory=list)
    matched: bool = False

    def summary_text(self, ref: str = "", value: str = "", pin: str = "", net: str = "") -> str:
        def fmt(r: LayerResult) -> str:
            if r.width_mm is None:
                return "-  (%s)" % r.method
            return "%.3f mm / %.1f mil  (%s)" % (r.width_mm, mm_to_mil(r.width_mm), r.method)
        lines = [
            "Component : %s %s" % (ref or "-", ("(%s)" % value) if value else ""),
            "Pin       : %s" % (pin or "-"),
            "Net       : %s" % (net or "-"),
            "Current   : %s" % ("-" if self.current_a is None else "%g A" % self.current_a),
            "Source    : %s" % self.current_source,
            "Outer     : %s" % fmt(self.outer),
            "Inner     : %s" % fmt(self.inner),
        ]
        lines.extend("Note      : %s" % n for n in self.notes)
        return "\n".join(lines)


def _layer_width(tables: TableSet, settings: Settings, design_current: Optional[float],
                 external: bool, override: Optional[float], override_label: str) -> LayerResult:
    if override is not None:
        return LayerResult(round(override, 6), override_label)
    if design_current is None:
        return LayerResult(None, "no current and no width for this layer")
    if design_current <= 0:
        return LayerResult(finalize_width(0.0, settings), "0 A - minimum width")
    oz = settings.copper_oz_outer if external else settings.copper_oz_inner
    points, reason = tables.lookup_points(external, oz, settings.temp_rise_c)
    width, how = interpolate_width(points, design_current, settings.interpolation) if points \
        else (None, reason)
    if width is None:
        width = ipc2221_width_mm(design_current, settings.temp_rise_c, oz, external)
        method = "IPC-2221, %g oz, dT %g C (%s)" % (oz, settings.temp_rise_c, how)
    else:
        method = "table: %s" % how
    final = finalize_width(width, settings)
    if abs(final - width) > 1e-6:
        method += "; raw %.3f mm" % width
    return LayerResult(final, method)


def compute_recommendation(tables: TableSet, settings: Settings, ref: str = "", pin: str = "",
                           net: str = "", manual_current: Optional[float] = None,
                           edit: Optional["Override"] = None) -> Recommendation:
    """Full pipeline: match current -> apply board edits -> factor -> width per layer.

    Priority for the current: manual entry > board edit (overview table) > CSV.
    Priority for widths:     board edit > CSV width override > lookup > IPC-2221.
    """
    notes: List[str] = []
    match = find_current(tables, ref, pin, net)
    current: Optional[float] = None
    source = ""
    ext_override = int_override = None
    ext_label = int_label = ""
    if match:
        e = match.entry
        current = e.current_a
        source = "%s: %s (line %d)" % (match.source, e.label, e.line)
        if e.width_ext_mm is not None:
            ext_override, ext_label = e.width_ext_mm, "CSV width override (line %d)" % e.line
        if e.width_int_mm is not None:
            int_override, int_label = e.width_int_mm, "CSV width override (line %d)" % e.line
        if e.note:
            notes.append(e.note)
    if edit is not None:
        if edit.current_a is not None:
            if match and match.entry.current_a is not None:
                notes.append("CSV current %g A replaced by edited value" % match.entry.current_a)
            current, source = edit.current_a, "edited in Board overview"
        if edit.outer_mm is not None:
            ext_override, ext_label = edit.outer_mm, "edited in Board overview"
        if edit.inner_mm is not None:
            int_override, int_label = edit.inner_mm, "edited in Board overview"
    if manual_current is not None:
        if current is not None:
            notes.append("%s ignored - manual current is set" % source)
        current, source = manual_current, "manual entry"

    if current is None and ext_override is None and int_override is None:
        return Recommendation(None, None, "no entry for this pin/net in the CSV table",
                              LayerResult(None, "-"), LayerResult(None, "-"),
                              ["Add the Ref+Pin or Net to the current table, enter a current in "
                               "the Board overview, or set a manual current."])

    design = None
    if current is not None:
        design = current * settings.current_factor
        if abs(settings.current_factor - 1.0) > 1e-9:
            notes.append("Design current = %g A x %g = %g A" % (current, settings.current_factor, design))
        if design > IPC2221_MAX_CURRENT_A:
            notes.append("%g A exceeds the IPC-2221 chart range (35 A): verify with IPC-2152 data "
                         "or a thermal simulation, consider copper pours / busbars." % design)
    outer = _layer_width(tables, settings, design, True, ext_override, ext_label)
    inner = _layer_width(tables, settings, design, False, int_override, int_label)
    return Recommendation(current, design, source or "-", outer, inner, notes, matched=True)


# ---------------------------------------------------------------------------
# Board edits (values typed into the Board overview table, stored per board)
# ---------------------------------------------------------------------------
@dataclass
class Override:
    current_a: Optional[float] = None
    outer_mm: Optional[float] = None
    inner_mm: Optional[float] = None

    FIELDS = ("current_a", "outer_mm", "inner_mm")

    def is_empty(self) -> bool:
        return all(getattr(self, f) is None for f in self.FIELDS)

    def merged_over(self, base: Optional["Override"]) -> "Override":
        """Fields set here win; missing fields are taken from base."""
        if base is None:
            return Override(self.current_a, self.outer_mm, self.inner_mm)
        return Override(*[getattr(self, f) if getattr(self, f) is not None else getattr(base, f)
                          for f in self.FIELDS])


class BoardOverrides:
    """Edits keyed by 'net:<NET>', 'ref:<REF>' (all pins) or 'pin:<REF>:<PIN>'."""

    def __init__(self, items: Optional[Dict[str, Override]] = None):
        self.items: Dict[str, Override] = dict(items or {})

    @staticmethod
    def key_net(net: str) -> str:
        return "net:" + _net_key(net)

    @staticmethod
    def key_ref(ref: str) -> str:
        return "ref:" + ref.strip().upper()

    @staticmethod
    def key_pin(ref: str, pin: str) -> str:
        return "pin:%s:%s" % (ref.strip().upper(), str(pin).strip().upper())

    def get(self, key: str) -> Optional[Override]:
        return self.items.get(key)

    def set_field(self, key: str, field_name: str, value: Optional[float]) -> None:
        if field_name not in Override.FIELDS:
            raise KeyError(field_name)
        ov = self.items.get(key) or Override()
        setattr(ov, field_name, value)
        if ov.is_empty():
            self.items.pop(key, None)
        else:
            self.items[key] = ov

    def clear(self, key: str) -> None:
        self.items.pop(key, None)

    def for_item(self, ref: str = "", pin: str = "", net: str = "") -> Optional[Override]:
        """Merged edit for a pad: pin edit > ref (all pins) edit > net edit, per field."""
        result: Optional[Override] = None
        for key in ([self.key_net(net)] if net else []) + \
                   ([self.key_ref(ref)] if ref else []) + \
                   ([self.key_pin(ref, pin)] if ref and pin else []):
            ov = self.items.get(key)
            if ov is not None:
                result = ov.merged_over(result)
        return result

    def to_dict(self) -> dict:
        return {k: {f: getattr(v, f) for f in Override.FIELDS if getattr(v, f) is not None}
                for k, v in sorted(self.items.items())}

    @classmethod
    def from_dict(cls, data) -> "BoardOverrides":
        items: Dict[str, Override] = {}
        if isinstance(data, dict):
            for k, v in data.items():
                if not isinstance(v, dict):
                    continue
                ov = Override()
                for f in Override.FIELDS:
                    try:
                        val = v.get(f)
                        setattr(ov, f, None if val is None else float(val))
                    except (TypeError, ValueError):
                        pass
                if not ov.is_empty():
                    items[str(k)] = ov
        return cls(items)


# ---------------------------------------------------------------------------
# File I/O and persistence
# ---------------------------------------------------------------------------
def decode_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for enc in ("utf-8-sig", "cp1250", "cp1252"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1")            # never fails


def read_text_file(path: str, max_bytes: int = MAX_FILE_BYTES) -> str:
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise TableError("File is larger than %d MB - is this really a current table?"
                         % (max_bytes // (1024 * 1024)))
    return decode_bytes(raw)


def _atomic_write(path: str, text: str) -> None:
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    """Persists the CSV text and settings in a directory (KiCad user config)."""
    CSV_NAME = "current_table.csv"
    SETTINGS_NAME = "settings.json"

    def __init__(self, directory: str):
        self.directory = directory

    @property
    def csv_path(self) -> str:
        return os.path.join(self.directory, self.CSV_NAME)

    @property
    def settings_path(self) -> str:
        return os.path.join(self.directory, self.SETTINGS_NAME)

    def load_settings(self) -> Settings:
        try:
            with open(self.settings_path, "r", encoding="utf-8") as fh:
                return Settings.from_dict(json.load(fh))
        except (OSError, ValueError):
            return Settings()

    def save_settings(self, settings: Settings) -> None:
        settings.validate()
        _atomic_write(self.settings_path, json.dumps(settings.to_dict(), indent=2))

    def load_csv_text(self) -> str:
        try:
            return read_text_file(self.csv_path)
        except (OSError, TableError):
            return ""

    OVERRIDES_NAME = "board_overrides.json"

    @property
    def overrides_path(self) -> str:
        return os.path.join(self.directory, self.OVERRIDES_NAME)

    @staticmethod
    def board_key(board_path: str) -> str:
        if not board_path:
            return "<unsaved board>"
        return os.path.normcase(os.path.abspath(board_path))

    def _load_all_overrides(self) -> dict:
        try:
            with open(self.overrides_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def load_overrides(self, board_path: str) -> BoardOverrides:
        return BoardOverrides.from_dict(self._load_all_overrides().get(self.board_key(board_path)))

    def save_overrides(self, board_path: str, overrides: BoardOverrides) -> None:
        data = self._load_all_overrides()
        key = self.board_key(board_path)
        if overrides.items:
            data[key] = overrides.to_dict()
        else:
            data.pop(key, None)
        _atomic_write(self.overrides_path, json.dumps(data, indent=2, sort_keys=True))

    def save_csv_text(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if text and not text.endswith("\n"):
            text += "\n"
        _atomic_write(self.csv_path, text)
