"""Build the floor plan, 3D model and viewer of a cadastral-unit dossier from a traced spec.

The spec (JSON; example: ``<SISTER_UNIT_DOSSIERS_LOCAL_BASE>/RA_FG101_PT2_SUB62/spec.json``) lists walls,
openings and rooms in pixels of the source planimetria, with its scale (px per metre) and origin. Outputs, next to the spec:

- ``floorplan.svg``: vector redraw (cm) with room names, net areas and heights;
- ``model.glb``: walls, floors, glazing, one node per room (``extras``: name, area, height);
- ``viewer.html``: self-contained viewer (three.js inlined: the viewer route's CSP allows inline scripts only);
- ``preview.png`` / ``preview-top.png``: renders of the viewer (headless Chromium);
- ``manifest.json``: what ``unit_dossiers.offline_manifest`` lists for the dossier page.

A spec with ``derive_walls`` describes a whole floor by its rooms instead (walls = shell + gaps between rooms;
see ``DerivedGeometry``). Run: ``python -m sister.command_tools.build_unit_model <dir>/spec.json [--no-previews]``.
The geometry is a schematic redraw of a drawing (±10 cm at 1:200), never a survey.
A spec with ``finishes`` also gets procedural textures, glazed partitions, pillars, beams, vaults, door leaves and
fixtures (``unit_model_finishes``); without it the output is byte-for-byte the plain model.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import html
import json
import math
import re
import struct
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shapely.geometry import Polygon, box
from shapely.ops import unary_union

THREE_JS = Path(__file__).resolve().parents[1] / "static" / "vendor" / "three-0.160.1" / "three.module.min.js"

# Opening heights (m): [bottom, top] of the void; glazing fills it.
OPENING_HEIGHTS = {
    "door": (0.0, 2.10),
    "sliding": (0.0, 2.10),
    "window": (0.90, 2.20),
    "glazing": (0.0, 2.50),
    "garage": (0.0, 2.30),
}
FLOOR_COLORS = {
    "office": "#c9a57a",
    "hall": "#d8cdbb",
    "bath": "#c9d9df",
    "storage": "#bdb7ab",
    "loggia": "#c79373",
    "garage": "#c4beb3",
    "stair": "#cdc3b2",
    "cellar": "#d39b5f",
    "common": "#7fb3a6",
}
PLAN_FILLS = {
    "office": "#f4efe6",
    "hall": "#f7efd9",
    "bath": "#dfeef5",
    "storage": "#ececec",
    "loggia": "#f3e3d6",
    "garage": "#efede8",
    "stair": "#ece6da",
    "cellar": "#f6dfc2",
    "common": "#d5ece5",
}
HIGHLIGHT_STROKE = "#b4531b"
# Indicative weights for the estimate shown next to the visura's superficie catastale.
ACCESSORY_WEIGHTS = {"storage": 0.5, "loggia": 0.3}


class Geometry:
    """Spec in source pixels → metres (x east, y south) with wall pieces split around openings."""

    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        source = spec["source"]
        self.scale = float(source["px_per_m"])
        self.ox, self.oy = (float(value) for value in source["origin_px"])
        self.default_height = float(spec.get("wall_height_m", 3.0))
        self.walls = [self._wall(item) for item in spec["walls"]]
        self.openings = [self._opening(item) for item in spec.get("openings", [])]
        self.rooms = [self._room(index, item) for index, item in enumerate(spec["rooms"], start=1)]
        # Free-standing pillars (``pillars``: [x0, y0, x1, y1] px) count as wall for the net areas.
        self.pillars = [
            box(
                min(self.mx(x0), self.mx(x1)),
                min(self.my(y0), self.my(y1)),
                max(self.mx(x0), self.mx(x1)),
                max(self.my(y0), self.my(y1)),
            )
            for x0, y0, x1, y1 in spec.get("pillars", [])
        ]
        self.wall_area = unary_union([wall["footprint"] for wall in self.walls] + self.pillars)
        self.room_union = unary_union([room["polygon"] for room in self.rooms])
        for room in self.rooms:
            room["net"] = room["polygon"].difference(self.wall_area)
            room["area"] = round(room["net"].area, 2)

    def mx(self, px: float) -> float:
        return (px - self.ox) / self.scale

    def my(self, py: float) -> float:
        return (py - self.oy) / self.scale

    def _wall(self, item: dict[str, Any]) -> dict[str, Any]:
        (ax, ay), (bx, by) = item["a"], item["b"]
        if ax != bx and ay != by:
            raise ValueError(f"Wall {item.get('name')!r} is not axis-aligned")
        horizontal = ay == by
        t = float(item.get("t", 0.15))
        start, end = sorted((self.mx(ax), self.mx(bx)) if horizontal else (self.my(ay), self.my(by)))
        at = self.my(ay) if horizontal else self.mx(ax)
        # Extend by half the thickness so corners close.
        start, end = start - t / 2, end + t / 2
        footprint = box(start, at - t / 2, end, at + t / 2) if horizontal else box(at - t / 2, start, at + t / 2, end)
        return {
            "name": item.get("name", "Muro"),
            "horizontal": horizontal,
            "at": at,
            "start": start,
            "end": end,
            "t": t,
            "h": float(item.get("h", self.default_height)),
            "footprint": footprint,
            "type": item.get("type", "solid"),
            "post_spacing": item.get("post_spacing", 1.0),
            "transoms": item.get("transoms", (0.9, 2.1)),
        }

    def _opening(self, item: dict[str, Any]) -> dict[str, Any]:
        horizontal = item["orientation"] == "h"
        convert_along = self.mx if horizontal else self.my
        convert_across = self.my if horizontal else self.mx
        start, end = sorted(convert_along(value) for value in item["range"])
        kind = item["kind"]
        if kind not in OPENING_HEIGHTS:
            raise ValueError(f"Unknown opening kind {kind!r}")
        return {
            "kind": kind,
            "name": item.get("name")
            or {"door": "Porta", "sliding": "Porta scorrevole", "window": "Finestra", "glazing": "Vetrata"}[kind],
            "horizontal": horizontal,
            "at": convert_across(item["at"]),
            "start": start,
            "end": end,
            "swing": int(item.get("swing", 1)),
            # ``sill`` / ``head`` (m) override the kind's default heights (e.g. a high window over a stair).
            "heights": (
                float(item.get("sill", OPENING_HEIGHTS[kind][0])),
                float(item.get("head", OPENING_HEIGHTS[kind][1])),
            ),
            "leaf": item.get("leaf"),
            "hinge": item.get("hinge", "start"),  # side of the range the leaf turns on: start | end
            "frame": item.get("frame"),
            "shutters": bool(item.get("shutters")),
        }

    def _room(self, index: int, item: dict[str, Any]) -> dict[str, Any]:
        rects = [(self.mx(x0), self.my(y0), self.mx(x1), self.my(y1)) for x0, y0, x1, y1 in item["rects"]]
        polygon = unary_union([box(*rect) for rect in rects])
        return {
            "id": f"room{index}",
            "name": item["name"],
            "label": item.get("label", item["name"]),
            "kind": item.get("kind", "office"),
            "height": float(item.get("height", self.default_height)),
            "accessory": item.get("accessory"),
            "rects": rects,
            "polygon": polygon,
            "spec": item,
        }

    def opening_footprint(self, opening: dict[str, Any], depth: float = 0.5) -> Polygon:
        """Plan rectangle of an opening, ``depth`` m either side of its wall (to cut linings at doors/windows)."""
        at = opening["at"]
        if opening["horizontal"]:
            return box(opening["start"], at - depth, opening["end"], at + depth)
        return box(at - depth, opening["start"], at + depth, opening["end"])

    def openings_on(self, wall: dict[str, Any]) -> list[dict[str, Any]]:
        return sorted(
            (
                opening
                for opening in self.openings
                if opening["horizontal"] == wall["horizontal"]
                and abs(opening["at"] - wall["at"]) <= wall["t"] / 2 + 0.05
                and opening["end"] > wall["start"]
                and opening["start"] < wall["end"]
            ),
            key=lambda opening: opening["start"],
        )

    def wall_pieces(self, wall: dict[str, Any]) -> list[tuple[float, float, float, float]]:
        """(start, end, bottom, top) along the wall: solid runs plus the parts above and below each opening."""
        pieces = []
        cursor = wall["start"]
        for opening in self.openings_on(wall):
            if opening["start"] > cursor:
                pieces.append((cursor, opening["start"], 0.0, wall["h"]))
            bottom, top = opening["heights"]
            if bottom > 0:
                pieces.append((opening["start"], opening["end"], 0.0, bottom))
            if top < wall["h"]:
                pieces.append((opening["start"], opening["end"], top, wall["h"]))
            cursor = max(cursor, opening["end"])
        if cursor < wall["end"]:
            pieces.append((cursor, wall["end"], 0.0, wall["h"]))
        return pieces

    def surfaces(self) -> dict[str, float]:
        main = [room for room in self.rooms if not room["accessory"]]
        gross_main = unary_union([room["polygon"] for room in main]).buffer(0.15, join_style=2)
        result = {
            "net_main_m2": round(sum(room["area"] for room in main), 2),
            "gross_main_m2": round(gross_main.area, 2),
        }
        weighted = gross_main.area
        for kind, weight in ACCESSORY_WEIGHTS.items():
            rooms = [room for room in self.rooms if room["accessory"] == kind]
            if not rooms:
                continue
            gross = unary_union([room["polygon"] for room in rooms]).buffer(0.1, join_style=2).difference(gross_main)
            result[f"gross_{kind}_m2"] = round(gross.area, 2)
            weighted += gross.area * weight
        result["weighted_m2"] = round(weighted, 2)
        return result


# ---------------------------------------------------------------- GLB


class GlbBuilder:
    def __init__(self) -> None:
        self.bin = bytearray()
        self.doc: dict[str, Any] = {
            "asset": {"version": "2.0", "generator": "sister build_unit_model"},
            "scene": 0,
            "scenes": [{"nodes": []}],
            "nodes": [],
            "meshes": [],
            "materials": [],
            "accessors": [],
            "bufferViews": [],
            "buffers": [],
        }
        self.material_ids: dict[tuple, int] = {}
        self.uv_repeat: dict[int, float] = {}  # material → metres per texture repeat (textured materials only)

    def material(
        self, color: str, alpha: float = 1.0, roughness: float = 0.8, metallic: float = 0, texture: int | None = None
    ) -> int:
        key = (color, alpha, roughness, metallic, texture)
        if key not in self.material_ids:
            rgb = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
            material = {
                "pbrMetallicRoughness": {
                    "baseColorFactor": [*rgb, alpha],
                    "metallicFactor": metallic,
                    "roughnessFactor": roughness,
                }
            }
            if texture is not None:
                material["pbrMetallicRoughness"]["baseColorTexture"] = {"index": texture}
            if alpha < 1:
                material["alphaMode"] = "BLEND"
            material["doubleSided"] = True
            self.material_ids[key] = len(self.doc["materials"])
            self.doc["materials"].append(material)
        return self.material_ids[key]

    def texture(self, data: bytes, mime: str = "image/jpeg") -> int:
        """Embed an image (repeat-wrapped) and return its texture index."""
        if "textures" not in self.doc:
            self.doc.update(
                images=[],
                textures=[],
                samplers=[{"wrapS": 10497, "wrapT": 10497, "magFilter": 9729, "minFilter": 9987}],
            )
        view = len(self.doc["bufferViews"])
        while len(self.bin) % 4:
            self.bin.append(0)
        self.doc["bufferViews"].append({"buffer": 0, "byteOffset": len(self.bin), "byteLength": len(data)})
        self.bin.extend(data)
        self.doc["images"].append({"bufferView": view, "mimeType": mime})
        self.doc["textures"].append({"sampler": 0, "source": len(self.doc["images"]) - 1})
        return len(self.doc["textures"]) - 1

    def finish(self, name: str) -> int:
        """Material of a named procedural finish (``unit_model_finishes.FINISHES``), UV-mapped in metres."""
        from .unit_model_finishes import finish_params, texture_bytes

        key = ("finish", name)
        if key not in self.material_ids:
            repeat, roughness = finish_params(name)
            material = self.material("#ffffff", roughness=roughness, texture=self.texture(texture_bytes(name)))
            self.uv_repeat[material] = repeat
            self.material_ids[key] = material
        return self.material_ids[key]

    def _view(self, data: bytes, target: int) -> int:
        while len(self.bin) % 4:
            self.bin.append(0)
        self.doc["bufferViews"].append(
            {"buffer": 0, "byteOffset": len(self.bin), "byteLength": len(data), "target": target}
        )
        self.bin.extend(data)
        return len(self.doc["bufferViews"]) - 1

    def _accessor(self, view: int, component: int, count: int, kind: str, **extra) -> int:
        self.doc["accessors"].append(
            {"bufferView": view, "componentType": component, "count": count, "type": kind, **extra}
        )
        return len(self.doc["accessors"]) - 1

    def add(self, name: str, boxes: list[tuple[float, ...]], material: int, extras: dict[str, Any]) -> None:
        """Add one node made of axis-aligned boxes (x0, x1, y0, y1, z0, z1) in glTF axes (y up)."""
        positions: list[float] = []
        normals: list[float] = []
        indices: list[int] = []
        for x0, x1, y0, y1, z0, z1 in boxes:
            faces = (
                ((1, 0, 0), [(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)]),
                ((-1, 0, 0), [(x0, y0, z1), (x0, y1, z1), (x0, y1, z0), (x0, y0, z0)]),
                ((0, 1, 0), [(x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0)]),
                ((0, -1, 0), [(x0, y0, z1), (x0, y0, z0), (x1, y0, z0), (x1, y0, z1)]),
                ((0, 0, 1), [(x1, y0, z1), (x1, y1, z1), (x0, y1, z1), (x0, y0, z1)]),
                ((0, 0, -1), [(x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)]),
            )
            for normal, quad in faces:
                base = len(positions) // 3
                for vertex in quad:
                    positions.extend(vertex)
                    normals.extend(normal)
                indices.extend((base, base + 1, base + 2, base, base + 2, base + 3))
        self.add_mesh(name, positions, normals, indices, material, extras)

    def add_mesh(
        self,
        name: str,
        positions: list[float],
        normals: list[float],
        indices: list[int],
        material: int,
        extras: dict[str, Any],
    ) -> None:
        """Add one node from raw triangles (glTF axes: x east, y up, z south)."""
        if not indices:
            return
        count = len(positions) // 3
        xs, ys, zs = positions[0::3], positions[1::3], positions[2::3]
        position = self._accessor(
            self._view(struct.pack(f"<{len(positions)}f", *positions), 34962),
            5126,
            count,
            "VEC3",
            min=[min(xs), min(ys), min(zs)],
            max=[max(xs), max(ys), max(zs)],
        )
        normal = self._accessor(self._view(struct.pack(f"<{len(normals)}f", *normals), 34962), 5126, count, "VEC3")
        index = self._accessor(
            self._view(struct.pack(f"<{len(indices)}I", *indices), 34963), 5125, len(indices), "SCALAR"
        )
        attributes = {"POSITION": position, "NORMAL": normal}
        if material in self.uv_repeat:
            # World-space planar mapping on the dominant normal axis: textures keep their real size on every face.
            repeat = self.uv_repeat[material]
            uvs: list[float] = []
            for i in range(count):
                x, y, z = positions[3 * i : 3 * i + 3]
                nx, ny, nz = (abs(value) for value in normals[3 * i : 3 * i + 3])
                if ny >= nx and ny >= nz:
                    uvs.extend((x / repeat, z / repeat))
                elif nx >= nz:
                    uvs.extend((z / repeat, -y / repeat))
                else:
                    uvs.extend((x / repeat, -y / repeat))
            attributes["TEXCOORD_0"] = self._accessor(
                self._view(struct.pack(f"<{len(uvs)}f", *uvs), 34962), 5126, count, "VEC2"
            )
        self.doc["meshes"].append(
            {"name": name, "primitives": [{"attributes": attributes, "indices": index, "material": material}]}
        )
        self.doc["nodes"].append({"name": name, "mesh": len(self.doc["meshes"]) - 1, "extras": extras})
        self.doc["scenes"][0]["nodes"].append(len(self.doc["nodes"]) - 1)

    def to_bytes(self) -> bytes:
        while len(self.bin) % 4:
            self.bin.append(0)
        self.doc["buffers"] = [{"byteLength": len(self.bin)}]
        payload = json.dumps(self.doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        payload += b" " * (-len(payload) % 4)
        total = 12 + 8 + len(payload) + 8 + len(self.bin)
        return (
            struct.pack("<III", 0x46546C67, 2, total)
            + struct.pack("<I4s", len(payload), b"JSON")
            + payload
            + struct.pack("<I4s", len(self.bin), b"BIN\x00")
            + bytes(self.bin)
        )


def build_glb(geometry: Geometry) -> bytes:
    """Walls, glazing and floors; a spec with ``finishes`` also gets textures and fittings (``unit_model_finishes``)."""
    glb = GlbBuilder()
    finishes = geometry.spec.get("finishes")
    palette: dict[str, str] = {}
    if finishes:
        from .unit_model_finishes import PALETTE

        palette = {**PALETTE, **finishes.get("palette", {})}
    wall_material = glb.finish(finishes["wall"]) if finishes and finishes.get("wall") else glb.material("#f2efe8")
    glass_material = glb.material(palette["glass"], 0.28, roughness=0.08) if finishes else glb.material("#9ac4ce", 0.3)
    for index, wall in enumerate(geometry.walls, start=1):
        if finishes and wall["type"] == "glazed":
            from .unit_model_finishes import glazed_partition

            glazed_partition(glb, geometry, wall, index, palette)
            continue
        half = wall["t"] / 2
        boxes = []
        for start, end, bottom, top in geometry.wall_pieces(wall):
            if wall["horizontal"]:
                boxes.append((start, end, bottom, top, wall["at"] - half, wall["at"] + half))
            else:
                boxes.append((wall["at"] - half, wall["at"] + half, bottom, top, start, end))
        glb.add(wall["name"], boxes, wall_material, {"id": f"wall{index}"})
    for index, opening in enumerate(geometry.openings, start=1):
        if opening["kind"] not in {"window", "glazing"}:
            continue
        bottom, top = opening["heights"]
        pane = 0.006 if finishes else 0.02
        if opening["horizontal"]:
            pane_box = (opening["start"], opening["end"], bottom, top, opening["at"] - pane, opening["at"] + pane)
        else:
            pane_box = (opening["at"] - pane, opening["at"] + pane, bottom, top, opening["start"], opening["end"])
        glb.add(opening["name"], [pane_box], glass_material, {"id": f"opening{index}"})
    for room in geometry.rooms:
        boxes = [(x0, x1, -0.05, 0.0, y0, y1) for x0, y0, x1, y1 in room["rects"]]
        floor = room["spec"].get("floor") if finishes else None
        glb.add(
            room["label"],
            boxes,
            glb.finish(floor) if floor else glb.material(FLOOR_COLORS.get(room["kind"], "#d0c8bb")),
            {"id": room["id"], "area_m2": room["area"], "height_m": room["height"], "kind": room["kind"]},
        )
    if finishes:
        from . import unit_model_finishes as details

        for index, opening in enumerate(geometry.openings, start=1):
            details.opening_details(glb, geometry, opening, index, palette, OPENING_HEIGHTS)
        for room in geometry.rooms:
            details.room_details(glb, geometry, room, palette, bool(finishes.get("ceilings", True)))
        details.structure_details(glb, geometry, palette)
        details.fixture_details(glb, geometry, palette)
        details.external_stairs(glb, geometry, palette)
    return glb.to_bytes()


# ---------------------------------------------------------------- SVG


def build_svg(geometry: Geometry) -> str:
    cm = 100.0
    walls = geometry.wall_area
    rooms = unary_union([room["polygon"] for room in geometry.rooms])
    min_x, min_y, max_x, max_y = unary_union([walls, rooms]).bounds
    pad = 1.2
    vb = [(min_x - pad) * cm, (min_y - pad) * cm, (max_x - min_x + 2 * pad) * cm, (max_y - min_y + 2 * pad + 1.0) * cm]

    def points(polygon: Polygon) -> str:
        return " ".join(f"{x * cm:.1f},{y * cm:.1f}" for x, y in polygon.exterior.coords[:-1])

    def polygons(shape) -> list[Polygon]:
        return list(getattr(shape, "geoms", [shape]))

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{" ".join(f"{v:.0f}" for v in vb)}" '
        f'width="{vb[2] * 0.75:.0f}" height="{vb[3] * 0.75:.0f}">',
        f"<title>{html.escape(geometry.spec.get('title', geometry.spec['id']))} — pianta (cm)</title>",
        "<style>.wall{fill:#3a3a3a}.leaf{stroke:#222;stroke-width:3}.swing{fill:none;stroke:#888;stroke-width:1.5;"
        "stroke-dasharray:6 4}.win{stroke:#2a6fb0;stroke-width:3}.glaze{fill:#cfe3f1;stroke:#2a6fb0;stroke-width:2}"
        ".slide{fill:#444;stroke:#222;stroke-width:1}.name{font:bold 19px sans-serif;fill:#222;text-anchor:middle}"
        ".area{font:14px sans-serif;fill:#555;text-anchor:middle}.note{font:13px sans-serif;fill:#666}"
        ".bar{fill:#222}</style>",
        f'<rect x="{vb[0]:.0f}" y="{vb[1]:.0f}" width="{vb[2]:.0f}" height="{vb[3]:.0f}" fill="#fff"/>',
        '<g id="rooms">',
    ]
    for room in geometry.rooms:
        for polygon in polygons(room["polygon"]):
            parts.append(
                f'<polygon points="{points(polygon)}" fill="{PLAN_FILLS.get(room["kind"], "#f2f2f2")}">'
                f"<title>{html.escape(room['label'])}</title></polygon>"
            )
    parts.append('</g><g id="walls">')
    for wall in geometry.walls:
        half = wall["t"] / 2
        for start, end, bottom, top in geometry.wall_pieces(wall):
            if bottom > 0 or top < wall["h"]:
                continue  # sills and lintels are below/above the plan's cutting plane
            if wall["horizontal"]:
                rect = (start, wall["at"] - half, end, wall["at"] + half)
            else:
                rect = (wall["at"] - half, start, wall["at"] + half, end)
            x0, y0, x1, y1 = (value * cm for value in rect)
            low = ' opacity="0.55"' if wall["h"] < 2 else ""
            css = "glaze" if wall.get("type") == "glazed" else "wall"
            parts.append(
                f'<rect class="{css}" x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}"{low}>'
                f"<title>{html.escape(wall['name'])}</title></rect>"
            )
    for pillar in getattr(geometry, "pillars", []):
        x0, y0, x1, y1 = (value * cm for value in pillar.bounds)
        parts.append(
            f'<rect class="wall" x="{x0:.1f}" y="{y0:.1f}" width="{x1 - x0:.1f}" height="{y1 - y0:.1f}">'
            "<title>Pilastro</title></rect>"
        )
    parts.append('</g><g id="openings">')
    for opening in geometry.openings:
        wall = next((item for item in geometry.walls if opening in geometry.openings_on(item)), None)
        thickness = (wall["t"] if wall else 0.15) * cm
        a, b, at = opening["start"] * cm, opening["end"] * cm, opening["at"] * cm
        h = opening["horizontal"]

        def xy(along: float, across: float) -> tuple[float, float]:
            return (along, across) if h else (across, along)

        if opening["kind"] in {"window", "glazing"}:
            for offset in (-thickness / 4, thickness / 4):
                (x0, y0), (x1, y1) = xy(a, at + offset), xy(b, at + offset)
                parts.append(f'<line class="win" x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}"/>')
        elif opening["kind"] == "sliding":
            (x0, y0) = xy(a, at - 3)
            width, height = (b - a, 6) if h else (6, b - a)
            parts.append(f'<rect class="slide" x="{x0:.1f}" y="{y0:.1f}" width="{width:.1f}" height="{height:.1f}"/>')
        elif opening.get("leaf") == "none":
            continue  # open passage or pocket door: no swing
        else:
            radius = b - a
            if opening.get("hinge") == "end":
                a, b = b, a
            side = opening["swing"] * (thickness / 2)
            hinge = xy(a, at + side)
            tip = xy(a, at + side + opening["swing"] * radius)
            end = xy(b, at + side)
            sweep = 1 if (opening["swing"] > 0) == h else 0
            if opening.get("hinge") == "end":
                sweep = 1 - sweep
            parts.append(
                f'<line class="leaf" x1="{hinge[0]:.1f}" y1="{hinge[1]:.1f}" x2="{tip[0]:.1f}" y2="{tip[1]:.1f}"/>'
            )
            parts.append(
                f'<path class="swing" d="M{tip[0]:.1f},{tip[1]:.1f} A{radius:.1f},{radius:.1f} 0 0 {sweep} '
                f'{end[0]:.1f},{end[1]:.1f}"/>'
            )
    parts.append('</g><g id="labels">')
    for room in geometry.rooms:
        point = room["net"].representative_point() if room["net"].area else room["polygon"].representative_point()
        centroid = room["net"].centroid
        if room["net"].contains(centroid):
            point = centroid
        x, y = point.x * cm, point.y * cm
        small = room["net"].area < 4
        name_class = ' style="font-size:15px"' if small else ""
        parts.append(f'<text x="{x:.0f}" y="{y - 4:.0f}" class="name"{name_class}>{html.escape(room["name"])}</text>')
        parts.append(
            f'<text x="{x:.0f}" y="{y + 14:.0f}" class="area">{room["area"]:.1f} m² · h {room["height"]:.2f}</text>'
        )
    # Scale bar (5 m) and north arrow.
    bx, by = (min_x + 0.0) * cm, (max_y + 0.8) * cm
    for i in range(5):
        if i % 2 == 0:
            parts.append(f'<rect class="bar" x="{bx + i * cm:.0f}" y="{by:.0f}" width="{cm:.0f}" height="10"/>')
    parts.append(f'<rect x="{bx:.0f}" y="{by:.0f}" width="{5 * cm:.0f}" height="10" fill="none" stroke="#222"/>')
    parts.append(f'<text class="note" x="{bx:.0f}" y="{by + 30:.0f}">0</text>')
    parts.append(f'<text class="note" x="{bx + 5 * cm - 20:.0f}" y="{by + 30:.0f}">5 m</text>')
    north = float(geometry.spec.get("north_deg", 0))
    nx, ny = (max_x + 0.3) * cm, (max_y + 0.9) * cm
    parts.append(
        f'<g transform="translate({nx:.0f},{ny:.0f}) rotate({north:.0f})"><path d="M0,-40 L12,20 L0,10 L-12,20 Z" '
        'fill="#222"/><text x="0" y="-48" class="name" style="font-size:16px">N</text></g>'
    )
    source = geometry.spec["source"]
    parts.append(
        f'<text class="note" x="{bx:.0f}" y="{by + 55:.0f}">Ridisegno schematico da '
        f"{html.escape(source.get('description', 'planimetria catastale'))}; misure indicative (±10 cm).</text>"
    )
    parts.append("</g></svg>")
    return "\n".join(parts)


# ---------------------------------------------------------------- derived walls (whole floors)


def _parts(shape) -> list[Polygon]:
    """Polygons of a (multi)polygon or collection, empty ones dropped."""
    if shape.is_empty:
        return []
    if isinstance(shape, Polygon):
        return [shape]
    return [part for geom in getattr(shape, "geoms", []) for part in _parts(geom)]


def prism(shape, z0: float, z1: float) -> tuple[list[float], list[float], list[int]]:
    """Extrude a (multi)polygon with holes between heights z0 and z1 (glTF axes)."""
    from shapely import constrained_delaunay_triangles
    from shapely.geometry.polygon import orient

    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for polygon in _parts(shape):
        if polygon.area < 1e-6:
            continue
        polygon = orient(polygon, 1.0)
        for triangle in _parts(constrained_delaunay_triangles(polygon)):
            corners = list(triangle.exterior.coords)[:3]
            for z, normal_y in ((z1, 1.0), (z0, -1.0)):
                base = len(positions) // 3
                for x, y in corners:
                    positions.extend((x, z, y))
                    normals.extend((0.0, normal_y, 0.0))
                indices.extend((base, base + 1, base + 2))
        for ring in (polygon.exterior, *polygon.interiors):
            coords = list(ring.coords)
            for (ax, ay), (bx, by) in zip(coords, coords[1:]):
                length = math.hypot(bx - ax, by - ay)
                if length < 1e-9:
                    continue
                nx, nz = (by - ay) / length, -(bx - ax) / length
                base = len(positions) // 3
                for x, y, z in ((ax, ay, z0), (bx, by, z0), (bx, by, z1), (ax, ay, z1)):
                    positions.extend((x, z, y))
                    normals.extend((nx, 0.0, nz))
                indices.extend((base, base + 1, base + 2, base, base + 2, base + 3))
    return positions, normals, indices


class DerivedGeometry:
    """A whole floor from room polygons: walls are the shell plus the gaps between rooms.

    Each room is the clear floor of a space (``rects`` and/or ``polygons`` in source pixels); rooms that touch get
    a partition of ``interior_t``, the outline an outer wall of ``exterior_t``. Openings are rectangles drawn across a
    wall (``rect``): the wall inside them is removed up to the opening's height.
    """

    def __init__(self, spec: dict[str, Any]):
        self.spec = spec
        source = spec["source"]
        self.scale = float(source["px_per_m"])
        self.ox, self.oy = (float(value) for value in source.get("origin_px", (0, 0)))
        self.height = float(spec.get("wall_height_m", 2.8))
        derive = spec["derive_walls"]
        interior = float(derive.get("interior_t", 0.15))
        exterior = float(derive.get("exterior_t", 0.30))
        self.rooms = [self._room(index, item) for index, item in enumerate(spec["rooms"], start=1)]
        footprint = unary_union([room["polygon"] for room in self.rooms])
        self.envelope = footprint.buffer(exterior - interior / 2, join_style=2)
        clears = []
        for room in self.rooms:
            room["net"] = room["polygon"].buffer(-interior / 2, join_style=2)
            room["area"] = round(room["net"].area, 2)
            clears.append(room["net"])
        self.wall_area = self.envelope.difference(unary_union(clears))
        self.openings = []
        for item in spec.get("openings", []):
            kind = item["kind"]
            if kind not in OPENING_HEIGHTS:
                raise ValueError(f"Unknown opening kind {kind!r}")
            area = self._rect(item["rect"]).intersection(self.wall_area)
            if area.is_empty:
                raise ValueError(f"Opening {item} does not cross a wall")
            self.openings.append({"kind": kind, "name": item.get("name") or kind, "area": area})
        self.solid = self.wall_area.difference(unary_union([opening["area"] for opening in self.openings]))
        self.stairs = [self._stair(item) for item in spec.get("stairs", [])]

    def _point(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.ox) / self.scale, (y - self.oy) / self.scale

    def _rect(self, rect) -> Polygon:
        x0, y0 = self._point(rect[0], rect[1])
        x1, y1 = self._point(rect[2], rect[3])
        return box(min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))

    def _room(self, index: int, item: dict[str, Any]) -> dict[str, Any]:
        shapes = [self._rect(rect) for rect in item.get("rects", [])]
        shapes += [Polygon([self._point(x, y) for x, y in points]) for points in item.get("polygons", [])]
        return {
            "id": f"room{index}",
            "name": item["name"],
            "label": item.get("label", item["name"]),
            "note": item.get("note", ""),
            "kind": item.get("kind", "storage"),
            "height": float(item.get("height", self.height)),
            "highlight": bool(item.get("highlight")),
            "accessory": item.get("accessory"),
            "polygon": unary_union(shapes),
            "label_at": self._point(*item["label_at"]) if item.get("label_at") else None,
            "label_rotate": float(item.get("label_rotate", 0)),
        }

    def _stair(self, item: dict[str, Any]) -> dict[str, Any]:
        area = self._rect(item["rect"])
        return {
            "area": area,
            "steps": int(item.get("steps", 9)),
            "riser": float(item.get("riser", 0.17)),
            "rise_to": item.get("rise_to", "north"),
        }

    def stair_boxes(self, stair: dict[str, Any]) -> list[tuple[float, ...]]:
        x0, y0, x1, y1 = stair["area"].bounds
        steps, riser = stair["steps"], stair["riser"]
        boxes = []
        for index in range(steps):
            top = riser * (index + 1)
            if stair["rise_to"] == "north":
                start, end = y1 - (y1 - y0) * (index + 1) / steps, y1 - (y1 - y0) * index / steps
                boxes.append((x0, x1, 0.0, top, start, end))
            elif stair["rise_to"] == "south":
                start, end = y0 + (y1 - y0) * index / steps, y0 + (y1 - y0) * (index + 1) / steps
                boxes.append((x0, x1, 0.0, top, start, end))
            elif stair["rise_to"] == "east":
                start, end = x0 + (x1 - x0) * index / steps, x0 + (x1 - x0) * (index + 1) / steps
                boxes.append((start, end, 0.0, top, y0, y1))
            else:
                start, end = x1 - (x1 - x0) * (index + 1) / steps, x1 - (x1 - x0) * index / steps
                boxes.append((start, end, 0.0, top, y0, y1))
        return boxes

    def surfaces(self) -> dict[str, float]:
        net = round(sum(room["area"] for room in self.rooms if not room["accessory"]), 2)
        gross = round(self.envelope.area, 2)
        return {"net_main_m2": net, "gross_main_m2": gross, "weighted_m2": gross}


def build_glb_derived(geometry: DerivedGeometry) -> bytes:
    glb = GlbBuilder()
    wall_material = glb.material("#f2efe8")
    glass_material = glb.material("#9ac4ce", 0.3)
    height = geometry.height
    glb.add_mesh(
        "Basamento",
        *prism(geometry.envelope.buffer(0.3, join_style=2), -0.2, -0.05),
        glb.material("#bdb6a8"),
        {"id": "base"},
    )
    glb.add_mesh("Muri", *prism(geometry.solid, 0.0, height), wall_material, {"id": "wall1"})
    for index, opening in enumerate(geometry.openings, start=1):
        bottom, top = OPENING_HEIGHTS[opening["kind"]]
        positions, normals, indices = prism(opening["area"], top, height)
        if bottom > 0:
            below = prism(opening["area"], 0.0, bottom)
            offset = len(positions) // 3
            positions, normals = positions + below[0], normals + below[1]
            indices = indices + [value + offset for value in below[2]]
        glb.add_mesh(
            f"{opening['name']} — muratura", positions, normals, indices, wall_material, {"id": f"wall{index + 1}"}
        )
        if opening["kind"] in {"window", "glazing"}:
            glb.add_mesh(
                opening["name"], *prism(opening["area"], bottom, top), glass_material, {"id": f"opening{index}"}
            )
    for index, stair in enumerate(geometry.stairs, start=1):
        glb.add("Scala", geometry.stair_boxes(stair), glb.material("#d9d2c4"), {"id": f"stair{index}"})
    for room in geometry.rooms:
        floor = room["polygon"].intersection(geometry.envelope)
        name = room["label"] + (f" ({room['note']})" if room["note"] else "")
        color = FLOOR_COLORS.get(room["kind"], "#d0c8bb")
        glb.add_mesh(
            name,
            *prism(floor, -0.05, 0.0),
            glb.material(color),
            {
                "id": room["id"],
                "area_m2": room["area"],
                "height_m": room["height"],
                "kind": room["kind"],
                "highlight": room["highlight"],
            },
        )
    return glb.to_bytes()


def _svg_path(shape, cm: float) -> str:
    parts = []
    for polygon in _parts(shape):
        for ring in (polygon.exterior, *polygon.interiors):
            coords = list(ring.coords)[:-1]
            parts.append("M" + " L".join(f"{x * cm:.1f},{y * cm:.1f}" for x, y in coords) + " Z")
    return " ".join(parts)


def build_svg_derived(geometry: DerivedGeometry) -> str:
    cm = 100.0
    min_x, min_y, max_x, max_y = geometry.envelope.bounds
    pad = 1.0
    vb = [(min_x - pad) * cm, (min_y - pad) * cm, (max_x - min_x + 2 * pad) * cm, (max_y - min_y + 2 * pad + 1.2) * cm]
    spec = geometry.spec
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{" ".join(f"{v:.0f}" for v in vb)}" '
        f'width="{vb[2] * 0.6:.0f}" height="{vb[3] * 0.6:.0f}">',
        f"<title>{html.escape(spec.get('plan_title', spec['id']))} (cm)</title>",
        "<style>.wall{fill:#3a3a3a;fill-rule:evenodd}.win{fill:#cfe3f1;stroke:#2a6fb0;stroke-width:3}"
        ".garage{fill:none;stroke:#777;stroke-width:3;stroke-dasharray:14 8}.step{stroke:#9a8f7c;stroke-width:2}"
        ".name{font:bold 22px sans-serif;fill:#222;text-anchor:middle}.area{font:17px sans-serif;fill:#555;"
        "text-anchor:middle}.tag{font:bold 16px sans-serif;fill:" + HIGHLIGHT_STROKE + ";text-anchor:middle}"
        ".note{font:17px sans-serif;fill:#666}.bar{fill:#222}</style>",
        f'<rect x="{vb[0]:.0f}" y="{vb[1]:.0f}" width="{vb[2]:.0f}" height="{vb[3]:.0f}" fill="#fff"/>',
        '<g id="rooms">',
    ]
    for room in geometry.rooms:
        fill = PLAN_FILLS.get(room["kind"], "#f2f2f2")
        stroke = f' stroke="{HIGHLIGHT_STROKE}" stroke-width="8"' if room["highlight"] else ""
        parts.append(
            f'<path d="{_svg_path(room["net"], cm)}" fill="{fill}"{stroke}>'
            f"<title>{html.escape(room['label'])}</title></path>"
        )
    parts.append('</g><g id="stairs">')
    for stair in geometry.stairs:
        for x0, x1, _bottom, _top, z0, z1 in geometry.stair_boxes(stair):
            parts.append(
                f'<rect class="step" fill="none" x="{x0 * cm:.1f}" y="{z0 * cm:.1f}" '
                f'width="{(x1 - x0) * cm:.1f}" height="{(z1 - z0) * cm:.1f}"/>'
            )
    parts.append(f'</g><path class="wall" d="{_svg_path(geometry.solid, cm)}"/><g id="openings">')
    for opening in geometry.openings:
        if opening["kind"] in {"window", "glazing"}:
            parts.append(f'<path class="win" d="{_svg_path(opening["area"], cm)}"/>')
        elif opening["kind"] == "garage":
            parts.append(f'<path class="garage" d="{_svg_path(opening["area"], cm)}"/>')
    parts.append('</g><g id="labels">')
    for room in geometry.rooms:
        if room["label_at"]:
            x, y = (value * cm for value in room["label_at"])
        else:
            point = room["net"].centroid
            point = point if room["net"].contains(point) else room["net"].representative_point()
            x, y = point.x * cm, point.y * cm
        parts.append(f'<g transform="translate({x:.0f},{y:.0f}) rotate({room["label_rotate"]:.0f})">')
        parts.append(f'<text x="0" y="-6" class="name">{html.escape(room["name"])}</text>')
        parts.append(f'<text x="0" y="16" class="area">{room["area"]:.1f} m²</text>')
        if room["note"]:
            parts.append(f'<text x="0" y="36" class="tag">{html.escape(room["note"])}</text>')
        parts.append("</g>")
    bx, by = min_x * cm, (max_y + 0.8) * cm
    for i in range(5):
        if i % 2 == 0:
            parts.append(f'<rect class="bar" x="{bx + i * cm:.0f}" y="{by:.0f}" width="{cm:.0f}" height="12"/>')
    parts.append(f'<rect x="{bx:.0f}" y="{by:.0f}" width="{5 * cm:.0f}" height="12" fill="none" stroke="#222"/>')
    parts.append(f'<text class="note" x="{bx:.0f}" y="{by + 34:.0f}">0</text>')
    parts.append(f'<text class="note" x="{bx + 5 * cm - 24:.0f}" y="{by + 34:.0f}">5 m</text>')
    north = float(spec.get("north_deg", 0))
    nx, ny = (max_x - 0.4) * cm, (max_y + 1.2) * cm
    parts.append(
        f'<g transform="translate({nx:.0f},{ny:.0f}) rotate({north:.0f})"><path d="M0,-44 L13,22 L0,11 L-13,22 Z" '
        'fill="#222"/><text x="0" y="-52" class="name" style="font-size:18px">N</text></g>'
    )
    parts.append(
        f'<text class="note" x="{bx + 5.8 * cm:.0f}" y="{by + 12:.0f}">'
        f"{html.escape(spec.get('plan_note', 'Ridisegno schematico; misure indicative.'))}</text>"
    )
    parts.append("</g></svg>")
    return "\n".join(parts)


# ---------------------------------------------------------------- viewer


def _three_as_global() -> str:
    source = THREE_JS.read_text(encoding="utf-8")
    match = re.search(r"export\s*\{([^}]*)\};?\s*$", source)
    if not match:
        raise RuntimeError("Unexpected three.js bundle: no trailing export list")
    entries = []
    for item in match.group(1).split(","):
        local, _, exported = item.strip().partition(" as ")
        entries.append(f"{(exported or local).strip()}:{local.strip()}")
    return source[: match.start()] + "window.THREE={" + ",".join(entries) + "};\n"


VIEWER_SCRIPT = r"""
const T=window.THREE,$=id=>document.getElementById(id),canvas=document.querySelector('canvas'),stage=document.querySelector('main');
const file=Uint8Array.from(atob(document.getElementById('model-data').textContent.trim()),c=>c.charCodeAt(0));
const head=new DataView(file.buffer),len=head.getUint32(12,true),offset=28+len;
const doc=JSON.parse(new TextDecoder().decode(file.subarray(20,20+len)));
$('download').href=URL.createObjectURL(new Blob([file],{type:'model/gltf-binary'}));
const fmt=n=>n.toLocaleString('it-IT',{minimumFractionDigits:2,maximumFractionDigits:2});
try{
const renderer=new T.WebGLRenderer({canvas,antialias:true,preserveDrawingBuffer:true});
renderer.shadowMap.enabled=true;renderer.shadowMap.type=T.PCFSoftShadowMap;
const scene=new T.Scene(),camera=new T.OrthographicCamera(-10,10,6,-6,.1,120);
const buffer=id=>{const b=doc.bufferViews[id];return file.slice(offset+b.byteOffset,offset+b.byteOffset+b.byteLength)};
function attr(id){const a=doc.accessors[id],b=buffer(a.bufferView),A={5123:Uint16Array,5125:Uint32Array,5126:Float32Array}[a.componentType];return new T.BufferAttribute(new A(b.buffer),{VEC3:3,VEC2:2,SCALAR:1}[a.type])}
const texs={};async function tex(i){if(!texs[i]){const im=doc.images[doc.textures[i].source],b=doc.bufferViews[im.bufferView];
 const t=new T.Texture(await createImageBitmap(new Blob([file.subarray(offset+b.byteOffset,offset+b.byteOffset+b.byteLength)],{type:im.mimeType})));
 t.wrapS=t.wrapT=T.RepeatWrapping;t.colorSpace=T.SRGBColorSpace;t.flipY=false;t.anisotropy=renderer.capabilities.getMaxAnisotropy();t.needsUpdate=true;texs[i]=t}return texs[i]}
const mats=await Promise.all(doc.materials.map(async m=>{const p=m.pbrMetallicRoughness,c=p.baseColorFactor,glass=c[3]<1;
 return new T.MeshStandardMaterial({color:new T.Color().setRGB(c[0],c[1],c[2],T.SRGBColorSpace),map:p.baseColorTexture?await tex(p.baseColorTexture.index):null,roughness:p.roughnessFactor??.8,metalness:p.metallicFactor||0,side:T.DoubleSide,transparent:glass,opacity:glass?c[3]:1,depthWrite:!glass})}));
const layers={walls:new T.Group(),rooms:new T.Group(),ceiling:new T.Group()};layers.ceiling.visible=false;scene.add(...Object.values(layers));
const box=new T.Box3();let hasBase=false;
for(const node of doc.nodes){
 const ex=node.extras||{},room=String(ex.id||'').startsWith('room'),isBase=ex.id==='base';
 for(const p of doc.meshes[node.mesh].primitives){
  const g=new T.BufferGeometry();g.setAttribute('position',attr(p.attributes.POSITION));g.setAttribute('normal',attr(p.attributes.NORMAL));g.setIndex(attr(p.indices));
  if(p.attributes.TEXCOORD_0!==undefined)g.setAttribute('uv',attr(p.attributes.TEXCOORD_0));
  const mesh=new T.Mesh(g,mats[p.material]);
  mesh.name=node.name+(room?' · '+fmt(ex.area_m2)+' m² · h '+fmt(ex.height_m)+' m':'');
  mesh.castShadow=!mesh.material.transparent&&!isBase;mesh.receiveShadow=true;
  if(isBase){hasBase=true;scene.add(mesh);continue}
  (room||ex.layer==='fixtures'||ex.layer==='site'?layers.rooms:ex.layer==='ceiling'?layers.ceiling:layers.walls).add(mesh);g.computeBoundingBox();box.union(g.boundingBox);
 }
}
const size=box.getSize(new T.Vector3()),center=box.getCenter(new T.Vector3());
if(!hasBase){const base=new T.Mesh(new T.BoxGeometry(size.x+.6,.15,size.z+.6),new T.MeshStandardMaterial({color:0xbdb6a8}));
base.position.set(center.x,-.13,center.z);base.receiveShadow=true;scene.add(base)}
const ground=new T.Mesh(new T.PlaneGeometry(300,300),new T.MeshStandardMaterial({color:0xe6eae7}));ground.rotation.x=-Math.PI/2;ground.position.y=-.21;ground.receiveShadow=true;scene.add(ground);
scene.add(new T.HemisphereLight(0xfffcf6,0xcacdd2,2.0));
const sun=new T.DirectionalLight(0xfff5df,1.25);sun.position.set(center.x-6,18,center.z+10);sun.target.position.copy(center);
sun.castShadow=true;sun.shadow.mapSize.set(2048,2048);const s=Math.max(size.x,size.z);Object.assign(sun.shadow.camera,{left:-s,right:s,top:s,bottom:-s,near:1,far:60});sun.shadow.normalBias=.012;scene.add(sun,sun.target);
const fill=new T.DirectionalLight(0xe4f2ff,.45);fill.position.set(center.x+4,4,center.z-6);scene.add(fill);
let yaw=-.42,tilt=.95,zoom=1.15,span,aspect,dirty=false;const pan=new T.Vector3(),focus=center.clone().setY(1.2);
function render(){dirty=false;const c=focus.clone().add(pan),r=40*Math.cos(tilt);
 camera.position.set(c.x+Math.sin(yaw)*r,c.y+40*Math.sin(tilt),c.z+Math.cos(yaw)*r);camera.lookAt(c);
 const w=size.x*Math.abs(Math.cos(yaw))+size.z*Math.abs(Math.sin(yaw)),d=size.x*Math.abs(Math.sin(yaw))+size.z*Math.abs(Math.cos(yaw));
 span=Math.max((w+1.5)/aspect,d*Math.sin(tilt)+3*Math.cos(tilt)+1.5)/zoom;
 Object.assign(camera,{top:span/2,bottom:-span/2,left:-span*aspect/2,right:span*aspect/2});camera.updateProjectionMatrix();renderer.render(scene,camera)}
function update(){if(!dirty){dirty=true;requestAnimationFrame(render)}}
function resize(){const w=stage.clientWidth,h=stage.clientHeight;aspect=w/h;renderer.setPixelRatio(Math.min(2,devicePixelRatio));renderer.setSize(w,h,false);update()}
new ResizeObserver(resize).observe(stage);
function reset(top,rear){pan.set(0,0,0);tilt=top?Math.PI/2-.0001:.95;yaw=top?0:rear?Math.PI-.42:-.42;zoom=top?1.05:1.15;$('caption').textContent='';update()}
$('home').onclick=()=>reset(false);if($('rear'))$('rear').onclick=()=>reset(false,true);$('top').onclick=()=>reset(true);
for(const id of ['walls','ceiling'])if($(id))$(id).onclick=()=>{layers[id].visible=!layers[id].visible;$(id).setAttribute('aria-pressed',String(layers[id].visible));update()};
function magnify(f){zoom=T.MathUtils.clamp(zoom*f,.5,6);update()}
$('plus').onclick=()=>magnify(1.2);$('minus').onclick=()=>magnify(1/1.2);
function spin(x,y){yaw-=x;tilt=T.MathUtils.clamp(tilt+y,.09,Math.PI/2-.0001);update()}
const pointers=new Map();let start=null;const gap=()=>{const [a,b]=[...pointers.values()];return a.distanceTo(b)};
canvas.onpointerdown=e=>{canvas.setPointerCapture(e.pointerId);const q=new T.Vector2(e.clientX,e.clientY);pointers.set(e.pointerId,q);start=pointers.size===1?q.clone():null};
canvas.onpointermove=e=>{const q=pointers.get(e.pointerId);if(!q)return;const x=e.clientX-q.x,y=e.clientY-q.y,d=pointers.size===2?gap():0;q.set(e.clientX,e.clientY);
 if(d){magnify(gap()/d);return}
 if(e.shiftKey||e.buttons===2){pan.addScaledVector(new T.Vector3().setFromMatrixColumn(camera.matrixWorld,0),-x*span/stage.clientHeight).addScaledVector(new T.Vector3().setFromMatrixColumn(camera.matrixWorld,1),y*span/stage.clientHeight);update()}else spin(x*.007,y*.007)};
canvas.onpointerup=e=>{if(start&&start.distanceTo(new T.Vector2(e.clientX,e.clientY))<5){const r=canvas.getBoundingClientRect(),ray=new T.Raycaster();
 ray.setFromCamera(new T.Vector2((e.clientX-r.left)/r.width*2-1,1-(e.clientY-r.top)/r.height*2),camera);
 const hit=ray.intersectObjects(Object.values(layers).filter(l=>l.visible),true)[0];$('caption').textContent=hit?hit.object.name:''}
 pointers.delete(e.pointerId);start=null};
canvas.onpointercancel=e=>{pointers.delete(e.pointerId);start=null};canvas.oncontextmenu=e=>e.preventDefault();
canvas.onwheel=e=>{e.preventDefault();magnify(Math.exp(-e.deltaY*.0012))};
canvas.onkeydown=e=>{const cmd={ArrowLeft:()=>spin(-.13,0),ArrowRight:()=>spin(.13,0),ArrowUp:()=>spin(0,.1),ArrowDown:()=>spin(0,-.1),'+':()=>magnify(1.15),'-':()=>magnify(.87),Home:()=>reset(false)}[e.key];if(cmd){e.preventDefault();cmd()}};
window.viewerReset=reset;resize();render();$('msg').textContent='';window.loaded=true;
}catch(e){console.error(e);$('msg').textContent='La vista interattiva richiede WebGL. Scarica il GLB e aprilo con un visualizzatore 3D.'}
"""

VIEWER_STYLE = (
    "*{box-sizing:border-box}body{margin:0;color:#203e40;background:#f6f5f0;font:14px system-ui,sans-serif;display:flex;"
    "flex-direction:column;height:100dvh;overflow:hidden}header,footer,.line,nav{display:flex;align-items:center;gap:8px;"
    "flex-wrap:wrap}header,footer{padding:16px 3.2vw;justify-content:space-between}header{border-bottom:1px solid #d5dad6}"
    "footer{border-top:1px solid #d5dad6;color:#4a6364;font-size:13px}h1{font:normal clamp(22px,2.3vw,34px) Georgia,serif;"
    "margin:3px 0 0;letter-spacing:-.03em}small{font-size:10px;font-weight:650;letter-spacing:2px;text-transform:uppercase}"
    "button,a{display:inline-block;font:600 13px system-ui;border:1px solid #c8d1cd;border-radius:8px;padding:9px 14px;"
    "cursor:pointer;background:#fffefa;color:inherit;text-decoration:none}button:hover,a:hover{border-color:#21776a}"
    "button[aria-pressed=true],a{background:#19564e;color:#fff;border-color:#19564e}button:focus-visible,a:focus-visible"
    "{outline:3px solid #ce8537}main{flex:1;position:relative;min-height:0;background:#e8ebe6}canvas{position:absolute;"
    "inset:0;width:100%;height:100%;touch-action:none;cursor:grab}canvas:active{cursor:grabbing}#msg{position:absolute;"
    "left:50%;top:50%;transform:translate(-50%,-50%);text-align:center;pointer-events:none}#zoom{position:absolute;"
    "bottom:15px;right:3.2vw;display:flex;gap:4px}#zoom button{font-size:17px;width:40px;padding:5px}#caption{position:"
    "absolute;left:3.2vw;bottom:15px;background:#fffefaeb;padding:10px 14px;border-radius:8px;font-size:13px;"
    "pointer-events:none}#caption:empty{display:none}.stat{font-weight:600;color:#294a49}@media(max-width:820px){header,"
    "footer{padding:12px 15px}button,a{padding:8px;font-size:12px}nav{gap:4px}footer{font-size:11px}#caption{bottom:60px}}"
)


def build_viewer(geometry: Geometry | DerivedGeometry, glb: bytes, glb_name: str) -> str:
    spec = geometry.spec
    surfaces = geometry.surfaces()
    main = [room for room in geometry.rooms if not room["accessory"]]
    accessories = [room for room in geometry.rooms if room["accessory"]]
    stat = f"{len(main)} locali · {surfaces['net_main_m2']:.2f} m² netti".replace(".", ",")
    if accessories:
        stat += f" &nbsp;/&nbsp; accessori · {sum(room['area'] for room in accessories):.2f} m²".replace(".", ",")
    return (
        '<!doctype html>\n<html lang="it"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{html.escape(spec.get('title', spec['id']))} · modello 3D</title><style>{VIEWER_STYLE}</style>"
        f'<header><div class="line"><div><small>{html.escape(spec.get("header_kicker", ""))}</small>'
        f'<h1>{html.escape(spec.get("header_title", spec["id"]))}</h1></div></div>'
        '<nav aria-label="Controlli della vista"><button id="home">Vista 3D</button>'
        + ('<button id="rear">Retro</button>' if spec.get("external_stairs") else "")
        + '<button id="top">Dall’alto</button>'
        '<button aria-pressed="true" id="walls">Pareti</button>'
        + ('<button aria-pressed="false" id="ceiling">Soffitti</button>' if b'"layer":"ceiling"' in glb else "")
        + f'<a id="download" download="{html.escape(glb_name)}">Scarica GLB ↓</a></nav></header>'
        '<main><canvas tabindex="0" aria-label="Modello interattivo dell’unità. Frecce per ruotare, più e meno per lo '
        'zoom."></canvas><div id="msg" role="status">Apertura del modello…</div><div id="caption" role="status"></div>'
        '<div id="zoom"><button id="minus" aria-label="Riduci">−</button><button id="plus" aria-label="Ingrandisci">+'
        "</button></div></main>"
        f'<footer><span class="stat">{stat}</span><span>Trascina per ruotare · Maiusc+trascina per spostare · '
        "Rotella per lo zoom · Clic per identificare un vano</span></footer>"
        f'<script type="application/octet-stream" id="model-data">{base64.b64encode(glb).decode("ascii")}</script>'
        f'<script type="module">\n{_three_as_global()}</script>'
        f'<script type="module">{VIEWER_SCRIPT}</script></html>\n'
    )


async def render_previews(
    viewer: Path, out_dir: Path, names: tuple[str, str] = ("preview.png", "preview-top.png")
) -> list[str]:
    from playwright.async_api import async_playwright

    written = []
    async with async_playwright() as playwright:
        args = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader"]
        try:
            browser = await playwright.chromium.launch(args=args)
        except Exception:  # noqa: BLE001 - Playwright's own build missing: use the installed Chrome
            browser = await playwright.chromium.launch(channel="chrome", args=args)
        page = await browser.new_page(viewport={"width": 1500, "height": 1000})
        await page.goto(viewer.resolve().as_uri())
        await page.wait_for_function("window.loaded === true", timeout=60000)
        for name, top in zip(names, (False, True)):
            await page.evaluate(f"window.viewerReset({str(top).lower()})")
            await page.wait_for_timeout(600)
            await page.locator("main").screenshot(path=str(out_dir / name))
            written.append(name)
        await browser.close()
    return written


def build_manifest(geometry: Geometry | DerivedGeometry, files: dict[str, str], previews: list[str]) -> dict[str, Any]:
    """Manifest of one spec's outputs; ``merge_manifest`` combines several specs built into the same folder."""
    spec = geometry.spec
    surfaces = geometry.surfaces()
    cadastral = spec.get("cadastral_surface_m2")
    weights = ", ".join(f"{kind} {int(weight * 100)}%" for kind, weight in ACCESSORY_WEIGHTS.items())
    weights = weights.replace("storage", "depositi")
    outputs = spec.get("outputs") or {}
    source = spec["source"]
    plan = {
        "id": outputs.get("svg_id", "floorplan-svg"),
        "file": files["svg"],
        "name": outputs.get("svg_name", "Planimetria — ridisegno SVG"),
        "content_type": "image/svg+xml",
        "category": "plan",
        "description": outputs.get(
            "svg_description", "Ridisegno vettoriale dalla planimetria catastale, con superfici nette e altezze."
        ),
    }
    # Optional: the dossier page shows the plan as its own tab (see web_unit_dossier).
    for key in ("plan_view", "plan_label", "plan_title"):
        if outputs.get(key):
            plan[key] = outputs[key]
    entries = [
        plan,
        {
            "id": outputs.get("source_id", "planimetria-source"),
            "file": source["path"],
            "name": outputs.get("source_name", "Planimetria catastale — scansione"),
            "content_type": source.get("content_type", "image/jpeg"),
            "category": "plan",
            "description": source.get("description", ""),
        },
        {
            "id": outputs.get("model_id", "model-glb"),
            "file": files["glb"],
            "name": outputs.get("model_name", "Modello 3D — GLB"),
            "content_type": "model/gltf-binary",
            "category": "model",
            "description": outputs.get(
                "model_description", "Pareti, vetrate e pavimenti; un nodo per vano con superficie e altezza."
            ),
        },
        {
            "id": outputs.get("viewer_id", "viewer-html"),
            "file": files["viewer"],
            "name": outputs.get("viewer_name", "Visualizzatore interattivo 3D"),
            "content_type": "text/html",
            "category": "model",
            "description": "Modello orbitabile con vista dall’alto e identificazione dei vani.",
        },
    ]
    # Optional: the dossier page shows the model as its own 3D tab (a second model needs its own viewer_id).
    for entry in entries[2:]:
        for key in ("model_view", "model_label"):
            if outputs.get(key):
                entry[key] = outputs[key]
        if outputs.get("viewer_id"):
            entry["viewer_id"] = outputs["viewer_id"]
    preview_names = files.get("previews", ("preview.png", "preview-top.png"))
    if preview_names[0] in previews:
        entries.append(
            {
                "id": outputs.get("preview_id", "model-preview"),
                "file": preview_names[0],
                "name": outputs.get("preview_name", "Anteprima del modello 3D"),
                "content_type": "image/png",
                "category": "preview",
                "description": "Vista prospettica del modello.",
            }
        )
    if preview_names[1] in previews:
        entries.append(
            {
                "id": outputs.get("top_preview_id", "model-top-preview"),
                "file": preview_names[1],
                "name": outputs.get("top_preview_name", "Anteprima — vista dall’alto"),
                "content_type": "image/png",
                "category": "preview",
                "description": "Vista dall’alto del modello.",
            }
        )
    stem = spec.get("stem", spec["id"])
    for entry in entries:
        entry["spec"] = stem
        entry["spec_order"] = int(outputs.get("order", 0))
    surface_check = None
    # What the dossier page weighs as superficie commerciale (DPR 138/98, unit_dossiers.commercial_comparison).
    commercial_kinds = {"storage": "accessory_communicating", "loggia": "balcony"}
    labels = {"storage": "Depositi", "loggia": "Loggia"}
    components = [
        {
            "kind": "main",
            "name": "Vani principali",
            "gross_m2": surfaces["gross_main_m2"],
            "net_m2": surfaces["net_main_m2"],
            "note": "Superficie lorda: stanze e muri ricostruiti dalla planimetria.",
        }
    ]
    for kind in ACCESSORY_WEIGHTS:
        gross = surfaces.get(f"gross_{kind}_m2")
        if gross:
            components.append({"kind": commercial_kinds[kind], "name": labels[kind], "gross_m2": gross})
    if cadastral:
        difference = (surfaces["weighted_m2"] - cadastral) / cadastral * 100
        surface_check = {
            "summary": (
                f"La superficie ricostruita dalla planimetria ({surfaces['weighted_m2']:.0f} m² ponderati) "
                f"{'è coerente con la' if abs(difference) <= 5 else 'si discosta dalla'} superficie catastale della visura "
                f"({cadastral} m²)."
            ),
            "comparison": [
                {
                    "measurement": "Superficie catastale (lorda, accessori ponderati)",
                    "floor_plan_m2": surfaces["weighted_m2"],
                    "visura_m2": float(cadastral),
                },
            ],
            "details": surfaces,
            "commercial_components": components,
            "visura_surface": {"total_m2": float(cadastral)},
            "caveat": (
                f"Superficie lorda dei vani principali {surfaces['gross_main_m2']:.1f} m² (netta "
                f"{surfaces['net_main_m2']:.1f} m²); accessori ponderati in via indicativa ({weights}). "
                f"Ridisegno da planimetria in scala 1:200 ({spec['source'].get('scale_note', '')}): misure "
                "indicative, non è un rilievo né una certificazione della superficie."
            ),
        }
    return {
        "schema_version": 1,
        "id": spec["id"],
        "title": spec.get("title", spec["id"]),
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "unit": spec.get("unit") or {},
        "files": entries,
        "rooms": [
            {"id": room["id"], "name": room["label"], "area_m2": room["area"], "height_m": room["height"]}
            for room in geometry.rooms
        ],
        "surface_check": surface_check,
        # Per spec, so a page can use a secondary model's areas (e.g. a unit's cantina in its surface check).
        "surfaces_by_spec": {stem: surfaces},
    }


