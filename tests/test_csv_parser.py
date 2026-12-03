# -*- coding: utf-8 -*-
"""Unit tests for csv_parser (no KiCad needed):  python -m unittest discover -s tests"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins"))
import csv_parser as cp  # noqa: E402

SAMPLE = os.path.join(os.path.dirname(__file__), "..", "plugins", "sample_table.csv")


class NumberTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(cp.parse_number("1.5"), 1.5)
        self.assertEqual(cp.parse_number("1,5"), 1.5)
        self.assertEqual(cp.parse_number(" 2A "), 2.0)
        self.assertEqual(cp.parse_number("1.234,5"), 1234.5)
        self.assertEqual(cp.parse_number("1,234.5"), 1234.5)
        self.assertEqual(cp.parse_number("1e-3"), 0.001)
        for bad in ("", "abc", "U1", "nan"):
            with self.assertRaises(ValueError):
                cp.parse_number(bad)


class HeaderTests(unittest.TestCase):
    def test_aliases_and_units(self):
        c = cp.classify_header_cell
        self.assertEqual(c("Current_A"), ("current", 1.0))
        self.assertEqual(c("I [mA]"), ("current", 0.001))
        self.assertEqual(c("A"), ("current", 1.0))
        self.assertEqual(c("Width (mils)")[0], "width")
        self.assertAlmostEqual(c("Width (mils)")[1], 0.0254)
        self.assertEqual(c("Width_External_mm")[0], "width_ext")
        self.assertEqual(c("Inner layer width")[0], "width_int")
        self.assertEqual(c("Temp Rise (°C)")[0], "temp_rise")
        self.assertEqual(c("ΔT")[0], "temp_rise")
        self.assertEqual(c("Copper weight (oz)")[0], "copper_oz")
        self.assertEqual(c("Designator")[0], "ref")
        self.assertEqual(c("Pad")[0], "pin")
        self.assertEqual(c("whatever")[0], None)


class ParseTests(unittest.TestCase):
    def test_sample_file_parses_cleanly(self):
        ts = cp.parse_table_text(cp.read_text_file(SAMPLE))
        self.assertEqual(ts.errors, [], ts.summary())
        self.assertEqual(ts.warnings, [], ts.summary())
        self.assertEqual(len(ts.blocks), 3)
        self.assertEqual(len(ts.lookup_rows), 18)
        self.assertIn(("J1", "1"), ts.pin_entries)
        self.assertIn("U3", ts.ref_entries)
        self.assertEqual(len(ts.net_patterns), 1)

    def test_semicolon_decimal_comma_bom(self):
        text = "﻿Current (A);Outer (mm);Inner (mm)\n1;0,35;0,8\n2,5;1,1;2,8\n"
        ts = cp.parse_table_text(text)
        self.assertEqual(ts.delimiter, ";")
        self.assertEqual(ts.errors, [])
        self.assertEqual(ts.lookup_rows[1].current_a, 2.5)
        self.assertAlmostEqual(ts.lookup_rows[1].width_int_mm, 2.8)

    def test_tab_and_excel_sep_hint(self):
        ts = cp.parse_table_text("Net\tCurrent_A\n+5V\t2\n")
        self.assertEqual(ts.delimiter, "\t")
        ts = cp.parse_table_text("sep=|\nNet|Current_A\n+5V|2\n")
        self.assertEqual(ts.delimiter, "|")
        self.assertIn("+5V", ts.net_entries)

    def test_long_format_with_layer_and_mils(self):
        text = "Current_A,Layer,Width (mil)\n1,External,12\n1,Internal,31\n"
        ts = cp.parse_table_text(text)
        self.assertEqual(ts.errors, [])
        pts, _ = ts.lookup_points(True, 1.0, 10.0)
        self.assertAlmostEqual(pts[0][1], 12 * 0.0254)
        pts, _ = ts.lookup_points(False, 1.0, 10.0)
        self.assertAlmostEqual(pts[0][1], 31 * 0.0254)

    def test_errors_are_reported_not_raised(self):
        text = "1,2,3\nNet,Current_A\nGND,abc\nVCC,-1\n+5V,\nCurent,Wdth\n+3V3,1\n"
        ts = cp.parse_table_text(text)
        self.assertIn("+3V3", ts.net_entries)    # block survives the bad rows
        joined = "\n".join(ts.errors)
        self.assertIn("Line 1", joined)          # orphan row
        self.assertIn("Line 3", joined)          # not a number
        self.assertIn("Line 4", joined)          # negative
        self.assertIn("Line 5", joined)          # missing current/width
        self.assertIn("Line 6", joined)          # unknown header
        self.assertTrue(cp.parse_table_text("").is_empty)

    def test_duplicate_and_non_monotonic_warnings(self):
        text = "Net,Current_A\nA,1\nA,2\nCurrent_A,Width_mm\n1,0.5\n2,0.4\n"
        ts = cp.parse_table_text(text)
        self.assertEqual(ts.net_entries["A"].current_a, 2)
        self.assertTrue(any("already defined" in w for w in ts.warnings))
        self.assertTrue(any("not monotonic" in w for w in ts.warnings))


class MatchTests(unittest.TestCase):
    def setUp(self):
        self.ts = cp.parse_table_text(cp.read_text_file(SAMPLE))

    def test_priority(self):
        m = cp.find_current(self.ts, "J1", "1", "+48V")
        self.assertEqual((m.source, m.entry.current_a), ("Ref+Pin", 20))
        m = cp.find_current(self.ts, "u3", "7", "+12V")
        self.assertEqual(m.source, "Ref (all pins)")
        m = cp.find_current(self.ts, "R5", "1", "/power/+48V")      # hierarchical net
        self.assertEqual((m.source, m.entry.current_a), ("Net", 25))
        m = cp.find_current(self.ts, "R5", "1", "/MOTOR_B")
        self.assertEqual(m.source, "Net pattern")
        self.assertIsNone(cp.find_current(self.ts, "R5", "1", "Net-(R5-Pad1)"))


class WidthTests(unittest.TestCase):
    def setUp(self):
        self.ts = cp.parse_table_text(cp.read_text_file(SAMPLE))
        self.s = cp.Settings()

    def test_ipc2221_reference_value(self):
        # 1 A, 10 C rise, 1 oz external -> ~0.30 mm (well-known calculator value)
        self.assertAlmostEqual(cp.ipc2221_width_mm(1, 10, 1, True), 0.30, delta=0.01)
        self.assertGreater(cp.ipc2221_width_mm(1, 10, 1, False), cp.ipc2221_width_mm(1, 10, 1, True))

    def test_interpolation_and_modes(self):
        pts = [(1.0, 0.4), (3.0, 1.2)]
        self.assertAlmostEqual(cp.interpolate_width(pts, 2.0)[0], 0.8)
        self.assertAlmostEqual(cp.interpolate_width(pts, 2.0, "step_up")[0], 1.2)
        self.assertAlmostEqual(cp.interpolate_width(pts, 0.5)[0], 0.4)
        self.assertIsNone(cp.interpolate_width(pts, 4.0)[0])

    def test_table_then_ipc_fallback(self):
        rec = cp.compute_recommendation(self.ts, self.s, "Q1", "D", "MOTOR_A")   # 15 A -> exact row
        self.assertAlmostEqual(rec.outer.width_mm, 12.6)
        self.assertIn("table", rec.outer.method)
        rec = cp.compute_recommendation(self.ts, self.s, "", "", "+48V")         # 25 A > 20 A max
        self.assertIn("IPC-2221", rec.outer.method)
        expected = cp.finalize_width(cp.ipc2221_width_mm(25, 10, 1, True), self.s)
        self.assertAlmostEqual(rec.outer.width_mm, expected)

    def test_copper_weight_selects_rows(self):
        self.s.copper_oz_outer = 2.0
        rec = cp.compute_recommendation(self.ts, self.s, "", "", "+12V")         # 3 A, 2 oz row
        self.assertAlmostEqual(rec.outer.width_mm, 0.70)
        self.s.copper_oz_inner = 0.5                                             # no 0.5 oz rows
        rec = cp.compute_recommendation(self.ts, self.s, "", "", "+12V")
        self.assertIn("IPC-2221", rec.inner.method)

    def test_override_factor_min_and_manual(self):
        rec = cp.compute_recommendation(self.ts, self.s, "", "", "/CAN_H")
        self.assertEqual(rec.outer.width_mm, 0.25)
        self.assertIn("override", rec.outer.method)
        self.s.current_factor = 1.5
        rec = cp.compute_recommendation(self.ts, self.s, "", "", "+5V")          # 1.5 A * 1.5
        self.assertAlmostEqual(rec.design_current_a, 2.25)
        rec = cp.compute_recommendation(self.ts, self.s, "X1", "1", "", manual_current=0.01)
        self.assertEqual(rec.outer.width_mm, 0.15)                               # min width
        rec = cp.compute_recommendation(self.ts, self.s, "X1", "1", "SIG")
        self.assertFalse(rec.matched)
        self.assertIsNone(rec.outer.width_mm)
        self.assertIn("Inner", rec.summary_text("X1", "", "1", "SIG"))


class BoardEditTests(unittest.TestCase):
    def setUp(self):
        self.ts = cp.parse_table_text(cp.read_text_file(SAMPLE))
        self.s = cp.Settings()

    def test_edit_current_and_width(self):
        ov = cp.BoardOverrides()
        ov.set_field(ov.key_net("+12V"), "current_a", 5)               # CSV says 3 A
        rec = cp.compute_recommendation(self.ts, self.s, net="+12V", edit=ov.for_item(net="+12V"))
        self.assertEqual(rec.current_a, 5)
        self.assertEqual(rec.current_source, "edited in Board overview")
        self.assertAlmostEqual(rec.outer.width_mm, 2.80)                # 5 A table row
        ov.set_field(ov.key_net("+12V"), "outer_mm", 3.3)
        rec = cp.compute_recommendation(self.ts, self.s, net="+12V", edit=ov.for_item(net="+12V"))
        self.assertEqual(rec.outer.width_mm, 3.3)
        self.assertIn("edited", rec.outer.method)
        ov.set_field(ov.key_net("+12V"), "current_a", None)
        ov.set_field(ov.key_net("+12V"), "outer_mm", None)
        self.assertEqual(ov.items, {})                                 # empty edits removed

    def test_edit_net_without_csv_entry_and_priority(self):
        ov = cp.BoardOverrides()
        ov.set_field(ov.key_net("/sheet/VBAT"), "current_a", 2)
        ov.set_field(ov.key_pin("j9", "1"), "inner_mm", 4.0)
        m = ov.for_item("J9", "1", "/sheet/VBAT")
        self.assertEqual((m.current_a, m.inner_mm), (2, 4.0))          # pin + net merged
        rec = cp.compute_recommendation(self.ts, self.s, "J9", "1", "/sheet/VBAT", edit=m)
        self.assertTrue(rec.matched)
        self.assertEqual(rec.inner.width_mm, 4.0)
        rec = cp.compute_recommendation(self.ts, self.s, "J9", "1", "/sheet/VBAT", manual_current=1, edit=m)
        self.assertEqual(rec.current_source, "manual entry")

    def test_overrides_persist_per_board(self):
        with tempfile.TemporaryDirectory() as d:
            st = cp.Store(d)
            a, b = os.path.join(d, "a.kicad_pcb"), os.path.join(d, "b.kicad_pcb")
            ov = cp.BoardOverrides()
            ov.set_field(ov.key_net("GND"), "current_a", 30)
            st.save_overrides(a, ov)
            st.save_overrides(b, cp.BoardOverrides())
            self.assertEqual(st.load_overrides(a).get("net:GND").current_a, 30)
            self.assertEqual(st.load_overrides(b).items, {})
            self.assertEqual(st.load_overrides("").items, {})


class StoreTests(unittest.TestCase):
    def test_roundtrip_and_corrupt_settings(self):
        with tempfile.TemporaryDirectory() as d:
            st = cp.Store(os.path.join(d, "sub"))
            self.assertEqual(st.load_csv_text(), "")
            s = cp.Settings(copper_oz_outer=2.0, interpolation="step_up")
            st.save_settings(s)
            self.assertEqual(st.load_settings(), s)
            st.save_csv_text("Net;Current_A\r\nGND;1")
            self.assertEqual(st.load_csv_text(), "Net;Current_A\nGND;1\n")
            with open(st.settings_path, "w") as fh:
                fh.write("{broken")
            self.assertEqual(st.load_settings(), cp.Settings())
            self.assertEqual(cp.Settings.from_dict({"temp_rise_c": "-5", "interpolation": "x"}).temp_rise_c, 1.0)

    def test_decoding(self):
        self.assertEqual(cp.decode_bytes("Net;I\nZASILANIE_Ł;1".encode("cp1250")), "Net;I\nZASILANIE_Ł;1")
        self.assertEqual(cp.decode_bytes("﻿Net".encode("utf-8")), "Net")
        self.assertEqual(cp.decode_bytes("Net".encode("utf-16")), "Net")


if __name__ == "__main__":
    unittest.main()
