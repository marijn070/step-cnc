# /// script
# requires-python = ">=3.13"
# dependencies = ["build123d==0.14.0"]
# ///
"""Convert CNC-tagged panels from a STEP file or STEP ZIP to layered DXFs."""

import argparse
import csv
import json
import math
import re
from dataclasses import dataclass
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, BadZipFile, ZipFile

from build123d import (
    ExportDXF,
    ExportSVG,
    Face,
    GeomType,
    Plane,
    Pos,
    Shape,
    Unit,
    Vector,
    extrude,
)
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
POCKET_OVERRUN = 5.0  # mm past the panel edge
OUTSIDE_COLOR = "yellow"
INSIDE_COLOR = "green"
# Layer colors, as an AutoCAD Color Index and the matching true color. Writing
# both means CAM software that reads either form shows the same color.
COLORS = {
    "red": (1, 0xFF0000),
    "yellow": (2, 0xFFFF00),
    "green": (3, 0x00FF00),
    "cyan": (4, 0x00FFFF),
    "blue": (5, 0x0000FF),
    "magenta": (6, 0xFF00FF),
    "white": (7, 0xFFFFFF),
    "none": None,
}
SVG_NAMESPACE = "http://www.w3.org/2000/svg"
# The overview sheet, in pixels at its natural size. It carries the layer
# colors, so it is drawn on the dark background those colors are meant for.
SHEET_WIDTH = 1860
SHEET_MARGIN = 54
SHEET_GAP = 34
SHEET_HEAD = 108
SHEET_LABEL = 62
SHEET_COLUMNS = 3
SHEET_ROW_HEIGHT = 0.72  # of a column, at most
SHEET_STROKE = 1.5  # px
SHEET_BACKGROUND = "#131313"
SHEET_TEXT = "#e8e8e8"
SHEET_MUTED = "#8a8a8a"
SHEET_POCKET = "#FF5FC8"  # pockets carry no DXF color of their own
SHEET_PLAIN = "#CFCFCF"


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
            label = next(
                (
                    name
                    for name in (step_label(definition), step_label(instance))
                    if name.upper().startswith(("CNC__", "CNC-"))
                ),
                None,
            )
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
        found = {}
        entries = sorted(
            archive.infolist(),
            key=lambda entry: bool(re.search(r" \(\d+\)$", Path(entry.filename).stem)),
        )
        for entry in entries:
            if entry.is_dir() or Path(entry.filename).suffix.lower() not in {".step", ".stp"}:
                continue
            step.write_bytes(archive.read(entry))
            try:
                for panel in read_panels(step):
                    member = Path(entry.filename)
                    original = member.with_stem(re.sub(r" \(\d+\)$", "", member.stem))
                    key = (original, panel.label)
                    # Onshape writes one file per instance and numbers the repeats,
                    # so the numbered siblings of a file are further copies of it.
                    if original != member and key in found:
                        found[key][0].quantity += panel.quantity
                        continue
                    found[key] = (panel, entry.filename)
            except ValueError as error:
                raise ValueError(f"{entry.filename}: {error}") from error
        yield from found.values()


def at_height(value, height):
    return abs(value - height) <= LINEAR_TOLERANCE