def merge_manifest(existing: dict[str, Any] | None, built: dict[str, Any], primary: bool) -> dict[str, Any]:
    """Add one spec's files to the folder's manifest, replacing that spec's (or same-id) earlier entries.

    Several specs can be built into one dossier folder (e.g. the built state and an unbuilt design); the
    primary one also sets the title, unit, rooms and surface check.
    """
    if not existing:
        # A secondary model alone in its folder adds files only; the page keeps its own title and surface check.
        return built if primary else {**built, "title": None, "surface_check": None}
    stems = {entry.get("spec") for entry in built["files"]}
    ids = {entry["id"] for entry in built["files"]}
    kept = [
        entry for entry in existing.get("files", []) if entry.get("spec") not in stems and entry.get("id") not in ids
    ]
    merged = {**existing, "files": sorted([*kept, *built["files"]], key=lambda entry: entry.get("spec_order", 0))}
    merged["created_at"] = built["created_at"]
    merged["surfaces_by_spec"] = {**(existing.get("surfaces_by_spec") or {}), **built["surfaces_by_spec"]}
    if primary:
        merged.update({key: built[key] for key in ("title", "unit", "rooms", "surface_check")})
    return merged


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("spec", type=Path)
    parser.add_argument("--no-previews", action="store_true", help="skip the headless-browser renders")
    args = parser.parse_args(argv)

    spec = json.loads(args.spec.read_text(encoding="utf-8"))
    out_dir = args.spec.resolve().parent
    derived = "derive_walls" in spec
    geometry = DerivedGeometry(spec) if derived else Geometry(spec)
    stem = spec.get("stem", spec["id"])
    files = {"svg": f"{stem}_floorplan.svg", "glb": f"{stem}.glb", "viewer": f"{stem}_viewer.html"}
    # One spec per folder keeps the historic preview names; extra specs (own stem) get their own.
    previews_names = (
        ("preview.png", "preview-top.png") if stem == spec["id"] else (f"{stem}_preview.png", f"{stem}_preview-top.png")
    )
    files["previews"] = previews_names
    glb = build_glb_derived(geometry) if derived else build_glb(geometry)
    svg = build_svg_derived(geometry) if derived else build_svg(geometry)
    (out_dir / files["svg"]).write_text(svg, encoding="utf-8")
    (out_dir / files["glb"]).write_bytes(glb)
    viewer = out_dir / files["viewer"]
    viewer.write_text(build_viewer(geometry, glb, files["glb"]), encoding="utf-8")
    previews = [] if args.no_previews else asyncio.run(render_previews(viewer, out_dir, previews_names))
    manifest_path = out_dir / "manifest.json"
    existing = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else None
    primary = bool((spec.get("outputs") or {}).get("primary", True))
    manifest = merge_manifest(existing, build_manifest(geometry, files, previews), primary)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    for room in geometry.rooms:
        print(f"{room['label']:<28} {room['area']:7.2f} m²  h {room['height']:.2f}")
    print(json.dumps(geometry.surfaces(), ensure_ascii=False))
    print("written:", ", ".join([files["svg"], files["glb"], files["viewer"], *previews, "manifest.json"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
