"""Rebuild schematic plans and GLBs from TAV.02 (third floor, 1080 x 919 preview).

User-confirmed IDs: upper-left dwelling 7, right dwelling 9. Coordinates in
preview pixels. Scale from the 12.85 m dimension above the larger dwelling.
Wall centre lines, door/window positions and height are approximate.
"""

import json
import struct
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "sister/dossier_assets/RA_FG103_PT1714"
M = 12.85 / 465
# Room rectangles share wall centre lines. Split circulation around the stairwell.
ROOMS = {
    7: [
        ("Camera 1", 100, 143, 295, 281),
        ("Camera 2", 295, 143, 407, 281),
        ("Camera 3", 407, 143, 558, 281),
        ("Camera 4", 90, 281, 253, 368),
        ("Soggiorno", 90, 368, 253, 586),
        ("Cucina", 300, 326, 460, 480),
        ("Bagno", 446, 281, 558, 357),
        ("Rip.", 300, 480, 385, 525),
        ("Disimpegno", 253, 281, 446, 326),
        ("Passaggio", 253, 326, 300, 525),
        ("Ingresso", 253, 525, 350, 586),
        ("Balcone", 46, 380, 90, 580),
        ("Balcone", 460, 357, 548, 465),
    ],
    9: [
        ("Cucina", 574, 466, 777, 550),
        ("Camera 1", 777, 466, 878, 609),
        ("Camera 2", 878, 466, 1057, 609),
        ("Rip.", 646, 550, 681, 612),
        ("Ingresso", 574, 550, 646, 656),
        ("Disimpegno", 681, 550, 777, 656),
        ("Passaggio", 777, 609, 954, 656),
        ("Bagno", 954, 609, 1057, 678),
        ("Soggiorno", 574, 656, 800, 825),
        ("Camera 3", 800, 656, 915, 825),
        ("Camera 4", 915, 678, 1057, 825),
        ("Balcone", 631, 416, 794, 466),
        ("Balcone", 597, 825, 817, 865),
    ],
}
# Wall runs with openings cut out. Horizontal: y, x1, x2. Vertical: x, y1, y2.
# Each opening is (start, width, sill). Zero sill denotes a door.
H = {
    7: [
        (143, 100, 558, (353, 39, 85), (470, 41, 85)),
        (281, 90, 558, (258, 30, 0), (322, 29, 0), (413, 29, 0)),
        (368, 90, 253),
        (326, 300, 446),
        (357, 460, 558),
        (480, 300, 460, (317, 30, 0)),
        (525, 300, 385),
        (586, 90, 350),
    ],
    9: [
        (466, 574, 1057, (665, 39, 0), (799, 39, 85)),
        (550, 574, 777, (702, 31, 0)),
        (609, 777, 1057, (810, 30, 0), (906, 30, 0)),
        (612, 646, 681),
        (656, 574, 954, (596, 38, 0), (830, 31, 0), (920, 29, 0)),
        (678, 954, 1057),
        (825, 574, 1057, (682, 51, 0), (861, 40, 85)),
    ],
}
V = {
    7: [
        (100, 143, 281, (190, 53, 85)),
        (90, 281, 586, (300, 41, 85), (405, 52, 0), (488, 42, 85)),
        (295, 143, 281),
        (407, 143, 281),
        (558, 143, 357, (304, 26, 100)),
        (253, 281, 586, (309, 29, 0), (517, 33, 0)),
        (300, 326, 525, (396, 31, 0)),
        (446, 281, 326, (290, 28, 0)),
        (460, 326, 480, (373, 52, 0)),
        (385, 480, 525),
        (350, 525, 586, (536, 32, 0)),
    ],
    9: [
        (574, 466, 825, (564, 33, 0)),
        (1057, 466, 825, (514, 42, 85), (622, 28, 110), (737, 41, 85)),
        (777, 466, 609),
        (878, 466, 609),
        (646, 550, 612),
        (681, 550, 612, (566, 30, 0)),
        (954, 609, 678, (620, 29, 0)),
        (800, 656, 825),
        (915, 656, 825),
    ],
}


