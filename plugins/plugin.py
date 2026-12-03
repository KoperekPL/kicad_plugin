# -*- coding: utf-8 -*-
"""
plugin.py - "Trace Width from CSV" ActionPlugin for the KiCad PCB Editor.

Select a pad (or a footprint, or a track) in the PCB Editor and run the plugin.
It looks up the expected current for that Ref+Pin / Net in a CSV table you
provide and shows the recommended trace width for outer and inner layers,
with one-click "set routing width" (then press X) and "create netclass".

The window is MODELESS: keep it open and click other pads. It follows the
selection automatically (or press "Refresh"). Running the plugin again only
brings the existing window to the front.

KiCad support: 7.0, 8.0, 9.0 and 10.0 through the SWIG "pcbnew" bindings.
SWIG bindings are deprecated since KiCad 9 and still shipped in KiCad 10;
KiCad 11 removes them (an IPC-API port will be needed there).
Everything version specific is in the "KiCad compatibility layer" section.
"""
from __future__ import annotations

import os
import re
import traceback

import pcbnew
import wx

try:
    from . import csv_parser as cp
except ImportError:  # allows "import plugin" when the folder is on sys.path
    import csv_parser as cp  # type: ignore

PLUGIN_NAME = "Trace Width from CSV"
PLUGIN_VERSION = "1.0.0"
PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_CSV = os.path.join(PLUGIN_DIR, "sample_table.csv")
ICON_FILE = os.path.join(PLUGIN_DIR, "icon.png")
ICON_DARK_FILE = os.path.join(PLUGIN_DIR, "icon_dark.png")
CONFIG_SUBDIR = "trace_width_from_csv"

_WINDOW = None  # the single modeless window instance


# ===========================================================================
# KiCad compatibility layer (7.0 / 8.0 / 9.0 / 10.0)
# ===========================================================================
def kicad_version() -> tuple:
    """(major, minor) of the running KiCad, (0, 0) if unknown."""
    for name in ("GetMajorMinorPatchVersion", "GetMajorMinorVersion", "GetBuildVersion", "Version"):
        fn = getattr(pcbnew, name, None)
        if fn is None:
            continue
        try:
            m = re.search(r"(\d+)\.(\d+)", str(fn()))
        except Exception:
            continue
        if m:
            return int(m.group(1)), int(m.group(2))
    return 0, 0


def from_mm(mm: float) -> int:
    try:
        return int(pcbnew.FromMM(float(mm)))
    except Exception:
        return int(round(float(mm) * 1000000))   # PCB internal unit = 1 nm


def to_mm(iu) -> float:
    try:
        return float(pcbnew.ToMM(iu))
    except Exception:
        return float(iu) / 1000000.0


def user_config_dir() -> str:
    """<KiCad user settings path>/trace_width_from_csv (e.g. ~/.config/kicad/10.0/...)."""
    base = None
    getters = (
        lambda: pcbnew.SETTINGS_MANAGER.GetUserSettingsPath(),     # KiCad 7+ (static method)
        lambda: pcbnew.SETTINGS_MANAGER_GetUserSettingsPath(),     # older SWIG flat function
        lambda: pcbnew.SETTINGS_MANAGER().GetUserSettingsPath(),
    )
    for getter in getters:
        try:
            base = str(getter())
        except Exception:
            base = None
        if base:
            break
    if not base:
        try:
            base = wx.StandardPaths.Get().GetUserConfigDir()
        except Exception:
            base = os.path.expanduser("~")
    return os.path.join(base, CONFIG_SUBDIR)


def find_pcb_frame():
    win = wx.FindWindowByName("PcbFrame")
    if win:
        return win
    for w in wx.GetTopLevelWindows():
        try:
            if w.GetName() == "PcbFrame" or "PCB Editor" in w.GetTitle():
                return w
        except Exception:
            pass
    return None


def _cast(item):
    """Downcast a SWIG BOARD_ITEM / EDA_ITEM to its concrete class (PAD, FOOTPRINT...)."""
    if item is None:
        return None
    for fn in (lambda i: i.Cast(), lambda i: pcbnew.Cast_to_BOARD_ITEM(i).Cast()):
        try:
            c = fn(item)
            if c is not None:
                return c
        except Exception:
            continue
    return item


def _isinstance(item, *class_names) -> bool:
    for n in class_names:
        cls = getattr(pcbnew, n, None)
        if cls is not None and isinstance(item, cls):
            return True
    return False


def is_pad(item) -> bool:
    return _isinstance(item, "PAD", "D_PAD")


def is_footprint(item) -> bool:
    return _isinstance(item, "FOOTPRINT", "MODULE")


def is_track(item) -> bool:
    return _isinstance(item, "PCB_TRACK", "PCB_ARC", "PCB_VIA", "TRACK", "VIA")


def _uuid(item) -> str:
    try:
        return str(item.m_Uuid.AsString())
    except Exception:
        return "id%x" % id(item)


def get_selected_items(board) -> list:
    """Selected board items. Uses pcbnew.GetCurrentSelection() (KiCad 7+);
    falls back to scanning IsSelected() flags."""
    getter = getattr(pcbnew, "GetCurrentSelection", None)
    if getter is not None:
        try:
            return [_cast(i) for i in getter()]
        except Exception:
            pass
    items = []
    for fp in board.GetFootprints():
        if fp.IsSelected():
            items.append(fp)
        for pad in fp.Pads():
            if pad.IsSelected():
                items.append(pad)
    for t in board.GetTracks():
        if t.IsSelected():
            items.append(_cast(t))
    return items


def _parent_footprint(pad):
    for name in ("GetParentFootprint", "GetParent"):
        fn = getattr(pad, name, None)
        if fn is None:
            continue
        try:
            fp = fn()
        except Exception:
            continue
        if fp is not None:
            return _cast(fp)
    return None


