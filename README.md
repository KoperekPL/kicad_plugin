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

1. In the PCB Editor, turn on **Pads** in the Selection Filter, then click a pad. You can also select one footprint (and pick the pad from a list) or a track (it then matches by net).
2. Click the toolbar icon or use *Tools → External Plugins → Trace Width from CSV*.
3. On the **Current table** tab: *Import CSV file…* (saved automatically if there are no errors), or paste text and press *Save table*. *Load example* loads `sample_table.csv`.
4. On the **Inspect** tab you see the component, pin, net, matched current, and the outer/inner widths with the method used.
5. *Route with outer/inner width*: the width is added to the board's predefined track widths and made active. Press **X** to route. Save the board to keep it.
6. *Create / set netclass…*: creates or updates a netclass with that track width and assigns the net by an exact-name pattern.

On KiCad 7/8 the net is assigned through label assignments, which can be replaced by *Update PCB from Schematic*. If assignment fails, the manual steps are copied to your clipboard.

When you click empty space, the last result stays visible so you can start routing.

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

Settings and the table are stored in KiCad's user settings folder, under `trace_width_from_csv/` (e.g. `~/.config/kicad/10.0/trace_width_from_csv/` on Linux).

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
