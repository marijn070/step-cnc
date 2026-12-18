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

The first command prints a preview. The second writes DXFs grouped by measured thickness, such as `18 mm/CAB-042.dxf`. The manifest records thickness and contour counts. An assembly STEP also supplies instance quantities. A ZIP of individual STEP files supplies source filenames and leaves quantities unset.

If two selected STEP definitions or ZIP entries would get the same filename, give them unique names in Onshape or use `--suffix-duplicates` to keep both outputs. A suffix identifies an exported file and does not indicate how many copies to make.

| Layer | Geometry |
|---|---|
| `CUT_OUTSIDE` | Outside profile |
| `CUT_INSIDE` | Openings all the way through the panel |
| `POCKET_6MM` | Example flat-bottom pocket, 6 mm from the machining face |
| `POCKET_OPEN_8MM` | Example 8 mm-deep pocket with a boundary that meets the outside profile |

The converter handles flat, single-solid panels with straight through-cuts and constant-depth pockets from one face. The drawing is oriented as seen from the pocket entry face. An edge-open pocket is drawn as a closed footprint that shares an edge with the outside profile. In CAM, assign its depth and set the cutter to clear through the open edge. DXF layers describe geometry and depth. Your CAM setup supplies tools and toolpaths.

The converter stops before writing the ZIP if a selected part needs geometry review. Use Onshape's native flat-pattern DXF for sheet metal.

## Individual STEP exports

Onshape's [Part export-rule conventions](https://cad.onshape.com/help/Content/Plans/export_rule_conventions.htm) include `${title1}`, `${partNumber}`, and `${name}`. A Part-scope STEP rule such as `${title1}-${name}` can name an individual file `CNC-zijpaneel_400_600.step`. Onshape also [documents applying these rules to individual files in a Part Studio batch export](https://forum.onshape.com/discussion/32165/improvements-to-onshape-november-20th-2026).

Those rules change exported filenames. The converter reads the labels inside each STEP, including when the STEP files are packaged in a ZIP. Put the CNC marker in the Onshape part name.
