# Trace Width from CSV — KiCad PCB Editor plugin

Select a pad in the PCB Editor to see the recommended trace width for outer and inner layers. The current comes from **your CSV table**. The width comes from your own current-to-width lookup table (with interpolation), or from **IPC-2221** when the table doesn't cover the case. One click sets the routing width (then press **X**) or creates a netclass.

* KiCad **7.0, 8.0, 9.0 and 10.0** on Windows, macOS and Linux (pure Python + wxPython, no extra packages)
* Modeless window: leave it open, click other pads, and it follows the selection
* CSV: `,` `;` TAB `|` auto-detected, decimal commas, UTF-8 BOM / UTF-16 / CP1250, `sep=;` line from Excel

> **API note:** the plugin uses KiCad's SWIG `pcbnew` ActionPlugin API. This API has been deprecated since KiCad 9 but still ships in KiCad 10. KiCad 11 removes it, so a port to the IPC API (`kicad-python`) will be needed there.

## Installation

**Plugin and Content Manager (recommended):** download `trace_width_from_csv-<version>-pcm.zip` from [Releases](https://github.com/KoperekPL/kicad_plugin/releases/latest), then use *Tools → Plugin and Content Manager → Install from File…*.

**Manual:** copy the `plugins/` folder, renamed to `trace_width_from_csv`, into KiCad's scripting plugin folder. Then use *Tools → External Plugins → Refresh Plugins*.

| OS | Folder (replace 10.0 with your version) |
|---|---|
| Windows | `%USERPROFILE%\Documents\KiCad\10.0\scripting\plugins\` |
| macOS | `~/Documents/KiCad/10.0/scripting/plugins/` |
| Linux | `~/.local/share/kicad/10.0/scripting/plugins/` |

If the plugin does not appear, open *Preferences → PCB Editor → Plugins → Show plugin errors*.

## Usage

The window is modeless. Keep it open next to the PCB Editor; it follows what you click.

### Quick start

1. Turn on **Pads** in the PCB Editor's Selection Filter.
2. Click the toolbar icon (or *Tools → External Plugins → Trace Width from CSV*).
3. On the **Current table** tab, use *Import CSV file…* or paste the table and press *Save table*.

### Three ways to route with the right width

**A) Netclasses for every net (recommended for power nets).** On the **Board overview** tab, press *Apply all as netclasses…*. Each net with a current gets a netclass `TW_<net>` with its width. Set the toolbar track width to *use netclass values*: KiCad then picks the right width whenever you press **X** on such a net, even with the plugin closed. Save the board afterwards. Running it again after changes only updates the widths.

**B) Auto-set on click.** On the **Inspect** tab, tick *Auto-set routing width when I click a pad* and choose the outer or inner width. Every pad you click sets the routing width; press **X**. Only the plugin's last width is kept in the predefined list, so your own widths stay untouched. This also covers pin-specific currents, which netclasses can't express. It needs the window to stay open.

**C) Manually.** Use *Route with outer/inner width* on Inspect, or double-click a row in Board overview.

### Board overview tab

Lists every net on the board, plus rows for pin-specific (`Ref,Pin`) and all-pins (`Ref,*`) entries, with current, outer/inner width and how each value was obtained.

* **Edit** *Current*, *Outer* or *Inner* directly in the table. Edited cells turn yellow; clearing a cell returns to the CSV value. Edits are saved per board and take priority over the CSV table.
* *Only items with a current / width* hides nets you haven't specified. Untick it to see and fill in every net.
* *Add selected pad as row* adds a pad that needs its own current.
* *Export CSV…* writes the whole list, e.g. for documentation.

Priority for the current: manual override (Inspect) > edit in Board overview > CSV. For the width: edit > CSV width column > lookup table > IPC-2221.

## CSV formats

One file can contain several tables, each starting with its own header row. Lines starting with `#` or `//` are comments.

```csv
Ref,Pin,Current_A,Note                         # 1) per pin ("*" = all pins of a ref)
J1,1,20,Battery +
U3,*,2.5,DC/DC module

Net,Current_A,Width_External_mm,Width_Internal_mm   # 2) per net, wildcards * ? allowed
+48V,25,,
MOTOR_*,18,,
/CAN_H,0.1,0.25,0.25                            # width columns = optional override

Current_A,Width_External_mm,Width_Internal_mm,Copper_oz,Temp_Rise_C   # 3) lookup
1,0.35,0.80,1,10
5,2.80,7.20,1,10
```

* Matching priority: Ref+Pin > Ref `*` > exact net > net pattern (the first match in the file wins). Hierarchical nets match by full path or by the last segment (`/power/+48V` matches `+48V`).
* Header names are flexible: `Current (A)`, `I [mA]`, `Designator`, `Pad`, `Outer`, `Inner`, `Width (mil)`, `dT`, `Cu oz`… Units in headers are converted (mil, µm → mm; mA → A).
* Lookup in long format is also accepted: `Current_A,Layer,Width_mm`, with `Layer` = External/Internal.
* Lookup rows with `Copper_oz` / `Temp_Rise_C` are used only when they match the settings.

**How the width is chosen, per layer:**

1. A CSV width override, if given.
2. Otherwise the lookup table: exact row, linear interpolation (or *round up to next row*), and the first row for currents below it.
3. Otherwise IPC-2221: `I = k·ΔT^0.44·A^0.725` (k = 0.048 outer / 0.024 inner), used above the table range or when no rows match.

The minimum width and round-up step are then applied. A current safety factor multiplies the CSV current.

Settings, the table and the per-board edits (`board_overrides.json`) are stored in KiCad's user settings folder, under `trace_width_from_csv/` (e.g. `~/.config/kicad/10.0/trace_width_from_csv/` on Linux).

**Engineering note:** IPC-2221 is conservative, especially for inner layers, and its charts end at 35 A. For high-current boards, use IPC-2152 data in your lookup table and/or a thermal simulation, and consider pours, thicker copper or busbars.

## Development

```
python -m unittest discover -s tests      # parser / maths tests, no KiCad required
python build_pcm.py                       # builds the PCM zip into dist/
```

### Releasing

GitHub Actions (`.github/workflows/release.yml`) runs the tests on every push. When a `v*` tag is pushed, it builds the PCM zip and publishes it as a GitHub Release:

1. Bump `version` in `metadata.json` and `PLUGIN_VERSION` in `plugins/plugin.py` (the workflow checks that they match).
2. Commit and push, then either publish a release in the GitHub web UI (*Releases → Draft a new release*, tag `v1.2.3`) or run `git tag v1.2.3 && git push origin v1.2.3`. The workflow builds the zip and attaches it to the release; a release published in the web UI also gets the install notes added.

Repository: https://github.com/KoperekPL/kicad_plugin