def flat_faces(shape, height):
    return [
        face
        for face in shape.faces().filter_by(GeomType.PLANE)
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
    if (
        sum(piece.volume for piece in void.cut(prism).solids()) > VOLUME_TOLERANCE
        or sum(piece.volume for piece in prism.cut(void).solids()) > VOLUME_TOLERANCE
    ):
        return None
    return opening, depth, None if through else side


def open_edges(boundary, outline):
    """The stretches where a pocket footprint runs out to the panel outline."""
    shared = boundary.intersect(outline)
    if not shared:
        return []
    return [edge for edge in shared.edges() if edge.length > LINEAR_TOLERANCE]


def outward_direction(edge, panel):
    """The in-plane normal of an outline edge, pointing out of the panel.

    For a curved edge this is the normal at its middle, so the overrun of a
    pocket that opens along a curve is measured there.
    """
    middle = edge.position_at(0.5)
    tangent = edge.tangent_at(0.5)
    normal = Vector(tangent.Y, -tangent.X, 0).normalized()
    if panel.is_inside(middle + normal * (10 * LINEAR_TOLERANCE)):
        normal = -normal
    return tuple(round(value, 6) for value in normal)


def extend_past_edge(boundary, outline, edges, distance):
    """Run the walls of an edge-open pocket past the panel edge.

    The cutter then leaves the panel on the open side instead of stopping in the
    edge. Each open stretch slides its own copy of the footprint outwards, and
    only the part beyond the outline is kept, so the pocket keeps its shape
    everywhere inside the panel.
    """
    panel = Face(outline)
    footprint = Face(boundary)
    overruns = []
    for direction in sorted({outward_direction(edge, panel) for edge in edges}):
        step = Vector(*direction) * distance
        beyond = (Pos(*step) * footprint).cut(panel)
        if beyond.faces():
            overruns.append((step, beyond))
    skirts = [face for _, beyond in overruns for face in beyond.faces()]
    # Two open stretches that meet at a corner of the outline leave the corner
    # between their overruns standing. Each overrun stepped along the other
    # covers it, and reaches nothing else.
    for index, (step, beyond) in enumerate(overruns):
        for other_step, other in overruns[index + 1 :]:
            corner = (Pos(*other_step) * beyond).intersect(Pos(*step) * other)
            skirts.extend(corner.faces())
    if not skirts:
        return boundary
    faces = footprint.fuse(*skirts).clean().faces()
    if len(faces) != 1:
        raise ValueError("geometry needs review: pocket overrun splits the footprint")
    return faces[0].outer_wire()


def panel_layers(solid, overrun=POCKET_OVERRUN):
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
                outline_wire = layers["CUT_OUTSIDE"][0]
                edges = open_edges(boundary, outline_wire)
                if edges and overrun > 0:
                    boundary = extend_past_edge(boundary, outline_wire, edges, overrun)
                kind = "POCKET_OPEN" if edges else "POCKET"
                layer = f"{kind}_{round(depth, 4):g}MM"
            layers.setdefault(layer, []).extend(
                [boundary, *(wire_at_zero(wire) for wire in opening.inner_wires())]
            )
        else:
            if len(pocket_sides) > 1:
                raise ValueError("geometry needs review: pockets open on both faces")
            if pocket_sides == {-1}:
                # View the panel from the side the cutter enters, including its outline.
                backside = Plane(origin=(0, 0, 0), x_dir=(1, 0, 0), z_dir=(0, 0, -1))
                layers = {
                    name: [backside.to_local_coords(wire) for wire in wires]
                    for name, wires in layers.items()
                }
            corner = layers["CUT_OUTSIDE"][0].bounding_box().min
            offset = Pos(-corner.X, -corner.Y)
            return {
                name: [offset * wire for wire in wires] for name, wires in layers.items()
            }, thickness
    raise ValueError(
        "geometry needs review: expected a flat panel with straight through-cuts or single-sided constant-depth pockets"
    )


def filename_stem(label):
    stem = label.split("__", 2)[1] if label.upper().startswith("CNC__") else label
    safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._")
    if not safe:
        raise ValueError(f"No usable filename in {label!r}")
    return safe


def add_layer(exporter, name, color):
    """Add a DXF layer, colored for both true-color and index-color readers."""
    exporter.add_layer(name, color=None if color is None else color[1])
    if color is not None:
        # The exporter writes the true color only, which software older than
        # DXF R2004 ignores in favour of the color index.
        exporter._document.layers.get(name).dxf.color = color[0]


def listing_order(entry):
    """How the parts list and the overview sheet are both sorted."""
    return entry["thickness_mm"], entry["file"]


def sheet_color(layer, colors):
    """The color a layer is drawn in on the overview sheet."""
    color = colors.get(layer)
    if color is not None:
        return f"#{color[1]:06X}"
    return SHEET_POCKET if layer.startswith("POCKET") else SHEET_PLAIN


def extent(wires):
    """The box (left, bottom, right, top) the wires occupy, in millimetres."""
    boxes = [wire.bounding_box() for wire in wires]
    return (
        min(box.min.X for box in boxes),
        min(box.min.Y for box in boxes),
        max(box.max.X for box in boxes),
        max(box.max.Y for box in boxes),
    )


def part_drawing(layers, colors, line_weight):
    """One part's contours as an SVG group, in millimetres with Y pointing up."""
    exporter = ExportSVG(unit=Unit.MM, margin=0, fit_to_stroke=False)
    for name, wires in layers.items():
        exporter.add_layer(name, line_color=sheet_color(name, colors), line_weight=line_weight)
        exporter.add_shape(wires, layer=name)
    buffer = BytesIO()
    exporter.write(buffer)
    group = ElementTree.fromstring(buffer.getvalue()).find(f"{{{SVG_NAMESPACE}}}g")
    return ElementTree.tostring(group, encoding="unicode")


def parts_sheet(parts, colors, title):
    """One page of every part, drawn to a single scale and labelled.

    Drawn to one scale so that the parts can be compared, and labelled with the
    size of the panel itself, which the overrun of an edge-open pocket reaches
    past.
    """
    parts = sorted(parts, key=lambda part: listing_order(part[0]))
    boxes = [
        (
            extent([wire for wires in layers.values() for wire in wires]),
            extent(layers["CUT_OUTSIDE"]),
        )
        for _, layers in parts
    ]
    widest = max(drawn[2] - drawn[0] for drawn, _ in boxes)
    tallest = max(drawn[3] - drawn[1] for drawn, _ in boxes)
    column_width = (
        SHEET_WIDTH - 2 * SHEET_MARGIN - (SHEET_COLUMNS - 1) * SHEET_GAP
    ) / SHEET_COLUMNS
    scale = min(column_width / widest, column_width * SHEET_ROW_HEIGHT / tallest)
    cell_height = tallest * scale + SHEET_LABEL
    rows = math.ceil(len(parts) / SHEET_COLUMNS)
    height = SHEET_HEAD + rows * cell_height + (rows - 1) * SHEET_GAP + SHEET_MARGIN
    panels = sum(entry["quantity"] for entry, _ in parts)

    out = [
        (
            f'<svg xmlns="{SVG_NAMESPACE}" width="{SHEET_WIDTH}" height="{height:.0f}" '
            f'viewBox="0 0 {SHEET_WIDTH} {height:.0f}" '
            'font-family="Inter, Helvetica, Arial, sans-serif">'
        ),
        f'<rect width="100%" height="100%" fill="{SHEET_BACKGROUND}"/>',
        (
            f'<text x="{SHEET_MARGIN}" y="56" fill="{SHEET_TEXT}" font-size="34" '
            f'font-weight="600">{escape(title)}</text>'
        ),
        (
            f'<text x="{SHEET_MARGIN}" y="84" fill="{SHEET_MUTED}" font-size="19">'
            f"{len(parts)} parts, {panels} panels</text>"
        ),
    ]
    key = SHEET_WIDTH - SHEET_MARGIN - 330
    for name, layer in (
        ("Outside", "CUT_OUTSIDE"),
        ("Through", "CUT_INSIDE"),
        ("Pocket", "POCKET"),
    ):
        out.append(
            f'<line x1="{key}" y1="70" x2="{key + 26}" y2="70" '
            f'stroke="{sheet_color(layer, colors)}" stroke-width="3"/>'
            f'<text x="{key + 34}" y="76" fill="{SHEET_MUTED}" font-size="18">{name}</text>'
        )
        key += 110

    for index, ((entry, layers), (drawn, panel)) in enumerate(zip(parts, boxes)):
        column, row = index % SHEET_COLUMNS, index // SHEET_COLUMNS
        left = SHEET_MARGIN + column * (column_width + SHEET_GAP)
        top = SHEET_HEAD + row * (cell_height + SHEET_GAP)
        # Center the part in its cell, and sit every row of parts on one line.
        x = left + (column_width - (drawn[2] - drawn[0]) * scale) / 2
        y = top + (tallest - (drawn[3] - drawn[1])) * scale / 2
        out.append(
            f'<g transform="translate({x - drawn[0] * scale:.3f} '
            f'{y + drawn[3] * scale:.3f}) scale({scale:.6f})">'
            + part_drawing(layers, colors, SHEET_STROKE / scale)
            + "</g>"
        )
        middle = left + column_width / 2
        base = top + tallest * scale
        out.append(
            f'<text x="{middle:.1f}" y="{base + 34:.1f}" fill="{SHEET_TEXT}" '
            f'font-size="22" font-weight="600" text-anchor="middle">'
            f"{escape(Path(entry['file']).stem)}</text>"
            f'<text x="{middle:.1f}" y="{base + 56:.1f}" fill="{SHEET_MUTED}" '
            f'font-size="18" text-anchor="middle">{entry["quantity"]}x &#183; '
            f"{entry['thickness_mm']:g} mm &#183; {panel[2] - panel[0]:.0f} "
            f"&#215; {panel[3] - panel[1]:.0f} mm</text>"
        )
    out.append("</svg>")
    return "\n".join(out)


def parts_csv(manifest):
    """A cutting list for the machine shop: one row per part, with its count."""
    buffer = StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["Part", "Quantity", "Thickness (mm)", "File"])
    for part in sorted(manifest, key=listing_order):
        writer.writerow(
            [
                part["name"],
                part["quantity"],
                f"{part['thickness_mm']:g}",
                part["file"],
            ]
        )
    return buffer.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", type=Path, help="STEP file or ZIP of STEP files")
    parser.add_argument("--out", type=Path, help="ZIP output path. Omit for a preview.")
    parser.add_argument(
        "--suffix-duplicates",
        action="store_true",
        help="Allow distinct parts with the same name by adding numeric filename suffixes.",
    )
    parser.add_argument(
        "--outside-color",
        choices=list(COLORS),
        default=OUTSIDE_COLOR,
        help="Color of the CUT_OUTSIDE layer. Default: %(default)s",
    )
    parser.add_argument(
        "--inside-color",
        choices=list(COLORS),
        default=INSIDE_COLOR,
        help="Color of the CUT_INSIDE layer of through-cuts. Default: %(default)s",
    )
    parser.add_argument(
        "--no-sheet",
        action="store_true",
        help="Leave out parts.svg, the overview sheet of every part in the output.",
    )
    parser.add_argument(
        "--pocket-overrun",
        type=float,
        default=POCKET_OVERRUN,
        metavar="MM",
        help="Run the walls of a pocket that reaches a panel edge this far past "
        "that edge, so the cutter finishes the cut. 0 keeps the pocket footprint "
        "closed at the edge. Default: %(default)s",
    )
    args = parser.parse_args()
    colors = {
        "CUT_OUTSIDE": COLORS[args.outside_color],
        "CUT_INSIDE": COLORS[args.inside_color],
    }
    try:
        if args.pocket_overrun < 0:
            raise ValueError("--pocket-overrun cannot be negative")
        files = {}
        used_names = set()
        manifest = []
        drawings = []
        for panel, source in input_panels(args.step):
            try:
                layers, thickness = panel_layers(panel.solid, args.pocket_overrun)
            except ValueError as error:
                raise ValueError(f"{panel.label}: {error}") from error
            stem = filename_stem(panel.label)
            folder = f"{round(thickness, 4):g} mm"
            filename = f"{folder}/{stem}.dxf"
            if filename.casefold() in used_names and not args.suffix_duplicates:
                raise ValueError(
                    f"Distinct STEP parts share {filename}. Give each part a unique name or use --suffix-duplicates for a test."
                )
            suffix = 2
            while filename.casefold() in used_names:
                filename = f"{folder}/{stem}_{suffix}.dxf"
                suffix += 1
            used_names.add(filename.casefold())
            manifest.append(
                {
                    "name": panel.label,
                    "file": filename,
                    "quantity": panel.quantity,
                    "thickness_mm": round(thickness, 4),
                    "layers": {name: len(wires) for name, wires in layers.items()},
                }
            )
            if source is not None:
                manifest[-1]["source"] = source
            if args.out:
                drawings.append((manifest[-1], layers))
                exporter = ExportDXF(unit=Unit.MM)
                for name, wires in layers.items():
                    add_layer(exporter, name, colors.get(name))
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
                archive.writestr("parts.csv", parts_csv(manifest))
                if not args.no_sheet:
                    archive.writestr(
                        "parts.svg", parts_sheet(drawings, colors, args.out.stem) + "\n"
                    )
                for filename, contents in files.items():
                    archive.writestr(filename, contents)
        print(report)
    except (OSError, ValueError, BadZipFile) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
