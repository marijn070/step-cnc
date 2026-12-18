# STEP CNC

Convert tagged MDF panels from one Onshape assembly STEP to a ZIP of layered DXFs. The converter runs locally with build123d and requires no Onshape credentials or API calls.

## Export from Onshape

1. Give each CNC part a unique name such as `CNC__CAB-042__Zijpaneel`. The middle field becomes the DXF filename, so this part exports as `CAB-042.dxf`. Names beginning with `CNC-` also work and become the filename stem in full.
2. Export the main Assembly tab as STEP AP242 in millimetres. Leave **Export unique parts as individual files** off. Use **None** for preprocessing, or try **Automatic** if translation fails.
3. Keep the project's actual Part Number field populated for the BOM. The tested Onshape assembly STEP exposed the panel names on its assembly instances, while its internal product labels were generic. The converter uses the STEP labels for selection and naming.

## Run locally

Install [uv](https://docs.astral.sh/uv/), then run these commands from this repository:

```sh
uv run --python 3.13 --script step_cnc.py assembly.step
uv run --python 3.13 --script step_cnc.py assembly.step --out manufacturing.zip
```

The first command prints a preview. The second writes one DXF per distinct selected part and a `manifest.json` with quantities, thicknesses, and contour counts. If two distinct parts would get the same filename, give them unique names in Onshape or use `--suffix-duplicates` to distinguish them in a test package.

| Layer | Geometry |
|---|---|
| `CUT_OUTSIDE` | Outside profile |
| `CUT_INSIDE` | Openings all the way through the panel |
| `POCKET_6MM` | Example flat-bottom pocket, 6 mm from the machining face |

The converter handles flat, single-solid panels with straight through-cuts and simple pockets from one face. It stops before writing the ZIP if a selected part needs geometry review. Verify the shop's layer mapping and dimensions on import. Use Onshape's native flat-pattern DXF for sheet metal.

## Individual STEP exports

Onshape's [Part export-rule conventions](https://cad.onshape.com/help/Content/Plans/export_rule_conventions.htm) include `${title1}`, `${partNumber}`, and `${name}`. A Part-scope STEP rule such as `${title1}-${name}` can name an individual file `CNC-zijpaneel_400_600.step`. Onshape also [documents applying these rules to individual files in a Part Studio batch export](https://forum.onshape.com/discussion/32165/improvements-to-onshape-november-20th-2026).

That workflow puts the marker in the exported filename. This converter reads component labels inside a single assembly STEP. Filename-based batch input would be a separate feature.