def describe_pad(pad) -> dict:
    fp = _parent_footprint(pad)
    number = ""
    for name in ("GetNumber", "GetName", "GetPadName"):     # GetNumber: KiCad 6+
        fn = getattr(pad, name, None)
        if fn is not None:
            try:
                number = str(fn())
                break
            except Exception:
                continue
    pin_function = ""
    try:
        pin_function = str(pad.GetPinFunction())
    except Exception:
        pass
    return {
        "kind": "pad",
        "ref": str(fp.GetReference()) if fp is not None else "",
        "value": str(fp.GetValue()) if fp is not None else "",
        "pin": number,
        "pin_function": pin_function,
        "net": str(pad.GetNetname() or ""),
        "uuid": _uuid(pad),
        "fp_uuid": _uuid(fp) if fp is not None else "",
    }


def _natural_key(text: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", text or "")]


def analyse_selection(board):
    """Return (candidates, message, level). candidates: list of pad/net info dicts."""
    items = get_selected_items(board)
    fps = [i for i in items if is_footprint(i)]
    fp_ids = {_uuid(f) for f in fps}
    # Selecting a footprint flags its child pads as selected too; ignore those.
    pads = [describe_pad(p) for p in items if is_pad(p)]
    pads = [p for p in pads if p["fp_uuid"] not in fp_ids]
    tracks = [i for i in items if is_track(i)]
    pads.sort(key=lambda p: (p["ref"], _natural_key(p["pin"])))

    if len(pads) == 1:
        return pads, "", "ok"
    if len(pads) > 1:
        return pads, ("%d pads are selected - choose the one to inspect in the list below. "
                      "(Tip: select a single pad.)" % len(pads)), "warn"
    if len(fps) == 1:
        fp = fps[0]
        fp_pads = [describe_pad(p) for p in fp.Pads()]
        fp_pads = [p for p in fp_pads if p["pin"] or p["net"]]
        fp_pads.sort(key=lambda p: _natural_key(p["pin"]))
        if not fp_pads:
            return [], "Footprint %s has no electrical pads." % fp.GetReference(), "error"
        return fp_pads, ("Footprint %s selected - choose a pad below. Tip: enable 'Pads' in the "
                         "Selection Filter to click pads directly." % fp.GetReference()), "info"
    if len(fps) > 1:
        return [], ("%d footprints are selected. Select ONE pad (or one footprint) and press Refresh."
                    % len(fps)), "error"
    if tracks:
        nets = sorted({str(t.GetNetname()) for t in tracks if t.GetNetname()})
        if len(nets) == 1:
            return ([{"kind": "net", "ref": "", "value": "", "pin": "", "pin_function": "",
                      "net": nets[0], "uuid": "net:" + nets[0], "fp_uuid": ""}],
                    "Track/via selected - matching by its net only.", "info")
        return [], "Selected tracks belong to %d different nets - select one pad." % len(nets), "error"
    return [], ("Nothing usable is selected. Click a component pad in the PCB Editor "
                "(enable 'Pads' in the Selection Filter), then press Refresh."), "error"


def selection_signature(board):
    try:
        items = get_selected_items(board)
        return (str(board.GetFileName()),) + tuple(sorted(_uuid(i) for i in items))
    except Exception:
        return None


def set_routing_track_width(board, width_mm: float) -> str:
    """Add width to the predefined track widths and make it the active routing width.

    m_TrackWidthList[0] is reserved for the netclass width, so the new value
    is inserted (sorted) after it and selected with SetTrackWidthIndex().
    """
    width_iu = from_mm(width_mm)
    bds = board.GetDesignSettings()
    vec = bds.m_TrackWidthList
    values = [int(v) for v in vec]
    head = values[:1] if values else [0]
    rest = sorted({v for v in values[1:] if v > 0} | {width_iu})
    new = head + rest
    if new != values:
        vec.clear()
        for v in new:
            vec.append(v)
    index = 1 + rest.index(width_iu)
    fn = getattr(bds, "UseCustomTrackViaSize", None)
    if fn is not None:
        try:
            fn(False)                       # use the list entry, not the custom size
        except Exception:
            pass
    bds.SetTrackWidthIndex(int(index))       # unsigned in 7-9, int in 10
    actual = None
    try:
        actual = to_mm(bds.GetCurrentTrackWidth())
    except Exception:
        pass
    try:
        pcbnew.Refresh()
    except Exception:
        pass
    msg = ("Routing width set to %.3f mm (%.1f mil), predefined size #%d. Press X to route. "
           "Save the board to keep the new predefined width."
           % (width_mm, cp.mm_to_mil(width_mm), index))
    if actual is not None and abs(actual - to_mm(width_iu)) > 1e-6:
        msg += (" Warning: KiCad reports the current width as %.3f mm - check the track-width "
                "drop-down on the toolbar." % actual)
    return msg


# ---- netclass helpers (APIs differ between 7/8 and 9/10) -------------------
def _get_netclass(ns, name):
    try:                                                 # KiCad 9 / 10
        if ns.HasNetclass(name):
            return ns.GetNetClassByName(name)
        return None
    except Exception:
        pass
    for getter in (lambda: ns.m_NetClasses, lambda: ns.GetNetclasses()):   # 7 / 8
        try:
            m = getter()
            if name in m:
                return m[name]
            return None
        except Exception:
            continue
    return None


def _add_netclass(ns, name, nc) -> bool:
    attempts = (
        lambda: ns.SetNetclass(name, nc),               # KiCad 9 / 10
        lambda: ns.m_NetClasses.__setitem__(name, nc),  # KiCad 7 / 8
    )
    for a in attempts:
        try:
            a()
        except Exception:
            continue
        if _get_netclass(ns, name) is not None:
            return True
    return False


def _assign_net(ns, net_name, class_name) -> bool:
    attempts = (
        lambda: ns.SetNetclassPatternAssignment(net_name, class_name),           # KiCad 9 / 10
        lambda: ns.m_NetClassLabelAssignments.__setitem__(net_name, class_name),  # 7 / 8
    )
    for a in attempts:
        try:
            a()
            return True
        except Exception:
            continue
    return False


def create_or_update_netclass(board, class_name: str, width_mm: float, net_name: str):
    """Best-effort netclass creation + net assignment. Returns (ok, message)."""
    width_iu = from_mm(width_mm)
    bds = board.GetDesignSettings()
    ns = bds.m_NetSettings
    nc = _get_netclass(ns, class_name)
    created = nc is None
    if created:
        nc = pcbnew.NETCLASS(class_name)
    nc.SetTrackWidth(width_iu)
    if created and not _add_netclass(ns, class_name, nc):
        return False, "This KiCad version did not accept a new netclass from Python."
    assigned = _assign_net(ns, net_name, class_name)
    for fn in (lambda: ns.ClearAllCaches(), lambda: ns.RecomputeEffectiveNetclasses(),
               lambda: board.SynchronizeNetsAndNetClasses(False)):
        try:
            fn()
        except Exception:
            pass
    effective = None
    try:
        net = board.FindNet(net_name)
        enc = net.GetNetClass() if net is not None else None
        if enc is not None:
            effective = (str(enc.GetName()), to_mm(enc.GetTrackWidth()))
    except Exception:
        pass
    try:
        pcbnew.Refresh()
    except Exception:
        pass
    verb = "Created" if created else "Updated"
    if effective and abs(effective[1] - to_mm(width_iu)) < 1e-6:
        return True, ("%s netclass '%s' (track %.3f mm) and assigned net '%s' (effective class: %s). "
                      "Save the board to keep it." % (verb, class_name, width_mm, net_name, effective[0]))
    if assigned:
        return True, ("%s netclass '%s' (track %.3f mm) and added assignment for '%s'. Check "
                      "File > Board Setup > Net Classes, then save the board."
                      % (verb, class_name, width_mm, net_name))
    return False, ("%s netclass '%s' but could not assign net '%s' from Python on this KiCad version."
                   % (verb, class_name, net_name))


def copy_to_clipboard(text: str) -> bool:
    if wx.TheClipboard.Open():
        try:
            return bool(wx.TheClipboard.SetData(wx.TextDataObject(text)))
        finally:
            wx.TheClipboard.Close()
    return False


def _sanitize_class_name(net: str, prefix: str) -> str:
    base = re.sub(r"[^A-Za-z0-9_+\-.]", "_", net.strip().lstrip("/")) or "NET"
    return (prefix or "") + base


# ===========================================================================
# UI
# ===========================================================================
class NetclassDialog(wx.Dialog):
    """Asks for the netclass name and which recommended width to use."""

    def __init__(self, parent, net, default_name, outer_mm, inner_mm):
        super().__init__(parent, title="Create / update netclass",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self._widths = []
        labels = []
        if inner_mm is not None:
            self._widths.append(inner_mm)
            labels.append("Inner-layer width: %.3f mm (%.1f mil) - safe on every layer"
                          % (inner_mm, cp.mm_to_mil(inner_mm)))
        if outer_mm is not None:
            self._widths.append(outer_mm)
            labels.append("Outer-layer width: %.3f mm (%.1f mil) - only if routed on outer layers"
                          % (outer_mm, cp.mm_to_mil(outer_mm)))
        s = wx.BoxSizer(wx.VERTICAL)
        info = wx.StaticText(self, label=("A netclass has ONE track width for all layers.\n"
                                          "Net '%s' will be assigned to it by an exact-name pattern." % net))
        s.Add(info, 0, wx.ALL, 10)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticText(self, label="Netclass name:"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.txt_name = wx.TextCtrl(self, value=default_name)
        row.Add(self.txt_name, 1)
        s.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        self.radio = wx.RadioBox(self, label="Track width", choices=labels, majorDimension=1,
                                 style=wx.RA_SPECIFY_COLS)
        s.Add(self.radio, 0, wx.EXPAND | wx.ALL, 10)
        btns = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        s.Add(btns, 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizerAndFit(s)
        self.SetMinSize(self.GetSize())
        self.Bind(wx.EVT_BUTTON, self._on_ok, id=wx.ID_OK)

    def _on_ok(self, evt):
        if not self.txt_name.GetValue().strip():
            wx.MessageBox("Enter a netclass name.", PLUGIN_NAME, wx.OK | wx.ICON_WARNING, self)
            return
        evt.Skip()

    def values(self):
        return self.txt_name.GetValue().strip(), self._widths[self.radio.GetSelection()]


class TraceWidthWindow(wx.Dialog):
    """Modeless main window: Inspect / Current table / Settings tabs."""

    FOLLOW_INTERVAL_MS = 400
    FALLBACK_INTERVAL_MS = 1000

    def __init__(self, parent):
        super().__init__(parent, title="%s  v%s" % (PLUGIN_NAME, PLUGIN_VERSION),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.kicad_ver = kicad_version()
        self.store = cp.Store(user_config_dir())
        self.settings = self.store.load_settings()
        self.saved_csv_text = self.store.load_csv_text()
        self.tables = cp.parse_table_text(self.saved_csv_text)
        self.table_dirty = False
        self.candidates = []
        self.info = None
        self.rec = None
        self._sel_sig = None
        self._loading = False

        root = wx.BoxSizer(wx.VERTICAL)
        self.notebook = wx.Notebook(self)
        self.notebook.AddPage(self._build_inspect_page(self.notebook), "Inspect")
        self.notebook.AddPage(self._build_table_page(self.notebook), "Current table")
        self.notebook.AddPage(self._build_settings_page(self.notebook), "Settings")
        root.Add(self.notebook, 1, wx.EXPAND | wx.ALL, 6)

        bottom = wx.BoxSizer(wx.HORIZONTAL)
        ver = "%d.%d" % self.kicad_ver if self.kicad_ver != (0, 0) else "?"
        bottom.Add(wx.StaticText(self, label="KiCad %s" % ver), 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        bottom.AddStretchSpacer()
        btn_close = wx.Button(self, wx.ID_CLOSE, "Close")
        bottom.Add(btn_close, 0, wx.ALL, 6)
        root.Add(bottom, 0, wx.EXPAND)
        self.SetSizer(root)
        root.Fit(self)
        self.SetMinSize(wx.Size(560, 520))
        self.SetSize(wx.Size(max(self.GetSize().width, 640), max(self.GetSize().height, 620)))
        self.CentreOnParent()

        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_timer, self.timer)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Bind(wx.EVT_ACTIVATE, self._on_activate)
        btn_close.Bind(wx.EVT_BUTTON, lambda e: self.Close())
        self.Bind(wx.EVT_WINDOW_DESTROY, self._on_destroy)

        self._load_settings_into_controls()
        self.txt_csv.ChangeValue(self.saved_csv_text)
        self._show_table_report()
        self.refresh_from_selection()
        self._update_timer()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _bold(ctrl, larger=0):
        f = ctrl.GetFont()
        f.SetWeight(wx.FONTWEIGHT_BOLD)
        if larger:
            f.SetPointSize(f.GetPointSize() + larger)
        ctrl.SetFont(f)
        return ctrl

    def _value(self, parent, grid, caption, bold=False, larger=0):
        grid.Add(wx.StaticText(parent, label=caption), 0, wx.ALIGN_CENTER_VERTICAL)
        val = wx.StaticText(parent, label="-")
        if bold:
            self._bold(val, larger)
        grid.Add(val, 1, wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)
        return val

    def _set_status(self, msg, level="info"):
        colours = {"ok": wx.Colour(0x1B, 0x7F, 0x3B), "info": wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT),
                   "warn": wx.Colour(0xC0, 0x70, 0x00), "error": wx.Colour(0xC6, 0x28, 0x28)}
        self.lbl_status.SetForegroundColour(colours.get(level, colours["info"]))
        self.lbl_status.SetLabel(msg or "")
        self.lbl_status.Wrap(max(300, self.GetClientSize().width - 40))
        self.page_inspect.Layout()

    # ------------------------------------------------------------------ pages
    def _build_inspect_page(self, nb):
        p = self.page_inspect = wx.Panel(nb)
        s = wx.BoxSizer(wx.VERTICAL)
        self.lbl_status = wx.StaticText(p, label="")
        s.Add(self.lbl_status, 0, wx.EXPAND | wx.ALL, 6)

        box = wx.StaticBoxSizer(wx.VERTICAL, p, "Selection")
        sb = box.GetStaticBox()
        g = wx.FlexGridSizer(cols=2, vgap=4, hgap=12)
        g.AddGrowableCol(1)
        self.val_component = self._value(sb, g, "Component:", bold=True)
        self.val_pin = self._value(sb, g, "Pad / pin:", bold=True)
        self.val_net = self._value(sb, g, "Net:", bold=True)
        box.Add(g, 0, wx.EXPAND | wx.ALL, 6)
        self.pad_row = wx.BoxSizer(wx.HORIZONTAL)
        self.lbl_pick = wx.StaticText(sb, label="Inspect pad:")
        self.choice_pad = wx.Choice(sb)
        self.pad_row.Add(self.lbl_pick, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.pad_row.Add(self.choice_pad, 1)
        box.Add(self.pad_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        s.Add(box, 0, wx.EXPAND | wx.ALL, 6)

        cbox = wx.StaticBoxSizer(wx.VERTICAL, p, "Current")
        cb = cbox.GetStaticBox()
        g2 = wx.FlexGridSizer(cols=2, vgap=4, hgap=12)
        g2.AddGrowableCol(1)
        self.val_current = self._value(cb, g2, "Matched current:", bold=True, larger=1)
        self.val_source = self._value(cb, g2, "Source:")
        cbox.Add(g2, 0, wx.EXPAND | wx.ALL, 6)
        mrow = wx.BoxSizer(wx.HORIZONTAL)
        self.chk_manual = wx.CheckBox(cb, label="Override current (A):")
        self.txt_manual = wx.TextCtrl(cb, size=wx.Size(90, -1))
        mrow.Add(self.chk_manual, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        mrow.Add(self.txt_manual, 0)
        cbox.Add(mrow, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 6)
        s.Add(cbox, 0, wx.EXPAND | wx.ALL, 6)

        rbox = wx.StaticBoxSizer(wx.VERTICAL, p, "Recommended trace width")
        rb = rbox.GetStaticBox()
        g3 = wx.FlexGridSizer(cols=3, vgap=6, hgap=14)
        g3.AddGrowableCol(2)
        g3.Add(wx.StaticText(rb, label="Outer layers:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.val_outer = self._bold(wx.StaticText(rb, label="-"), 3)
        g3.Add(self.val_outer, 0, wx.ALIGN_CENTER_VERTICAL)
        self.val_outer_m = wx.StaticText(rb, label="")
        g3.Add(self.val_outer_m, 1, wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)
        g3.Add(wx.StaticText(rb, label="Inner layers:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.val_inner = self._bold(wx.StaticText(rb, label="-"), 3)
        g3.Add(self.val_inner, 0, wx.ALIGN_CENTER_VERTICAL)
        self.val_inner_m = wx.StaticText(rb, label="")
        g3.Add(self.val_inner_m, 1, wx.EXPAND | wx.ALIGN_CENTER_VERTICAL)
        rbox.Add(g3, 0, wx.EXPAND | wx.ALL, 6)
        self.lbl_notes = wx.StaticText(rb, label="")
        rbox.Add(self.lbl_notes, 0, wx.EXPAND | wx.ALL, 6)
        s.Add(rbox, 0, wx.EXPAND | wx.ALL, 6)

        row1 = wx.BoxSizer(wx.HORIZONTAL)
        self.btn_refresh = wx.Button(p, label="Refresh selection")
        self.chk_follow = wx.CheckBox(p, label="Follow PCB selection automatically")
        row1.Add(self.btn_refresh, 0, wx.RIGHT, 10)
        row1.Add(self.chk_follow, 0, wx.ALIGN_CENTER_VERTICAL)
        s.Add(row1, 0, wx.ALL, 6)
        row2 = wx.WrapSizer(wx.HORIZONTAL)
        self.btn_apply_outer = wx.Button(p, label="Route with outer width")
        self.btn_apply_inner = wx.Button(p, label="Route with inner width")
        self.btn_netclass = wx.Button(p, label="Create / set netclass...")
        self.btn_copy = wx.Button(p, label="Copy summary")
        for b in (self.btn_apply_outer, self.btn_apply_inner, self.btn_netclass, self.btn_copy):
            row2.Add(b, 0, wx.RIGHT | wx.BOTTOM, 6)
        s.Add(row2, 0, wx.LEFT | wx.RIGHT, 6)
        p.SetSizer(s)

        self.choice_pad.Bind(wx.EVT_CHOICE, lambda e: self._select_candidate(self.choice_pad.GetSelection()))
        self.chk_manual.Bind(wx.EVT_CHECKBOX, lambda e: self.recompute())
        self.txt_manual.Bind(wx.EVT_TEXT, lambda e: self.chk_manual.GetValue() and self.recompute())
        self.btn_refresh.Bind(wx.EVT_BUTTON, lambda e: self.refresh_from_selection(force=True))
        self.chk_follow.Bind(wx.EVT_CHECKBOX, self._on_follow_toggle)
        self.btn_apply_outer.Bind(wx.EVT_BUTTON, lambda e: self._apply_width("outer"))
        self.btn_apply_inner.Bind(wx.EVT_BUTTON, lambda e: self._apply_width("inner"))
        self.btn_netclass.Bind(wx.EVT_BUTTON, self._on_netclass)
        self.btn_copy.Bind(wx.EVT_BUTTON, self._on_copy)
        return p

    def _build_table_page(self, nb):
        p = wx.Panel(nb)
        s = wx.BoxSizer(wx.VERTICAL)
        s.Add(wx.StaticText(p, label=("Paste CSV text below or import a file. Formats: "
                                      "Ref,Pin,Current_A  |  Net,Current_A  |  "
                                      "Current_A,Width_External_mm,Width_Internal_mm "
                                      "(blocks can be combined; , ; TAB auto-detected).")),
              0, wx.EXPAND | wx.ALL, 6)
        self.txt_csv = wx.TextCtrl(p, style=wx.TE_MULTILINE | wx.TE_DONTWRAP | wx.HSCROLL)
        self.txt_csv.SetFont(wx.Font(wx.FontInfo(10).Family(wx.FONTFAMILY_TELETYPE)))
        s.Add(self.txt_csv, 3, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        row = wx.WrapSizer(wx.HORIZONTAL)
        buttons = (("Import CSV file...", self._on_import), ("Load example", self._on_load_example),
                   ("Validate", self._on_validate), ("Save table", self._on_save_table),
                   ("Revert", self._on_revert))
        for label, handler in buttons:
            b = wx.Button(p, label=label)
            b.Bind(wx.EVT_BUTTON, handler)
            row.Add(b, 0, wx.RIGHT | wx.TOP, 6)
        s.Add(row, 0, wx.LEFT | wx.RIGHT, 6)
        self.lbl_table_state = wx.StaticText(p, label="")
        s.Add(self.lbl_table_state, 0, wx.EXPAND | wx.ALL, 6)
        self.txt_report = wx.TextCtrl(p, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP | wx.HSCROLL)
        self.txt_report.SetFont(wx.Font(wx.FontInfo(9).Family(wx.FONTFAMILY_TELETYPE)))
        s.Add(self.txt_report, 2, wx.EXPAND | wx.LEFT | wx.RIGHT, 6)
        path = wx.StaticText(p, label="Stored in: %s" % self.store.csv_path)
        path.SetForegroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
        s.Add(path, 0, wx.EXPAND | wx.ALL, 6)
        p.SetSizer(s)
        self.txt_csv.Bind(wx.EVT_TEXT, self._on_csv_changed)
        return p

    def _spin(self, parent, lo, hi, inc, digits):
        sp = wx.SpinCtrlDouble(parent, min=lo, max=hi, inc=inc, size=wx.Size(110, -1))
        sp.SetDigits(digits)
        sp.Bind(wx.EVT_SPINCTRLDOUBLE, self._on_setting_changed)
        sp.Bind(wx.EVT_TEXT, self._on_setting_changed)
        return sp

    def _build_settings_page(self, nb):
        p = wx.Panel(nb)
        s = wx.BoxSizer(wx.VERTICAL)
        g = wx.FlexGridSizer(cols=3, vgap=8, hgap=10)
        g.AddGrowableCol(2)

        def add(label, ctrl, hint):
            g.Add(wx.StaticText(p, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            g.Add(ctrl, 0, wx.ALIGN_CENTER_VERTICAL)
            h = wx.StaticText(p, label=hint)
            h.SetForegroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
            g.Add(h, 0, wx.ALIGN_CENTER_VERTICAL)

        self.sp_oz_outer = self._spin(p, 0.25, 10.0, 0.25, 2)
        add("Outer copper (oz):", self.sp_oz_outer, "1 oz = 35 um, 2 oz = 70 um")
        self.sp_oz_inner = self._spin(p, 0.25, 10.0, 0.25, 2)
        add("Inner copper (oz):", self.sp_oz_inner, "often 0.5 or 1 oz")
        self.sp_dt = self._spin(p, 1.0, 200.0, 1.0, 1)
        add("Temperature rise (C):", self.sp_dt, "typical 10 C; 20-30 C for short power runs")
        self.sp_factor = self._spin(p, 0.1, 10.0, 0.05, 2)
        add("Current safety factor:", self.sp_factor, "multiplies the CSV current (e.g. 1.25)")
        self.sp_min = self._spin(p, 0.0, 50.0, 0.01, 3)
        add("Minimum width (mm):", self.sp_min, "fab minimum / your design rule")
        self.sp_round = self._spin(p, 0.0, 5.0, 0.005, 3)
        add("Round up to step (mm):", self.sp_round, "0 = no rounding")
        self.ch_interp = wx.Choice(p, choices=["Linear interpolation", "Round up to next table row"])
        self.ch_interp.Bind(wx.EVT_CHOICE, self._on_setting_changed)
        add("Between table rows:", self.ch_interp, "'Round up' is more conservative")
        self.txt_prefix = wx.TextCtrl(p, size=wx.Size(110, -1))
        self.txt_prefix.Bind(wx.EVT_TEXT, self._on_setting_changed)
        add("Netclass name prefix:", self.txt_prefix, "e.g. TW_ -> TW_+48V")
        s.Add(g, 0, wx.EXPAND | wx.ALL, 10)
        info = wx.StaticText(p, label=(
            "Lookup rows are used only when their Copper_oz / Temp_Rise_C columns (if present) "
            "match these settings. Otherwise, and above the last table row, the IPC-2221 formula "
            "I = k * dT^0.44 * A^0.725 is used (k = 0.048 outer, 0.024 inner). IPC-2221 is "
            "conservative for inner layers; for high-current designs cross-check with IPC-2152.\n"
            "Settings are saved automatically to:\n%s" % self.store.settings_path))
        info.Wrap(560)
        s.Add(info, 0, wx.EXPAND | wx.ALL, 10)
        btn_reset = wx.Button(p, label="Reset to defaults")
        btn_reset.Bind(wx.EVT_BUTTON, self._on_reset_settings)
        s.Add(btn_reset, 0, wx.ALL, 10)
        p.SetSizer(s)
        return p

    # ------------------------------------------------------------------ selection
    def refresh_from_selection(self, force=False):
        board = pcbnew.GetBoard()
        if board is None:
            self.candidates = []
            self._fill_candidates()
            self._set_status("No board is open in the PCB Editor.", "error")
            return
        try:
            candidates, msg, level = analyse_selection(board)
        except Exception:
            self._set_status("Could not read the selection:\n" + traceback.format_exc(limit=3), "error")
            return
        self._sel_sig = selection_signature(board)
        previous = self.info["uuid"] if self.info else None
        self.candidates = candidates
        self._fill_candidates(previous)
        self._set_status(msg, level)

    def _fill_candidates(self, keep_uuid=None):
        labels = []
        for c in self.candidates:
            if c["kind"] == "net":
                labels.append("Net %s" % c["net"])
                continue
            fn = (" (%s)" % c["pin_function"]) if c["pin_function"] and c["pin_function"] != c["pin"] else ""
            labels.append("%s pad %s%s  -  %s" % (c["ref"], c["pin"], fn, c["net"] or "<no net>"))
        self.choice_pad.Set(labels)
        show = len(self.candidates) > 1
        self.pad_row.ShowItems(show)
        index = 0
        if keep_uuid:
            for i, c in enumerate(self.candidates):
                if c["uuid"] == keep_uuid:
                    index = i
                    break
        if self.candidates:
            self.choice_pad.SetSelection(index)
            self._select_candidate(index)
        else:
            self._select_candidate(-1)
        self.page_inspect.Layout()

    def _select_candidate(self, index):
        self.info = self.candidates[index] if 0 <= index < len(self.candidates) else None
        i = self.info
        if i is None:
            for v in (self.val_component, self.val_pin, self.val_net):
                v.SetLabel("-")
        else:
            self.val_component.SetLabel(("%s  (%s)" % (i["ref"], i["value"])) if i["ref"] else "-")
            fn = (" (%s)" % i["pin_function"]) if i["pin_function"] and i["pin_function"] != i["pin"] else ""
            self.val_pin.SetLabel((i["pin"] + fn) if i["pin"] else "-")
            self.val_net.SetLabel(i["net"] or "<no net>")
        self.recompute()

    # ------------------------------------------------------------------ calculation
    def recompute(self):
        manual = None
        if self.chk_manual.GetValue():
            try:
                manual = cp.parse_number(self.txt_manual.GetValue())
                if manual < 0:
                    raise ValueError
            except ValueError:
                manual = None
        if self.info is None and manual is None:
            self.rec = None
        else:
            i = self.info or {"ref": "", "pin": "", "net": ""}
            self.rec = cp.compute_recommendation(self.tables, self.settings, ref=i["ref"],
                                                 pin=i["pin"], net=i["net"], manual_current=manual)
        self._show_recommendation()

    def _show_recommendation(self):
        r = self.rec

        def fmt(layer):
            if layer is None or layer.width_mm is None:
                return "-"
            return "%.3f mm  (%.1f mil)" % (layer.width_mm, cp.mm_to_mil(layer.width_mm))

        if r is None:
            self.val_current.SetLabel("-")
            self.val_source.SetLabel("")
            for v in (self.val_outer, self.val_inner):
                v.SetLabel("-")
            for v in (self.val_outer_m, self.val_inner_m, self.lbl_notes):
                v.SetLabel("")
        else:
            cur = "-" if r.current_a is None else "%g A" % r.current_a
            if r.design_current_a is not None and abs(r.design_current_a - (r.current_a or 0)) > 1e-9:
                cur += "   (design %g A)" % r.design_current_a
            self.val_current.SetLabel(cur)
            self.val_source.SetLabel(r.current_source)
            self.val_outer.SetLabel(fmt(r.outer))
            self.val_inner.SetLabel(fmt(r.inner))
            self.val_outer_m.SetLabel(r.outer.method)
            self.val_inner_m.SetLabel(r.inner.method)
            self.lbl_notes.SetLabel("\n".join(r.notes))
            self.lbl_notes.Wrap(max(300, self.GetClientSize().width - 60))
            if self.tables.is_empty and not self.chk_manual.GetValue():
                self.lbl_notes.SetLabel("No current table loaded - open the 'Current table' tab.")
        has_outer = bool(r and r.outer.width_mm)
        has_inner = bool(r and r.inner.width_mm)
        self.btn_apply_outer.Enable(has_outer)
        self.btn_apply_inner.Enable(has_inner)
        self.btn_netclass.Enable(bool((has_outer or has_inner) and self.info and self.info["net"]))
        self.btn_copy.Enable(r is not None)
        self.page_inspect.Layout()

    # ------------------------------------------------------------------ actions
    def _apply_width(self, which):
        if self.rec is None:
            return
        layer = self.rec.outer if which == "outer" else self.rec.inner
        if not layer.width_mm:
            return
        board = pcbnew.GetBoard()
        if board is None:
            self._set_status("No board is open.", "error")
            return
        try:
            self._set_status(set_routing_track_width(board, layer.width_mm), "ok")
        except Exception:
            self._set_status("Could not set the track width:\n" + traceback.format_exc(limit=3), "error")

    def _on_netclass(self, evt):
        if not (self.rec and self.info and self.info["net"]):
            return
        net = self.info["net"]
        dlg = NetclassDialog(self, net, _sanitize_class_name(net, self.settings.netclass_prefix),
                             self.rec.outer.width_mm, self.rec.inner.width_mm)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            name, width = dlg.values()
        finally:
            dlg.Destroy()
        board = pcbnew.GetBoard()
        try:
            ok, msg = create_or_update_netclass(board, name, width, net)
        except Exception:
            ok, msg = False, traceback.format_exc(limit=3)
        if not ok:
            manual = ("File > Board Setup > Design Rules > Net Classes:\n"
                      "  add netclass '%s', Track Width = %.3f mm\n"
                      "  add pattern assignment: pattern '%s' -> netclass '%s'" % (name, width, net, name))
            copy_to_clipboard(manual)
            msg += "\nManual steps were copied to the clipboard:\n" + manual
        self._set_status(msg, "ok" if ok else "error")

    def _on_copy(self, evt):
        if self.rec is None:
            return
        i = self.info or {"ref": "", "value": "", "pin": "", "net": ""}
        text = self.rec.summary_text(i["ref"], i["value"], i["pin"], i["net"])
        self._set_status("Summary copied to the clipboard." if copy_to_clipboard(text)
                         else "Clipboard is not available.", "ok")

    # ------------------------------------------------------------------ follow mode
    def _update_timer(self):
        if self.chk_follow.GetValue():
            fast = getattr(pcbnew, "GetCurrentSelection", None) is not None
            self.timer.Start(self.FOLLOW_INTERVAL_MS if fast else self.FALLBACK_INTERVAL_MS)
        else:
            self.timer.Stop()

    def _on_follow_toggle(self, evt):
        self.settings.auto_follow = self.chk_follow.GetValue()
        self._save_settings()
        self._update_timer()

    def _on_timer(self, evt):
        if not self.IsShown():
            return
        try:
            board = pcbnew.GetBoard()
            if board is None:
                return
            sig = selection_signature(board)
            if sig is not None and sig != self._sel_sig and len(sig) > 1:
                self.refresh_from_selection()
        except Exception:
            self.timer.Stop()
            self.chk_follow.SetValue(False)
            self._set_status("Auto-follow stopped after an error:\n" + traceback.format_exc(limit=2), "error")

    def _on_activate(self, evt):
        if evt.GetActive() and not self.chk_follow.GetValue():
            wx.CallAfter(self._safe_refresh)
        evt.Skip()

    def _safe_refresh(self):
        if self:
            self.refresh_from_selection()

    # ------------------------------------------------------------------ table tab
    def _show_table_report(self):
        self.txt_report.SetValue(self.tables.summary())
        self._update_table_state()

    def _update_table_state(self):
        if self.table_dirty:
            text, colour = "Unsaved changes - press 'Save table' to keep them.", wx.Colour(0xC0, 0x70, 0x00)
        elif self.tables.errors:
            text, colour = "Saved table has %d error(s) - see report." % len(self.tables.errors), wx.Colour(0xC6, 0x28, 0x28)
        else:
            text, colour = "Table is saved and active.", wx.Colour(0x1B, 0x7F, 0x3B)
        self.lbl_table_state.SetLabel(text)
        self.lbl_table_state.SetForegroundColour(colour)

    def _on_csv_changed(self, evt):
        self.table_dirty = self.txt_csv.GetValue() != self.saved_csv_text
        self._update_table_state()

    def _use_text(self, text):
        """Parse text, make it the active table (in memory) and refresh results."""
        self.tables = cp.parse_table_text(text)
        self._show_table_report()
        self.recompute()

    def _on_validate(self, evt):
        self._use_text(self.txt_csv.GetValue())

    def _save_table(self) -> bool:
        text = self.txt_csv.GetValue()
        self._use_text(text)
        if self.tables.errors:
            answer = wx.MessageBox("The table has %d error(s); those rows are skipped.\nSave anyway?"
                                   % len(self.tables.errors), PLUGIN_NAME,
                                   wx.YES_NO | wx.ICON_WARNING, self)
            if answer != wx.YES:
                return False
        try:
            self.store.save_csv_text(text)
        except OSError as exc:
            wx.MessageBox("Could not save the table:\n%s" % exc, PLUGIN_NAME, wx.OK | wx.ICON_ERROR, self)
            return False
        self.saved_csv_text = text
        self.table_dirty = False
        self._update_table_state()
        return True

    def _on_save_table(self, evt):
        self._save_table()

    def _on_import(self, evt):
        dlg = wx.FileDialog(self, "Import current table", defaultDir=self.settings.last_import_dir,
                            wildcard="CSV / text files (*.csv;*.txt;*.tsv)|*.csv;*.txt;*.tsv|All files|*",
                            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = dlg.GetPath()
        finally:
            dlg.Destroy()
        try:
            text = cp.read_text_file(path)
        except (OSError, cp.TableError) as exc:
            wx.MessageBox("Could not read %s:\n%s" % (path, exc), PLUGIN_NAME, wx.OK | wx.ICON_ERROR, self)
            return
        self.settings.last_import_dir = os.path.dirname(path)
        self._save_settings()
        self.txt_csv.ChangeValue(text)
        self.table_dirty = True
        self._use_text(text)
        if not self.tables.errors:          # clean import -> persist immediately
            self._save_table()
        self.notebook.SetSelection(1)

    def _on_load_example(self, evt):
        if self.txt_csv.GetValue().strip() and wx.MessageBox(
                "Replace the editor content with the example table?", PLUGIN_NAME,
                wx.YES_NO | wx.ICON_QUESTION, self) != wx.YES:
            return
        try:
            text = cp.read_text_file(SAMPLE_CSV)
        except OSError as exc:
            wx.MessageBox("sample_table.csv not found:\n%s" % exc, PLUGIN_NAME, wx.OK | wx.ICON_ERROR, self)
            return
        self.txt_csv.ChangeValue(text)
        self.table_dirty = True
        self._use_text(text)

    def _on_revert(self, evt):
        self.txt_csv.ChangeValue(self.saved_csv_text)
        self.table_dirty = False
        self._use_text(self.saved_csv_text)

    # ------------------------------------------------------------------ settings tab
    def _load_settings_into_controls(self):
        self._loading = True
        try:
            s = self.settings
            self.sp_oz_outer.SetValue(s.copper_oz_outer)
            self.sp_oz_inner.SetValue(s.copper_oz_inner)
            self.sp_dt.SetValue(s.temp_rise_c)
            self.sp_factor.SetValue(s.current_factor)
            self.sp_min.SetValue(s.min_width_mm)
            self.sp_round.SetValue(s.round_step_mm)
            self.ch_interp.SetSelection(1 if s.interpolation == "step_up" else 0)
            self.txt_prefix.ChangeValue(s.netclass_prefix)
            self.chk_follow.SetValue(s.auto_follow)
        finally:
            self._loading = False

    def _on_setting_changed(self, evt):
        evt.Skip()
        if self._loading:
            return
        s = self.settings
        s.copper_oz_outer = self.sp_oz_outer.GetValue()
        s.copper_oz_inner = self.sp_oz_inner.GetValue()
        s.temp_rise_c = self.sp_dt.GetValue()
        s.current_factor = self.sp_factor.GetValue()
        s.min_width_mm = self.sp_min.GetValue()
        s.round_step_mm = self.sp_round.GetValue()
        s.interpolation = "step_up" if self.ch_interp.GetSelection() == 1 else "linear"
        s.netclass_prefix = self.txt_prefix.GetValue()
        self._save_settings()
        self.recompute()

    def _save_settings(self):
        try:
            self.store.save_settings(self.settings)
        except OSError as exc:
            self._set_status("Could not save settings: %s" % exc, "error")

    def _on_reset_settings(self, evt):
        keep_dir = self.settings.last_import_dir
        self.settings = cp.Settings(last_import_dir=keep_dir)
        self._load_settings_into_controls()
        self._save_settings()
        self._update_timer()
        self.recompute()

    # ------------------------------------------------------------------ lifetime
    def _on_close(self, evt):
        if self.table_dirty and evt.CanVeto():
            answer = wx.MessageBox("Save changes to the current table?", PLUGIN_NAME,
                                   wx.YES_NO | wx.CANCEL | wx.ICON_QUESTION, self)
            if answer == wx.CANCEL:
                evt.Veto()
                return
            if answer == wx.YES and not self._save_table():
                evt.Veto()
                return
        self.timer.Stop()
        self.Destroy()

    def _on_destroy(self, evt):
        global _WINDOW
        if evt.GetEventObject() is self:
            try:
                self.timer.Stop()
            except Exception:
                pass
            _WINDOW = None
        evt.Skip()


# ===========================================================================
# ActionPlugin
# ===========================================================================
class TraceWidthPlugin(pcbnew.ActionPlugin):
    def defaults(self):
        self.name = PLUGIN_NAME
        self.category = "Routing"
        self.description = ("Recommended trace width for the selected pad/net from a CSV current "
                            "table (lookup interpolation + IPC-2221 fallback).")
        self.show_toolbar_button = True
        if os.path.exists(ICON_FILE):
            self.icon_file_name = ICON_FILE
        if os.path.exists(ICON_DARK_FILE):
            self.dark_icon_file_name = ICON_DARK_FILE

    def Run(self):
        global _WINDOW
        try:
            if _WINDOW:                      # still alive -> reuse (quick re-trigger)
                _WINDOW.refresh_from_selection(force=True)
                _WINDOW.Show()
                _WINDOW.Raise()
                return
        except RuntimeError:                 # wrapped C++ object already deleted
            pass
        _WINDOW = None
        try:
            _WINDOW = TraceWidthWindow(find_pcb_frame())
            _WINDOW.Show()
        except Exception:
            _WINDOW = None
            wx.MessageBox("%s failed to start:\n\n%s" % (PLUGIN_NAME, traceback.format_exc()),
                          PLUGIN_NAME, wx.OK | wx.ICON_ERROR)