def glb(nodes, colors):
    # Reuse a single unit cube with a mesh per material.
    vertices = []
    for axis in range(3):
        for sign in (-1, 1):
            for u, v in [(-1, -1), (1, -1), (1, 1), (-1, -1), (1, 1), (-1, 1)]:
                point = [sign / 2, u / 2, sign * v / 2]
                vertices.extend(point[-axis:] + point[:-axis])
    binary = struct.pack("<108f", *vertices)
    doc = {
        "asset": {"version": "2.0", "generator": "SISTER · TAV.02 · Ricostruzione indicativa"},
        "scene": 0,
        "scenes": [{"nodes": list(range(len(nodes)))}],
        "nodes": nodes,
        "buffers": [{"byteLength": len(binary)}],
        "bufferViews": [{"buffer": 0, "byteLength": len(binary)}],
        "accessors": [
            {"bufferView": 0, "componentType": 5126, "count": 36, "type": "VEC3", "min": [-0.5] * 3, "max": [0.5] * 3}
        ],
        "materials": [
            {
                "pbrMetallicRoughness": {
                    "metallicFactor": 0,
                    "roughnessFactor": 0.85,
                    "baseColorFactor": [(v / 255) ** 2.2 for v in bytes.fromhex(c)] + [1],
                }
            }
            for c in colors
        ],
        "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "material": i}]} for i in range(len(colors))],
    }
    data = json.dumps(doc, separators=(",", ":")).encode()
    data += b" " * (-len(data) % 4)
    return (
        struct.pack("<4s4I", b"glTF", 2, 28 + len(data) + len(binary), len(data), 0x4E4F534A)
        + data
        + struct.pack("<I4s", len(binary), b"BIN\0")
        + binary
    )


def build(unit):
    rooms = ROOMS[unit]
    left, top = min(r[1] for r in rooms), min(r[2] for r in rooms)
    width, height = max(r[3] for r in rooms) - left, max(r[4] for r in rooms) - top
    nodes, colors, shapes, labels = [], [], [], []

    def box(name, x, y, w, h, bottom, depth, color, ink=None):
        if color not in colors:
            colors.append(color)
        nodes.append(
            dict(
                name=name,
                mesh=colors.index(color),
                scale=[w * M, depth, h * M],
                translation=[(x + w / 2 - left) * M, bottom + depth / 2, (y + h / 2 - top) * M],
            )
        )
        shapes.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" fill="#{ink or color}"/>')

    area = 0
    for name, x, y, a, b in rooms:
        balcony = name == "Balcone"
        color = "cee3db" if balcony else "d3e6ee" if name in ("Bagno", "Cucina") else "f3e5cd"
        box(name, x, y, a - x, b - y, -0.15, 0.15, color)
        if balcony:
            if a - x < b - y:
                box("Parapetto", x, y, 3, b - y, 0, 1, "779d96")
            else:
                edge = y if y == 416 else b - 3
                box("Parapetto", x, edge, a - x, 3, 0, 1, "779d96")
        size = ((a - x) * M - 0.15) * ((b - y) * M - 0.15)
        if not balcony:
            area += size
        cx, cy = (x + a) / 2, (y + b) / 2
        angle = -90 if a - x < 65 else 0
        labels.append(
            f'<g transform="translate({cx} {cy}) rotate({angle})"><text y="-2">{name}</text>'
            f'<text y="11" font-size="9" fill="#466469">≈ {size:.1f} m²</text></g>'
        )
    if unit == 9:
        box("Ingresso", 646, 612, 35, 44, -0.15, 0.15, "f3e5cd")
        box("Camera 4", 915, 656, 39, 22, -0.15, 0.15, "f3e5cd")
        area += (35 * 44 + 39 * 22) * M * M
    for vertical, runs in [(False, H[unit]), (True, V[unit])]:
        for fixed, start, end, *gaps in runs:
            for pos, length, sill in [*gaps, (end, 0, 0)]:

                def segment(name, p, n, z, depth, color, ink):
                    rect = (fixed - 2, p, 4, n) if vertical else (p, fixed - 2, n, 4)
                    box(name, *rect, z, depth, color, ink)

                segment("Parete", start, pos - start, 0, 2.8, "eeeae1", "263e49")
                if sill:
                    segment("Finestra", pos, length, 0, sill / 100, "e1e6e5", "52a8b8")
                start = pos + length
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="{left - 20} {top - 45} {width + 40} {height + 90}"
        font-family="system-ui,sans-serif" font-size="10" text-anchor="middle" fill="#203c45">
        <text x="{left + width / 2}" y="{top - 19}" font-size="14">Dante · Sub {unit} · Piano terzo · Ipotesi da TAV.02</text>
        {"".join(shapes)}{"".join(labels)}
        <text x="{left + width / 2}" y="{top + height + 25}">Interno ≈ {area:.1f} m² · Stima grafica indicativa · Balconi esclusi</text>
        </svg>"""
    (OUT / f"sub{unit}.svg").write_text(svg)
    (OUT / f"sub{unit}.glb").write_bytes(glb(nodes, colors))


if __name__ == "__main__":
    for number in (7, 9):
        build(number)
