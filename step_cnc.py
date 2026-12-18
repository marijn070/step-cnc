# /// script
# requires-python = ">=3.13"
# dependencies = ["build123d==0.14.0"]
# ///
"""Convert CNC-tagged panels from a STEP file or STEP ZIP to layered DXFs."""

import argparse
from dataclasses import dataclass
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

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
    return panels.values()


def input_panels(path):
    if path.suffix.lower() != ".zip":
        for panel in read_panels(path):
            yield panel, None
        return

    with ZipFile(path) as archive, TemporaryDirectory(prefix="step-cnc-") as directory:
        step = Path(directory) / "panel.step"
        seen = set()
        entries = sorted(archive.infolist(), key=lambda entry: bool(
            re.search(r" \(\d+\)$", Path(entry.filename).stem)))
        for entry in entries:
            if entry.is_dir() or Path(entry.filename).suffix.lower() not in {".step", ".stp"}:
                continue
            step.write_bytes(archive.read(entry))
            try:
                for panel in read_panels(step):
                    member = Path(entry.filename)
                    original = member.with_stem(re.sub(r" \(\d+\)$", "", member.stem))
                    key = (original, panel.label)
                    if original != member and key in seen:
                        continue
                    seen.add(key)
                    yield panel, entry.filename
            except ValueError as error:
                raise ValueError(f"{entry.filename}: {error}") from error


def at_height(value, height):
    return abs(value - height) <= LINEAR_TOLERANCE


def flat_faces(shape, height):
    return [
        face for face in shape.faces().filter_by(GeomType.PLANE)
        if at_height(face.bounding_box().min.Z, height)
        and at_height(face.bounding_box().max.Z, height)
    ]


def wire_at_zero(wire):
    return Pos(0, 0, -wire.edges()[0].position_at(0).Z) * wire


def cut_opening(void, thickness):
    bounds = void.bounding_box()
    depth = bounds.max.Z - bounds.min.Z
    if depth <= LINEAR_TOLERANCE:
        return None

    top = flat_faces(void, 0)
    bottom = flat_faces(void, -thickness)
    through = at_height(depth, thickness)
    # Through-cuts must reach both faces. Blind cuts can start from either face.
    if len(top) == 1 and len(bottom) == int(through):
        opening, side = top[0], 1
    elif not through and not top and len(bottom) == 1:
        opening, side = bottom[0], -1
    else:
        return None

    if not flat_faces(void, bounds.min.Z if side == 1 else bounds.max.Z):
        return None
    prism = extrude(opening, amount=depth, dir=(0, 0, -side))
    if (sum(piece.volume for piece in void.cut(prism).solids()) > VOLUME_TOLERANCE
            or sum(piece.volume for piece in prism.cut(void).solids()) > VOLUME_TOLERANCE):
        return None
    return opening, depth, None if through else side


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

        layers = {"CUT_OUTSIDE": [wire_at_zero(outline)]}
        pocket_sides = set()
        for void in stock.cut(local).solids():
            cut = cut_opening(void, thickness)
            if cut is None:
                break
            opening, depth, pocket_side = cut
            boundary = wire_at_zero(opening.outer_wire())
            layer = "CUT_INSIDE"
            if pocket_side is not None:
                pocket_sides.add(pocket_side)
                shared = boundary.intersect(layers["CUT_OUTSIDE"][0])
                edge_open = shared and any(edge.length > LINEAR_TOLERANCE for edge in shared.edges())
                kind = "POCKET_OPEN" if edge_open else "POCKET"
                layer = f"{kind}_{round(depth, 4):g}MM"
            layers.setdefault(layer, []).extend([boundary, *(wire_at_zero(wire) for wire in opening.inner_wires())])
        else:
            if len(pocket_sides) > 1:
                raise ValueError("geometry needs review: pockets open on both faces")
            if pocket_sides == {-1}:
                # View the panel from the side the cutter enters, including its outline.
                backside = Plane(origin=(0, 0, 0), x_dir=(1, 0, 0), z_dir=(0, 0, -1))
                layers = {name: [backside.to_local_coords(wire) for wire in wires]
                          for name, wires in layers.items()}
            corner = layers["CUT_OUTSIDE"][0].bounding_box().min
            offset = Pos(-corner.X, -corner.Y)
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
    parser.add_argument("step", type=Path, help="STEP file or ZIP of STEP files")
    parser.add_argument("--out", type=Path, help="ZIP output path. Omit for a preview.")
    parser.add_argument("--suffix-duplicates", action="store_true",
                        help="Allow distinct parts with the same name by adding numeric filename suffixes.")
    args = parser.parse_args()
    try:
        files = {}
        used_names = set()
        manifest = []
        for panel, source in input_panels(args.step):
            try:
                layers, thickness = panel_layers(panel.solid)
            except ValueError as error:
                raise ValueError(f"{panel.label}: {error}") from error
            stem = filename_stem(panel.label)
            folder = f"{round(thickness, 4):g} mm"
            filename = f"{folder}/{stem}.dxf"
            if filename.casefold() in used_names and not args.suffix_duplicates:
                raise ValueError(f"Distinct STEP parts share {filename}. Give each part a unique name or use --suffix-duplicates for a test.")
            suffix = 2
            while filename.casefold() in used_names:
                filename = f"{folder}/{stem}_{suffix}.dxf"
                suffix += 1
            used_names.add(filename.casefold())
            manifest.append({"name": panel.label, "file": filename, "quantity": panel.quantity if source is None else None,
                             "thickness_mm": round(thickness, 4),
                             "layers": {name: len(wires) for name, wires in layers.items()}})
            if source is not None:
                manifest[-1]["source"] = source
            if args.out:
                exporter = ExportDXF(unit=Unit.MM)
                for name, wires in layers.items():
                    exporter.add_layer(name)
                    exporter.add_shape(wires, layer=name)
                buffer = BytesIO()
                exporter.write(buffer)
                files[filename] = buffer.getvalue()
        if not manifest:
            raise ValueError("No parts with a CNC__ or CNC- label were found")
        report = json.dumps(manifest, indent=2)
        if args.out:
            with ZipFile(args.out, "x", ZIP_DEFLATED) as archive:
                archive.writestr("manifest.json", report + "\n")
                for filename, contents in files.items():
                    archive.writestr(filename, contents)
        print(report)
    except (OSError, ValueError, BadZipFile) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
