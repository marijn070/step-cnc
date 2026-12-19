# STEP CNC

Convert tagged MDF panels from an Onshape assembly STEP or a ZIP of individual STEP files to a ZIP of layered DXFs. The converter runs locally with build123d and requires no Onshape credentials or API calls.

## Export from Onshape

1. Give each CNC part a unique name such as `CNC__CAB-042`. The code after `CNC__` becomes the DXF filename, so this part exports as `CAB-042.dxf`. An optional description after a second `__` is supported. Names beginning with `CNC-` also work and become the filename stem in full.
2. Export the main Assembly tab as STEP AP242 in millimetres. Leave **Export unique parts as individual files** off for one assembly STEP with instance counts, or turn it on for a ZIP of individual STEP files. Use **None** for preprocessing, or try **Automatic** if translation fails.
3. Keep the project's actual Part Number field populated for the BOM. The converter uses the internal STEP labels for selection and naming.

## Run locally

Install [uv](https://docs.astral.sh/uv/), then run these commands from this repository:

```sh
uv run --python 3.13 --script step_cnc.py assembly.step
uv run --python 3.13 --script step_cnc.py assembly.zip --out manufacturing.zip
```

The first command prints a preview. The second writes DXFs grouped by measured thickness, such as `18 mm/CAB-042.dxf`, next to a `parts.csv` cutting list, a `parts.svg` overview sheet and a `manifest.json`:

```
manufacturing.zip
├── manifest.json
├── parts.csv
├── parts.svg
└── 18 mm/
    ├── CAB-042.dxf
    └── ...
```

The cutting list gives each part its quantity, thickness and DXF path, so the shop has the counts without the folder names. Quantities come from the instance count in an assembly STEP, and from the number of exported files per part in a ZIP, which Onshape writes one per instance.

`parts.svg` is one page showing every part in the same order as the cutting list, drawn to a single scale so the sizes compare, and labelled with name, quantity, thickness and the size of the panel itself. It carries the layer colors, so it is drawn on the dark background those colors are meant for. Open it in a browser or any CAD program; `--no-sheet` leaves it out. For a PNG to paste into a message, run `rsvg-convert -w 1860 parts.svg -o parts.png`.

If two selected STEP definitions or ZIP entries would get the same filename, give them unique names in Onshape or use `--suffix-duplicates` to keep both outputs. A suffix identifies an exported file and does not indicate how many copies to make.

| Layer | Color | Geometry |
|---|---|---|
| `EXTERNAL` | Green (3) | Outside profile |
| `INTERNAL` | Yellow (2) | Openings all the way through the panel |
| `DRILL` | Magenta (6) | Round through-holes up to `--drill-diameter`, 20 mm by default |
| `POCKET_6MM` | Orange (30) | Example flat-bottom pocket, 6 mm from the machining face |
| `POCKET_OPEN_8MM` | Orange (30) | Example 8 mm-deep pocket that runs out to the outside profile |
| `ANNOTATION` | Red (1) | A note under the part, naming it with its quantity and thickness |

The layer names and colors follow the convention a joinery shop hands out with its own DXFs, so the drawings arrive ready to machine instead of needing to be relayered first. The pocket depth stays in the layer name rather than moving into a note. Each color is written as both an AutoCAD Color Index and a true color, so CAM software reading either form shows the same color. Use `--external-color`, `--internal-color`, `--pocket-color` and `--drill-color` to pick others, or `none` to leave a layer at the viewer default. `--drill-diameter 0` keeps every opening on `INTERNAL`, `--no-annotation` leaves out the note, and `--text-height` sets its size.

The DXFs are written as R2018, the newest release, in millimetres.

Every contour is a single closed entity: one `LWPOLYLINE` whose arcs are carried as bulges, or a `CIRCLE` where the contour is one. CAM software selects a cut in one click instead of picking up loose line and arc segments. A curve that DXF has no arc for, such as a spline, becomes straight hops that stay within 0.01 mm of the real one.

The converter handles flat, single-solid panels with straight through-cuts and constant-depth pockets from one face. The drawing is oriented as seen from the pocket entry face. DXF layers describe geometry and depth. Your CAM setup supplies tools and toolpaths.

A pocket that runs out to a panel edge keeps its walls going 5 mm past that edge, so the cutter leaves the material instead of stopping in it and leaving the cut unfinished. The footprint stays closed, and inside the panel it keeps its exact shape. Use `--pocket-overrun` for another distance, or `0` to end the footprint at the edge.

The converter stops before writing the ZIP if a selected part needs geometry review. Use Onshape's native flat-pattern DXF for sheet metal.

## Individual STEP exports

Onshape's [Part export-rule conventions](https://cad.onshape.com/help/Content/Plans/export_rule_conventions.htm) include `${title1}`, `${partNumber}`, and `${name}`. A Part-scope STEP rule such as `${title1}-${name}` can name an individual file `CNC-zijpaneel_400_600.step`. Onshape also [documents applying these rules to individual files in a Part Studio batch export](https://forum.onshape.com/discussion/32165/improvements-to-onshape-november-20th-2026).

Those rules change exported filenames. The converter reads the labels inside each STEP, including when the STEP files are packaged in a ZIP. Put the CNC marker in the Onshape part name.
