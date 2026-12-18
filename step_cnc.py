# /// script
# requires-python = ">=3.13"
# dependencies = ["build123d==0.14.0"]
# ///
"""Convert CNC-tagged panel solids in a local STEP assembly to a DXF ZIP."""

import argparse
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from build123d import ExportDXF, Face, GeomType, Plane, Pos, Shape, Unit, extrude
from OCP.collections import Sequence_TDF_Label
from OCP.IFSelect import IFSelect_RetDone
from OCP.STEPCAFControl import STEPCAFControl_Reader
from OCP.TCollection import TCollection_AsciiString, TCollection_ExtendedString
from OCP.TDataStd import TDataStd_Name
from OCP.TDF import TDF_Label, TDF_Tool
from OCP.TDocStd import TDocStd_Document
from OCP.XCAFDoc import XCAFDoc_DocumentTool


LINEAR_TOLERANCE = 0.0001  # mm
VOLUME_TOLERANCE = 0.001  # mm³


@dataclass
class Panel:
    label: str
    solid: Shape
    quantity: int = 0


def step_label(label):
    attribute = TDataStd_Name()
    if label.FindAttribute(TDataStd_Name.GetID_s(), attribute):
        return TCollection_AsciiString(attribute.Get()).ToCString()
    return ""


def read_panels(path):
    document = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    reader = STEPCAFControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone or not reader.Transfer(document):
        raise ValueError(f"Could not read STEP geometry from {path}")
    tool = XCAFDoc_DocumentTool.ShapeTool_s(document.Main())
    panels = {}

    def visit(labels):
        for instance in labels:
            definition = instance
            if tool.IsReference_s(instance):
                definition = TDF_Label()
                tool.GetReferredShape_s(instance, definition)
            if tool.IsAssembly_s(definition):
                children = Sequence_TDF_Label()
                tool.GetComponents_s(definition, children)
                visit(children)
                continue
            # Onshape assembly products can have the name "0". The occurrence
            # then carries the user-visible part name.
            label = next((name for name in (step_label(definition), step_label(instance))
                          if name.upper().startswith(("CNC__", "CNC-"))), None)
            if label is None:
                continue
            entry = TCollection_AsciiString()
            TDF_Tool.Entry_s(definition, entry)
            key = entry.ToCString(), label
            if key not in panels:
                solids = Shape.cast(tool.GetShape_s(definition)).solids()
                if len(solids) != 1:
                    raise ValueError(f"{label} must contain exactly one solid")
                panels[key] = Panel(label, solids[0])
            panels[key].quantity += 1

    roots = Sequence_TDF_Label()
    tool.GetFreeShapes(roots)
    visit(roots)
    if not panels:
        raise ValueError("No parts with a CNC__ or CNC- label were found")
    return panels.values()


def at_height(value, height):
    return abs(value - height) <= LINEAR_TOLERANCE


def flat_faces(shape, height):
    return [
        face for face in shape.faces().filter_by(GeomType.PLANE)
        if at_height(face.bounding_box().min.Z, height)
        and at_height(face.bounding_box().max.Z, height)
    ]


def panel_layers(solid):
    """Classify straight through-cuts and flat-bottom pockets from one side."""
    planes = sorted(solid.faces().filter_by(GeomType.PLANE), key=lambda face: -face.area)
    if not planes:
        raise ValueError("no planar machining face")
    for face in planes[:2]:
        frame = Plane(origin=face.center(), z_dir=face.normal_at())
        local = frame.to_local_coords(solid)
        bounds = local.bounding_box()
        if not at_height(bounds.max.Z, 0) or not flat_faces(local, bounds.min.Z):
            continue
        thickness = -bounds.min.Z
        outline = frame.to_local_coords(face.outer_wire())
        stock = extrude(Face(outline), amount=thickness, dir=(0, 0, -1))
        if sum(piece.volume for piece in local.cut(stock).solids()) > VOLUME_TOLERANCE:
            continue

        layers = {"CUT_OUTSIDE": [outline]}
        for void in stock.cut(local).solids():
            openings = flat_faces(void, 0)
            if len(openings) != 1:
                # Try the other broad face if the opening is on the back.
                break
            opening = openings[0]
            depth = -void.bounding_box().min.Z
            if depth <= LINEAR_TOLERANCE:
                break
            if not flat_faces(void, -depth):
                break
            prism = extrude(opening, amount=depth, dir=(0, 0, -1))
            if (sum(piece.volume for piece in void.cut(prism).solids()) > VOLUME_TOLERANCE
                    or sum(piece.volume for piece in prism.cut(void).solids()) > VOLUME_TOLERANCE):
                break
            layer = "CUT_INSIDE" if at_height(depth, thickness) else f"POCKET_{round(depth, 4):g}MM"
            layers.setdefault(layer, []).extend([opening.outer_wire(), *opening.inner_wires()])
        else:
            # Keep all loops in the same XY frame, with the panel's lower left at zero.
            offset = Pos(-bounds.min.X, -bounds.min.Y)
            return {name: [offset * wire for wire in wires]
                    for name, wires in layers.items()}, thickness
    raise ValueError("geometry needs review: expected a flat panel with straight through-cuts or single-sided constant-depth pockets")


def filename_stem(label):
    stem = label.split("__", 2)[1] if label.upper().startswith("CNC__") else label
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._")
    if not safe:
        raise ValueError(f"No usable filename in {label!r}")
    return safe


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", type=Path)
    parser.add_argument("--out", type=Path, help="ZIP output path. Omit for a preview.")
    parser.add_argument("--suffix-duplicates", action="store_true",
                        help="Allow distinct parts with the same name by adding numeric filename suffixes.")
    args = parser.parse_args()
    try:
        panels = read_panels(args.step)
        files = {}
        used_names = set()
        manifest = []
        for panel in panels:
            stem = filename_stem(panel.label)
            filename = f"{stem}.dxf"
            if filename.casefold() in used_names and not args.suffix_duplicates:
                raise ValueError(f"Distinct STEP parts share {filename}. Give each part a unique name or use --suffix-duplicates for a test.")
            suffix = 2
            while filename.casefold() in used_names:
                filename = f"{stem}_{suffix}.dxf"
                suffix += 1
            used_names.add(filename.casefold())
            try:
                layers, thickness = panel_layers(panel.solid)
            except ValueError as error:
                raise ValueError(f"{panel.label}: {error}") from error
            manifest.append({"name": panel.label, "file": filename, "quantity": panel.quantity,
                             "thickness_mm": round(thickness, 4),
                             "layers": {name: len(wires) for name, wires in layers.items()}})
            if args.out:
                exporter = ExportDXF(unit=Unit.MM)
                for name, wires in layers.items():
                    exporter.add_layer(name)
                    exporter.add_shape(wires, layer=name)
                buffer = BytesIO()
                exporter.write(buffer)
                files[filename] = buffer.getvalue()
        report = json.dumps(manifest, indent=2)
        if args.out:
            with ZipFile(args.out, "x", ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", report + "\n")
                for filename, contents in files.items():
                    archive.writestr(filename, contents)
        print(report)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
