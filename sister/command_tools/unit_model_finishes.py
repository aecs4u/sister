"""Finishes and fittings of a unit model (``build_unit_model`` specs with a ``finishes`` key).

The look is matched *by eye* to site photos (colours sampled from them, patterns redrawn here): no photo pixel ends up in
the model, so watermarks and image rights stay out of it. Textures are procedural and seeded, a rebuild gives the same GLB.

Spec keys read here (all optional; coordinates in source pixels like the rest of the spec):

- ``finishes``: ``{"wall": <finish>, "palette": {...}, "ceilings": true}``; ``palette`` overrides ``PALETTE``;
- room ``floor`` (finish name), ``cladding`` (``[{"finish", "height", "from"}]``: a lining on the room's walls,
  cut at openings and glazed partitions), ``ceiling`` (``{"vault": {"axis": "x"|"y", "spring": m}}``, default flat);
- wall ``type: "glazed"``: a framed glass partition (posts ≤ ``post_spacing`` m apart, transoms at ``transoms``);
- opening ``leaf`` (door: ``white`` | ``glass`` | ``none``; sliding: ``barn`` | ``pocket``), ``frame`` (colour),
  ``shutters`` (window: inner shutters folded open against the wall);
- ``pillars``: ``[[x0, y0, x1, y1], ...]``; ``beams``: ``[{"a", "b", "w", "d", "top"}]`` (exposed ceiling beams);
- ``fixtures``: ``[{"kind", "at", "facing", ...}]`` with ``at`` = the back of the fixture on the wall face and
  ``facing`` = n/s/e/w, the direction it faces (into the room). Kinds: ``FIXTURES``.
"""

from __future__ import annotations

import io
import math
import random
from typing import Any, Callable

from PIL import Image, ImageDraw, ImageFilter

# Colours sampled by eye from the photos of RA_FG101_PT2_SUB62; generic enough as defaults.
PALETTE = {
    "frame": "#2f6274",  # petrol-blue frames of the wood-and-glass partitions and of the shop front
    "window_frame": "#ecebe6",
    "shutter": "#3d6f86",
    "door_leaf": "#f3f1ec",
    "barn_door": "#2b4152",
    "rail": "#b4babd",
    "glass": "#a9cdd6",
    "ceiling": "#f4f3ef",
    "beam": "#f1efe9",
    "pillar": "#efede7",
    "sill": "#d9d4c9",
    "ceramic": "#f8f8f5",
    "radiator": "#f0efeb",
    "appliance": "#eef0f0",
    "mirror": "#b9c7cc",
}


# ---------------------------------------------------------------- textures


def _wrap_filter(image: Image.Image, radius: float) -> Image.Image:
    """Gaussian blur that keeps the texture seamless (blur a 3×3 tiling, keep the centre)."""
    w, h = image.size
    tiled = Image.new(image.mode, (w * 3, h * 3))
    for i in range(3):
        for j in range(3):
            tiled.paste(image, (i * w, j * h))
    return tiled.filter(ImageFilter.GaussianBlur(radius)).crop((w, h, 2 * w, 2 * h))


def _hex(color: str) -> tuple[int, int, int]:
    return tuple(int(color[i : i + 2], 16) for i in (1, 3, 5))  # type: ignore[return-value]


def _grain(size: int, base: str, amplitude: float, seed: int, blur: float = 0.0, blotch: float = 0.0) -> Image.Image:
    """Plain colour with fine grain (and optional large soft blotches), tileable."""
    rng = random.Random(seed)
    r, g, b = _hex(base)
    noise = Image.new("L", (size, size))
    noise.putdata([max(0, min(255, int(rng.gauss(128, 40)))) for _ in range(size * size)])
    if blur:
        noise = _wrap_filter(noise, blur)
    layers = [noise]
    if blotch:
        low = Image.new("L", (16, 16))
        low.putdata([rng.randint(0, 255) for _ in range(256)])
        layers.append(_wrap_filter(low.resize((size, size), Image.BICUBIC), size / 24))
    image = Image.new("RGB", (size, size))
    fine = layers[0].load()
    coarse = layers[1].load() if blotch else None
    pixels = image.load()
    for y in range(size):
        for x in range(size):
            k = (fine[x, y] - 128) / 128 * amplitude
            if coarse is not None:
                k += (coarse[x, y] - 128) / 128 * blotch
            pixels[x, y] = (int(max(0, min(255, r + k))), int(max(0, min(255, g + k))), int(max(0, min(255, b + k))))
    return image


def _chips(
    image: Image.Image, count: int, colors: list[tuple[str, float]], radius: tuple[float, float], seed: int
) -> None:
    """Scatter small irregular chips (terrazzo, gravel), wrapped at the edges."""
    rng = random.Random(seed)
    size = image.size[0]
    draw = ImageDraw.Draw(image)
    names, weights = zip(*colors)
    for _ in range(count):
        color = _hex(rng.choices(names, weights)[0])
        jitter = rng.randint(-12, 12)
        color = tuple(max(0, min(255, c + jitter)) for c in color)
        cx, cy, rad = rng.uniform(0, size), rng.uniform(0, size), rng.uniform(*radius)
        corners = rng.randint(4, 7)
        start = rng.uniform(0, math.tau)
        shape = [
            (
                rad * rng.uniform(0.55, 1.15) * math.cos(start + math.tau * i / corners),
                rad * rng.uniform(0.55, 1.15) * math.sin(start + math.tau * i / corners),
            )
            for i in range(corners)
        ]
        for ox in (-size, 0, size):
            for oy in (-size, 0, size):
                if -rad * 2 < cx + ox < size + rad * 2 and -rad * 2 < cy + oy < size + rad * 2:
                    draw.polygon([(cx + ox + dx, cy + oy + dy) for dx, dy in shape], fill=color)


def _terrazzo(seed: int) -> Image.Image:
    # Cream graniglia with fine chips: rust, brown, grey, black, white (photos 32, 33, 38, 42).
    image = _grain(512, "#e4dbd1", 6, seed, blur=0.6, blotch=4)
    _chips(
        image,
        900,
        [
            ("#f7f4ee", 3),
            ("#cdb8a0", 3),
            ("#b07650", 2),
            ("#7b5038", 1.5),
            ("#8e8b86", 1.5),
            ("#34302d", 1),
            ("#d4a493", 1),
        ],
        (1.2, 3.2),
        seed + 1,
    )
    _chips(image, 2200, [("#c9b49c", 2), ("#a77352", 1), ("#5b4a40", 1), ("#f4efe8", 2)], (0.5, 1.2), seed + 2)
    return image


def _tiles(
    columns: int,
    tile_px: int,
    colors: list[str],
    grout: str,
    grout_px: int,
    seed: int,
    jitter: int = 10,
    bevel: bool = True,
) -> Image.Image:
    """Square tiles with grout lines (mosaic, cotto)."""
    rng = random.Random(seed)
    size = columns * tile_px
    image = Image.new("RGB", (size, size), grout)
    draw = ImageDraw.Draw(image)
    for row in range(columns):
        for column in range(columns):
            base = _hex(rng.choice(colors))
            shift = rng.randint(-jitter, jitter)
            color = tuple(max(0, min(255, c + shift)) for c in base)
            x0, y0 = column * tile_px + grout_px // 2, row * tile_px + grout_px // 2
            x1, y1 = x0 + tile_px - grout_px - 1, y0 + tile_px - grout_px - 1
            draw.rectangle((x0, y0, x1, y1), fill=color)
            if bevel:
                light = tuple(min(255, c + 14) for c in color)
                dark = tuple(max(0, c - 14) for c in color)
                draw.line((x0, y0, x1, y0), fill=light)
                draw.line((x0, y0, x0, y1), fill=light)
                draw.line((x0, y1, x1, y1), fill=dark)
                draw.line((x1, y0, x1, y1), fill=dark)
    return image


def _panels(seed: int) -> Image.Image:
    # Painted wall panelling (boiserie) of the entrance: 60 cm squares, shallow grooves (photos 32, 33).
    image = _grain(512, "#f2f0eb", 3, seed, blur=0.8)
    draw = ImageDraw.Draw(image)
    for offset in (0, 256):
        draw.line((offset, 0, offset, 511), fill=(212, 207, 197), width=3)
        draw.line((offset + 3, 0, offset + 3, 511), fill=(250, 249, 246), width=1)
        draw.line((0, offset, 511, offset), fill=(212, 207, 197), width=3)
        draw.line((0, offset + 3, 511, offset + 3), fill=(250, 249, 246), width=1)
    return image


def _stone(seed: int) -> Image.Image:
    # Grey, gravelly floor of the depositi (photos 44, 45).
    image = _grain(512, "#a29d95", 10, seed, blur=0.7, blotch=8)
    _chips(image, 2600, [("#7d7871", 2), ("#c3beb5", 2), ("#5e5953", 1), ("#b2a89a", 1)], (0.8, 2.6), seed + 3)
    return image


# name: (draw, metres per texture repeat, roughness)
FINISHES: dict[str, tuple[Callable[[], Image.Image], float, float]] = {
    "plaster_white": (lambda: _grain(256, "#f1eee8", 3, 11, blur=0.9, blotch=2), 1.0, 0.9),
    "plaster_pink": (lambda: _grain(256, "#e9d6cb", 5, 12, blur=1.0, blotch=7), 1.0, 0.95),
    "terrazzo": (lambda: _terrazzo(13), 1.0, 0.35),
    "mosaic_white": (lambda: _tiles(24, 20, ["#f3f1ec", "#efece6", "#f6f5f1"], "#bdb6ad", 3, 14, 6), 0.48, 0.3),
    "mosaic_green": (
        lambda: _tiles(24, 20, ["#2f6a4c", "#3c7656", "#285c42", "#46805f"], "#e9e7e1", 3, 15, 8),
        0.48,
        0.3,
    ),
    "panel_white": (lambda: _panels(16), 1.2, 0.7),
    "stone": (lambda: _stone(17), 1.0, 0.85),
    "cotto": (
        lambda: _tiles(4, 128, ["#b97a5a", "#ad6f50", "#c28463", "#a66a4c"], "#d3cabd", 6, 18, 12, False),
        1.2,
        0.8,
    ),
}


def texture_bytes(name: str) -> bytes:
    draw = FINISHES[name][0]
    buffer = io.BytesIO()
    draw().convert("RGB").save(buffer, "JPEG", quality=86, optimize=True)
    return buffer.getvalue()


def finish_params(name: str) -> tuple[float, float]:
    """(metres per repeat, roughness)."""
    if name not in FINISHES:
        raise ValueError(f"Unknown finish {name!r}; known: {', '.join(sorted(FINISHES))}")
    _draw, repeat, roughness = FINISHES[name]
    return repeat, roughness


# ---------------------------------------------------------------- geometry helpers

FACING = {"n": (0.0, -1.0), "s": (0.0, 1.0), "e": (1.0, 0.0), "w": (-1.0, 0.0)}


def plan_box(x0: float, y0: float, x1: float, y1: float, bottom: float, top: float) -> tuple[float, ...]:
    """Plan rectangle (metres, x east / y south) + heights → GlbBuilder box (x0, x1, y0, y1, z0, z1; glTF y up)."""
    return (min(x0, x1), max(x0, x1), bottom, top, min(y0, y1), max(y0, y1))


def local_box(
    origin: tuple[float, float], facing: str, u0: float, u1: float, d0: float, d1: float, z0: float, z1: float
) -> tuple[float, ...]:
    """Box in a fixture's frame: u along the wall, d away from it (into the room), z up."""
    fx, fy = FACING[facing]
    ux, uy = -fy, fx
    xs, ys = [], []
    for u in (u0, u1):
        for d in (d0, d1):
            xs.append(origin[0] + u * ux + d * fx)
            ys.append(origin[1] + u * uy + d * fy)
    return plan_box(min(xs), min(ys), max(xs), max(ys), z0, z1)


def along_box(
    wall_or_opening: dict[str, Any], start: float, end: float, a0: float, a1: float, bottom: float, top: float
) -> tuple[float, ...]:
    """Box spanning [start, end] along a wall/opening and [at + a0, at + a1] across it."""
    at = wall_or_opening["at"]
    if wall_or_opening["horizontal"]:
        return plan_box(start, at + a0, end, at + a1, bottom, top)
    return plan_box(at + a0, start, at + a1, end, bottom, top)


def vault(
    rect: tuple[float, float, float, float],
    axis: str,
    spring: float,
    crown: float,
    thickness: float = 0.06,
    segments: int = 18,
) -> tuple[list[float], list[float], list[int]]:
    """Segmental barrel vault over a plan rectangle; ``axis`` is the direction of its ridge (x or y)."""
    x0, y0, x1, y1 = rect
    span = (y1 - y0) if axis == "x" else (x1 - x0)
    rise = max(0.05, crown - spring)
    radius = (span * span / 4 + rise * rise) / (2 * rise)
    half = math.asin(min(1.0, span / 2 / radius))
    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for shell, sign in ((0.0, -1.0), (thickness, 1.0)):  # intrados (normals down) and extrados (normals up)
        ring = []
        for i in range(segments + 1):
            angle = -half + 2 * half * i / segments
            across = math.sin(angle) * (radius + shell)
            height = crown - radius + math.cos(angle) * (radius + shell)
            ring.append((across, height, math.sin(angle) * sign, math.cos(angle) * sign))
        for i in range(segments):
            base = len(positions) // 3
            for (across, height, n_across, n_up), along in (
                (ring[i], 0),
                (ring[i + 1], 0),
                (ring[i + 1], 1),
                (ring[i], 1),
            ):
                if axis == "x":
                    px, py = (x0 if along == 0 else x1), (y0 + y1) / 2 + across
                    positions.extend((px, height, py))
                    normals.extend((0.0, n_up, n_across))
                else:
                    px, py = (x0 + x1) / 2 + across, (y0 if along == 0 else y1)
                    positions.extend((px, height, py))
                    normals.extend((n_across, n_up, 0.0))
            indices.extend((base, base + 1, base + 2, base, base + 2, base + 3))
    return positions, normals, indices


# ---------------------------------------------------------------- fixtures


def _wc(f: dict[str, Any]) -> list[tuple]:  # wall-hung pan + flush plate (photo 42)
    return [
        (-0.18, 0.18, 0.02, 0.54, 0.24, 0.42, "ceramic"),
        (-0.19, 0.19, 0.02, 0.50, 0.42, 0.45, "ceramic"),
        (-0.12, 0.12, 0.0, 0.015, 0.95, 1.12, "ceramic"),
    ]


def _bidet(f: dict[str, Any]) -> list[tuple]:
    return [(-0.18, 0.18, 0.02, 0.52, 0.22, 0.40, "ceramic")]


def _washbasin(f: dict[str, Any]) -> list[tuple]:  # wall-hung basin, optional mirror (photo 43)
    w = float(f.get("width", 0.6)) / 2
    parts = [(-w, w, 0.0, 0.46, 0.72, 0.86, "ceramic"), (-0.05, 0.05, 0.0, 0.06, 0.46, 0.72, "ceramic")]
    if f.get("mirror", True):
        parts.append((-w + 0.05, w - 0.05, 0.0, 0.012, 1.15, 1.80, "mirror"))
    return parts


def _shower(f: dict[str, Any]) -> list[tuple]:
    w, d = float(f.get("width", 0.9)) / 2, float(f.get("depth", 0.9))
    return [(-w, w, 0.0, d, 0.0, 0.05, "ceramic"), (-0.015, 0.015, 0.0, 0.04, 0.9, 2.05, "rail")]


def _radiator(f: dict[str, Any]) -> list[tuple]:
    w = float(f.get("width", 0.8))
    columns = max(3, int(w / 0.075))
    pitch = w / columns
    return [
        (-w / 2 + i * pitch + 0.008, -w / 2 + (i + 1) * pitch - 0.008, 0.03, 0.11, 0.14, 0.74, "radiator")
        for i in range(columns)
    ]


def _ac(f: dict[str, Any]) -> list[tuple]:  # split unit (photos 32, 36, 38)
    z = float(f.get("z", 2.25))
    return [(-0.42, 0.42, 0.0, 0.21, z, z + 0.29, "appliance")]


def _washer(f: dict[str, Any]) -> list[tuple]:  # washer + dryer column (photo 41)
    stack = int(f.get("stack", 1))
    return [(-0.3, 0.3, 0.0, 0.6, i * 0.86, i * 0.86 + 0.85, "appliance") for i in range(stack)]


def _splashback(f: dict[str, Any]) -> list[tuple]:  # tiled panel behind a basin (photo 43)
    w = float(f.get("width", 0.8)) / 2
    z0, z1 = f.get("z", (0.85, 2.0))
    return [(-w, w, 0.0, 0.008, float(z0), float(z1), "finish:" + f.get("finish", "mosaic_green"))]


FIXTURES: dict[str, tuple[str, Callable[[dict[str, Any]], list[tuple]]]] = {
    "wc": ("WC sospeso", _wc),
    "bidet": ("Bidet", _bidet),
    "washbasin": ("Lavabo", _washbasin),
    "shower": ("Piatto doccia", _shower),
    "radiator": ("Radiatore", _radiator),
    "ac": ("Split climatizzatore", _ac),
    "washer": ("Lavatrice / asciugatrice", _washer),
    "splashback": ("Rivestimento a mosaico", _splashback),
}


# ---------------------------------------------------------------- details


def _colour(glb: Any, palette: dict[str, str], key: str, roughness: float = 0.6, metallic: float = 0.0) -> int:
    return glb.material(palette.get(key, key), roughness=roughness, metallic=metallic)


def glazed_partition(glb: Any, geometry: Any, wall: dict[str, Any], index: int, palette: dict[str, str]) -> None:
    """Framed glass partition in place of a solid wall (``type: glazed``)."""
    frame = _colour(glb, palette, "frame", 0.45)
    glass = glb.material(palette["glass"], 0.28, roughness=0.08)
    member, depth = 0.055, min(wall["t"], 0.08) / 2
    spacing = float(wall.get("post_spacing", 1.0))
    transoms = [float(z) for z in wall.get("transoms", (0.9, 2.1))]
    frames, panes = [], []
    for start, end, bottom, top in geometry.wall_pieces(wall):
        posts = max(1, math.ceil((end - start) / spacing))
        for i in range(posts + 1):
            p = start + (end - start) * i / posts
            p0 = min(max(p - member / 2, start), end - member)
            frames.append(along_box(wall, p0, p0 + member, -depth, depth, bottom, top))
        rails = [bottom, top - member] + [z for z in transoms if bottom + member < z < top - member]
        for z in rails:
            frames.append(along_box(wall, start, end, -depth, depth, z, z + member))
        panes.append(along_box(wall, start, end, -0.006, 0.006, bottom + member, top - member))
    glb.add(f"{wall['name']} — telaio", frames, frame, {"id": f"wall{index}", "layer": "walls"})
    glb.add(f"{wall['name']} — vetro", panes, glass, {"id": f"wall{index}g", "layer": "walls"})


def _inner_sign(geometry: Any, item: dict[str, Any], wall_t: float) -> int:
    """+1 / -1: the side of a wall that faces a room (the other side is outside), by probing both sides."""
    from shapely.geometry import Point

    rooms = geometry.room_union
    middle = (item["start"] + item["end"]) / 2
    for sign in (1, -1):
        probe = item["at"] + sign * (wall_t / 2 + 0.15)
        point = Point(middle, probe) if item["horizontal"] else Point(probe, middle)
        if rooms.contains(point):
            return sign
    return 1


def opening_details(
    glb: Any,
    geometry: Any,
    opening: dict[str, Any],
    index: int,
    palette: dict[str, str],
    heights: dict[str, tuple[float, float]],
) -> None:
    wall = next((item for item in geometry.walls if opening in geometry.openings_on(item)), None)
    t = wall["t"] if wall else 0.15
    if wall and wall.get("type") == "glazed":
        frame_colour = palette["frame"]
    else:
        frame_colour = opening.get("frame") or (
            palette["window_frame"]
            if opening["kind"] == "window"
            else palette["frame"] if opening["kind"] == "glazing" else palette["door_leaf"]
        )
    frame = glb.material(frame_colour, roughness=0.5)
    bottom, top = opening["heights"]
    start, end, width = opening["start"], opening["end"], opening["end"] - opening["start"]
    m = 0.05
    parts: list[tuple] = []
    leaves: list[tuple[str, list[tuple], int]] = []
    kind, leaf = opening["kind"], opening.get("leaf")
    if kind in {"window", "glazing"}:
        d = 0.035
        parts += [
            along_box(opening, start, start + m, -d, d, bottom, top),
            along_box(opening, end - m, end, -d, d, bottom, top),
            along_box(opening, start, end, -d, d, bottom, bottom + m),
            along_box(opening, start, end, -d, d, top - m, top),
        ]
        bays = max(1, math.ceil(width / (0.8 if kind == "window" else 1.25)))
        for i in range(1, bays):
            p = start + width * i / bays
            parts.append(along_box(opening, p - m / 2, p + m / 2, -d, d, bottom, top))
        if kind == "glazing" and top - bottom > 2.2:
            parts.append(along_box(opening, start, end, -d, d, 2.1, 2.1 + m))
        if bottom > 0:
            sign = _inner_sign(geometry, opening, t)
            sill = glb.material(palette["sill"], roughness=0.7)
            leaves.append(
                (
                    "Davanzale",
                    [
                        along_box(
                            opening,
                            start - 0.03,
                            end + 0.03,
                            -t / 2 - 0.03 * (sign < 0),
                            t / 2 + 0.03 * (sign > 0),
                            bottom - 0.03,
                            bottom,
                        )
                    ],
                    sill,
                )
            )
        if opening.get("shutters"):
            sign = _inner_sign(geometry, opening, t)
            face = sign * t / 2
            half = width / 2
            shutter = glb.material(palette["shutter"], roughness=0.55)
            a0, a1 = sorted((face + sign * 0.005, face + sign * 0.035))
            leaves.append(
                (
                    "Scuretti",
                    [
                        along_box(opening, start - half, start, a0, a1, bottom, top),
                        along_box(opening, end, end + half, a0, a1, bottom, top),
                    ],
                    shutter,
                )
            )
    elif kind in {"door", "garage"}:
        a = t / 2 + 0.01
        parts += [
            along_box(opening, start - m, start, -a, a, 0.0, top + m),
            along_box(opening, end, end + m, -a, a, 0.0, top + m),
            along_box(opening, start - m, end + m, -a, a, top, top + m),
        ]
        leaf = leaf or "white"
        if leaf == "closed":  # closed (double) leaf in the wall plane
            leaves.append(
                (
                    "Anta chiusa",
                    [along_box(opening, start, end, -0.03, 0.03, 0.0, top)],
                    glb.material(opening.get("leaf_colour") or palette["door_leaf"], roughness=0.45),
                )
            )
        if leaf in {"white", "glass"}:
            swing = opening.get("swing", 1)
            near, far = swing * t / 2, swing * (t / 2 + width - 0.02)
            hinge = end - 0.04 if opening.get("hinge") == "end" else start
            leaf_box = along_box(opening, hinge, hinge + 0.04, min(near, far), max(near, far), 0.01, top - 0.01)
            if leaf == "white":
                leaves.append(("Anta", [leaf_box], glb.material(palette["door_leaf"], roughness=0.45)))
            else:  # framed glass leaf (shop door)
                x0, x1, z0, z1, y0, y1 = leaf_box
                if opening["horizontal"]:
                    rails = [
                        (x0, x1, z0, z0 + 0.1, y0, y1),
                        (x0, x1, z1 - m, z1, y0, y1),
                        (x0, x1, z0, z1, y0, y0 + m),
                        (x0, x1, z0, z1, y1 - m, y1),
                    ]
                else:
                    rails = [
                        (x0, x1, z0, z0 + 0.1, y0, y1),
                        (x0, x1, z1 - m, z1, y0, y1),
                        (x0, x0 + m, z0, z1, y0, y1),
                        (x1 - m, x1, z0, z1, y0, y1),
                    ]
                leaves.append(("Anta — telaio", rails, glb.material(palette["frame"], roughness=0.45)))
                cx = (x0 + x1) / 2
                pane = (
                    (cx - 0.006, cx + 0.006, z0, z1, y0, y1)
                    if opening["horizontal"]
                    else (x0, x1, z0, z1, (y0 + y1) / 2 - 0.006, (y0 + y1) / 2 + 0.006)
                )
                leaves.append(("Anta — vetro", [pane], glb.material(palette["glass"], 0.28, roughness=0.08)))
    elif kind == "sliding":
        leaf = leaf or "barn"
        if leaf == "barn":  # leaf on a top rail, half open (photo 37)
            swing = opening.get("swing", 1)
            a0, a1 = sorted((swing * (t / 2 + 0.02), swing * (t / 2 + 0.06)))
            shift = width * 0.45
            barn = glb.material(palette["barn_door"], roughness=0.5)
            leaves.append(
                ("Porta scorrevole — anta", [along_box(opening, start + shift, end + shift, a0, a1, 0.01, top)], barn)
            )
            r0, r1 = sorted((swing * (t / 2 + 0.005), swing * (t / 2 + 0.03)))
            leaves.append(
                (
                    "Porta scorrevole — binario",
                    [along_box(opening, start - 0.05, end + width + 0.05, r0, r1, top + 0.02, top + 0.06)],
                    glb.material(palette["rail"], roughness=0.35, metallic=0.2),
                )
            )
    if parts:
        glb.add(f"{opening['name']} — telaio", parts, frame, {"id": f"opening{index}f", "layer": "walls"})
    for n, (name, boxes, material) in enumerate(leaves):
        glb.add(f"{opening['name']} — {name.lower()}", boxes, material, {"id": f"opening{index}l{n}", "layer": "walls"})


def room_details(glb: Any, geometry: Any, room: dict[str, Any], palette: dict[str, str], ceilings: bool) -> None:
    from shapely.geometry import box as shape_box
    from shapely.ops import unary_union

    from .build_unit_model import prism

    item = room["spec"]
    net = room["net"]
    cuts = [geometry.opening_footprint(opening) for opening in geometry.openings]
    cuts += [wall["footprint"].buffer(0.06, join_style=2) for wall in geometry.walls if wall.get("type") == "glazed"]
    cut = unary_union(cuts) if cuts else None
    for n, lining in enumerate(item.get("cladding", [])):
        ring = net.difference(net.buffer(-0.012, join_style=2))
        if cut is not None:
            ring = ring.difference(cut)
        z0, z1 = float(lining.get("from", 0.0)), float(lining.get("height", room["height"]))
        glb.add_mesh(
            f"{room['label']} — rivestimento",
            *prism(ring, z0, z1),
            glb.finish(lining["finish"]),
            {"id": f"lining-{room['id']}-{n}", "layer": "walls"},
        )
    ceiling = item.get("ceiling") or {}
    if not ceilings and not ceiling:
        return
    material = glb.material(palette["ceiling"], roughness=0.9)
    if "vault" in ceiling and "profile" in ceiling["vault"]:  # sloping vault under a stair flight
        v = ceiling["vault"]
        axis = v.get("axis", "x")
        convert = geometry.mx if axis == "x" else geometry.my
        profile = [(convert(p), float(z)) for p, z in v["profile"]]
        glb.add_mesh(
            f"{room['label']} — volta rampante",
            *rampant_vault(net.bounds, axis, profile, float(v.get("rise", 0.4))),
            glb.finish(v["finish"]) if v.get("finish") else material,
            {"id": f"vault-{room['id']}", "layer": "ceiling"},
        )
    elif "vault" in ceiling:
        v = ceiling["vault"]
        x0, y0, x1, y1 = net.bounds
        glb.add_mesh(
            f"{room['label']} — volta",
            *vault((x0, y0, x1, y1), v.get("axis", "y"), float(v["spring"]), room["height"]),
            glb.finish(v["finish"]) if v.get("finish") else material,
            {"id": f"vault-{room['id']}", "layer": "ceiling"},
        )
    else:
        slab = room["polygon"].union(shape_box(*net.bounds)).intersection(room["polygon"].buffer(0.1, join_style=2))
        glb.add_mesh(
            f"{room['label']} — soffitto",
            *prism(slab, room["height"], room["height"] + 0.06),
            material,
            {"id": f"ceiling-{room['id']}", "layer": "ceiling"},
        )


def structure_details(glb: Any, geometry: Any, palette: dict[str, str]) -> None:
    spec = geometry.spec
    if geometry.pillars:
        boxes = [plan_box(*pillar.bounds, 0.0, float(spec.get("wall_height_m", 3.0))) for pillar in geometry.pillars]
        glb.add("Pilastri", boxes, glb.material(palette["pillar"], roughness=0.85), {"id": "pillars", "layer": "walls"})
    beams = []
    for beam in spec.get("beams", []):
        (ax, ay), (bx, by) = (geometry.mx(beam["a"][0]), geometry.my(beam["a"][1])), (
            geometry.mx(beam["b"][0]),
            geometry.my(beam["b"][1]),
        )
        w, d = float(beam.get("w", 0.22)) / 2, float(beam.get("d", 0.3))
        top = float(beam.get("top", spec.get("wall_height_m", 3.0)))
        if ay == by:
            beams.append(plan_box(ax, ay - w, bx, ay + w, top - d, top))
        else:
            beams.append(plan_box(ax - w, ay, ax + w, by, top - d, top))
    if beams:
        glb.add(
            "Travi a vista", beams, glb.material(palette["beam"], roughness=0.85), {"id": "beams", "layer": "walls"}
        )


def fixture_details(glb: Any, geometry: Any, palette: dict[str, str]) -> None:
    for index, fixture in enumerate(geometry.spec.get("fixtures", []), start=1):
        kind = fixture["kind"]
        if kind not in FIXTURES:
            raise ValueError(f"Unknown fixture {kind!r}; known: {', '.join(FIXTURES)}")
        label, parts = FIXTURES[kind]
        origin = (geometry.mx(fixture["at"][0]), geometry.my(fixture["at"][1]))
        by_material: dict[str, list[tuple]] = {}
        for u0, u1, d0, d1, z0, z1, material in parts(fixture):
            by_material.setdefault(material, []).append(local_box(origin, fixture["facing"], u0, u1, d0, d1, z0, z1))
        name = fixture.get("name", label)
        for n, (material, boxes) in enumerate(by_material.items()):
            if material.startswith("finish:"):
                mat = glb.finish(material.split(":", 1)[1])
            elif material == "mirror":
                mat = glb.material(palette["mirror"], roughness=0.1, metallic=0.25)
            elif material == "rail":
                mat = glb.material(palette["rail"], roughness=0.35, metallic=0.2)
            else:
                mat = glb.material(palette[material], roughness=0.25 if material == "ceramic" else 0.5)
            glb.add(name, boxes, mat, {"id": f"fixture{index}m{n}", "layer": "fixtures", "kind": kind})


# ---------------------------------------------------------------- rear: external stairs, facade, forecourt


def _brick(seed: int) -> Image.Image:
    # Ravenna brick of the rear facade and stair (photo 28): buff to pink, running bond, light mortar.
    # 16 courses of 6.5 cm and 26 cm bricks in 1.04 m; drawn wrapped so the texture tiles.
    rng = random.Random(seed)
    image = Image.new("RGB", (512, 512), "#d6c9b6")
    draw = ImageDraw.Draw(image)
    colours = ["#c9a07e", "#bf9473", "#d2ad8c", "#b5876a", "#c79a7a", "#d8b796", "#a97b5d"]
    for row in range(16):
        offset = 64 if row % 2 else 0
        for column in range(4):
            x0 = column * 128 + offset
            base = _hex(rng.choices(colours, [3, 3, 2, 2, 2, 1, 1])[0])
            shift = rng.randint(-10, 10)
            colour = tuple(max(0, min(255, c + shift)) for c in base)
            for dx in (-512, 0):  # the shifted course's last brick wraps to the left edge
                draw.rectangle((x0 + dx + 3, row * 32 + 3, x0 + dx + 124, row * 32 + 28), fill=colour)
    noise = _grain(512, "#808080", 10, seed + 1, blur=0.6)
    return Image.blend(image, noise, 0.12)


def _cobbles(seed: int) -> Image.Image:
    # Rounded river stones of the forecourt in front of the arch (photo 28).
    rng = random.Random(seed)
    image = _grain(512, "#857c70", 8, seed, blur=0.8)
    draw = ImageDraw.Draw(image)
    for _ in range(520):
        cx, cy, r = rng.uniform(0, 512), rng.uniform(0, 512), rng.uniform(11, 19)
        base = _hex(rng.choice(["#b3a898", "#a49a8c", "#c4b9a8", "#978d80", "#bdb2a2"]))
        for ox in (-512, 0, 512):
            for oy in (-512, 0, 512):
                box_ = (cx + ox - r, cy + oy - r * 0.8, cx + ox + r, cy + oy + r * 0.8)
                draw.ellipse(box_, fill=tuple(max(0, c - 25) for c in base))
                draw.ellipse((box_[0] + 2, box_[1] + 2, box_[2] - 3, box_[3] - 3), fill=base)
    return image


def _deck(seed: int) -> Image.Image:
    # Weathered timber deck of the garden path (photo 28): 14 cm boards, staggered butt joints.
    rng = random.Random(seed)
    image = Image.new("RGB", (512, 512), "#3e352d")
    draw = ImageDraw.Draw(image)
    for board in range(8):
        y0 = board * 64
        cut = rng.randint(40, 470)
        for x0, x1 in ((0, cut - 2), (cut + 2, 512)):
            base = _hex(rng.choice(["#8d7a66", "#97846f", "#7f6d5b", "#a08d78"]))
            draw.rectangle((x0, y0 + 3, x1, y0 + 61), fill=base)
            for _ in range(14):  # grain streaks
                yy = rng.randint(y0 + 6, y0 + 58)
                draw.line((x0, yy, x1, yy + rng.randint(-2, 2)), fill=tuple(max(0, c - 14) for c in base))
    return image


def _hedge(seed: int) -> Image.Image:
    image = _grain(256, "#3d5a2a", 14, seed, blur=0.6, blotch=10)
    _chips(image, 1400, [("#5b7d3a", 3), ("#2c4620", 2), ("#6f9147", 1)], (1.0, 2.6), seed + 1)
    return image


def _pebbles(seed: int) -> Image.Image:
    image = _grain(256, "#d9d8d3", 6, seed)
    _chips(image, 900, [("#f4f4f1", 3), ("#e6e5e0", 2), ("#c7c6c0", 1)], (2.5, 5.0), seed + 1)
    return image


FINISHES.update(
    {
        "brick": (lambda: _brick(21), 1.04, 0.85),
        "cobbles": (lambda: _cobbles(22), 1.0, 0.8),
        "deck": (lambda: _deck(23), 1.12, 0.75),
        "hedge": (lambda: _hedge(24), 0.6, 0.95),
        "pebbles": (lambda: _pebbles(25), 0.5, 0.7),
    }
)
PALETTE.update({"stone": "#ddd6c8", "iron": "#27292a", "urn": "#ebe8e1", "plant": "#4f6e34"})


def rampant_vault(
    rect: tuple[float, float, float, float],
    axis: str,
    profile: list[tuple[float, float]],
    rise: float,
    thickness: float = 0.06,
    segments: int = 14,
) -> tuple[list[float], list[float], list[int]]:
    """Barrel vault whose crown follows ``profile`` [(position along the axis in m, crown height)]: the sloping
    vault under a stair flight. Same cross-section everywhere, raised or lowered along the axis."""
    x0, y0, x1, y1 = rect
    span = (y1 - y0) if axis == "x" else (x1 - x0)
    radius = (span * span / 4 + rise * rise) / (2 * rise)
    half = math.asin(min(1.0, span / 2 / radius))
    profile = sorted(profile)
    lo, hi = (x0, x1) if axis == "x" else (y0, y1)
    stations = [lo] + [p for p, _ in profile if lo < p < hi] + [hi]

    def crown_at(p: float) -> float:
        if p <= profile[0][0]:
            return profile[0][1]
        for (pa, za), (pb, zb) in zip(profile, profile[1:]):
            if p <= pb:
                return za + (zb - za) * (p - pa) / (pb - pa)
        return profile[-1][1]

    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for shell, sign in ((0.0, -1.0), (thickness, 1.0)):
        for sa, sb in zip(stations, stations[1:]):
            for i in range(segments):
                base = len(positions) // 3
                for k, station in ((i, sa), (i + 1, sa), (i + 1, sb), (i, sb)):
                    angle = -half + 2 * half * k / segments
                    across = math.sin(angle) * (radius + shell)
                    height = crown_at(station) - radius + math.cos(angle) * (radius + shell)
                    if axis == "x":
                        positions.extend((station, height, (y0 + y1) / 2 + across))
                        normals.extend((0.0, math.cos(angle) * sign, math.sin(angle) * sign))
                    else:
                        positions.extend(((x0 + x1) / 2 + across, height, station))
                        normals.extend((math.sin(angle) * sign, math.cos(angle) * sign, 0.0))
                indices.extend((base, base + 1, base + 2, base, base + 2, base + 3))
    return positions, normals, indices


def _merge(meshes: list[tuple[list[float], list[float], list[int]]]) -> tuple[list[float], list[float], list[int]]:
    positions: list[float] = []
    normals: list[float] = []
    indices: list[int] = []
    for p, n, i in meshes:
        offset = len(positions) // 3
        positions += p
        normals += n
        indices += [value + offset for value in i]
    return positions, normals, indices


def elevation(shape, along: str, a0: float, a1: float) -> tuple[list[float], list[float], list[int]]:
    """Extrude an elevation polygon (u along the wall, v up) across the wall, from a0 to a1 (metres)."""
    from .build_unit_model import prism

    p, n, i = prism(shape, a0, a1)  # vertices come out as (u, across, v)
    positions: list[float] = []
    normals: list[float] = []
    for k in range(0, len(p), 3):
        u, across, v = p[k : k + 3]
        nu, nacross, nv = n[k : k + 3]
        if along == "x":
            positions.extend((u, v, across))
            normals.extend((nu, nv, nacross))
        else:
            positions.extend((across, v, u))
            normals.extend((nacross, nv, nu))
    return positions, normals, i


def _segment(o0: float, o1: float, spring: float, crown: float, steps: int = 16):
    """Elevation polygon of an arched opening: jambs up to ``spring``, segmental arch up to ``crown``."""
    from shapely.geometry import Polygon

    width, rise = o1 - o0, max(0.02, crown - spring)
    radius = (width * width / 4 + rise * rise) / (2 * rise)
    centre, half = (o0 + o1) / 2, math.asin(min(1.0, width / 2 / radius))
    arc = [
        (
            centre + radius * math.sin(-half + 2 * half * k / steps),
            crown - radius + radius * math.cos(-half + 2 * half * k / steps),
        )
        for k in range(steps + 1)
    ]
    return Polygon([(o0, -0.01), (o1, -0.01), *reversed(arc)])


def external_stairs(glb: Any, geometry: Any, palette: dict[str, str]) -> None:
    """``external_stairs``: flights/landings (solid masonry, hollow over rooms down to ``base``), parapets with stone
    copings, piers with urns, iron railings, an arched opening, facade linings, paving and hedges."""
    from shapely.geometry import Point
    from shapely.geometry import box as shape_box

    from .build_unit_model import prism

    spec = geometry.spec.get("external_stairs")
    if not spec:
        return
    mx, my = geometry.mx, geometry.my
    rooms = geometry.room_union
    brick = glb.finish(spec.get("finish", "brick"))
    stone = glb.material(palette["stone"], roughness=0.7)
    layer = {"layer": "walls"}

    def rect(r):
        xa, xb, ya, yb = mx(r[0]), mx(r[2]), my(r[1]), my(r[3])
        return shape_box(min(xa, xb), min(ya, yb), max(xa, xb), max(ya, yb))

    def mass(shape, top: float, base: float, cap: float = 0.05):
        meshes = [prism(shape.difference(rooms), 0.0, top - cap)]
        inside = shape.intersection(rooms)
        if not inside.is_empty and base < top - cap:
            meshes.append(prism(inside, base, top - cap))
        return meshes

    for index, flight in enumerate(spec.get("flights", []), start=1):
        shape = rect(flight["rect"])
        x0, y0, x1, y1 = shape.bounds
        z0, z1 = float(flight["from"]), float(flight["to"])
        base = flight.get("base", [0.0, 0.0])
        base = [float(base), float(base)] if isinstance(base, (int, float)) else [float(b) for b in base]
        bricks, caps = [], []
        if z0 == z1:  # landing
            bricks += mass(shape, z1, base[0])
            caps.append(prism(shape, z1 - 0.05, z1))
        else:
            risers = int(flight["risers"])
            treads = risers - 1
            up = flight["up"]
            length = (x1 - x0) if up in "we" else (y1 - y0)
            depth = length / treads
            riser = (z1 - z0) / risers
            for i in range(treads):
                top = z0 + riser * (i + 1)
                b = base[0] + (base[1] - base[0]) * (i + 0.5) / treads
                nose = 0.03
                if up == "w":
                    strip, cap = shape_box(x1 - depth * (i + 1), y0, x1 - depth * i, y1), shape_box(
                        x1 - depth * (i + 1), y0, x1 - depth * i + nose, y1
                    )
                elif up == "e":
                    strip, cap = shape_box(x0 + depth * i, y0, x0 + depth * (i + 1), y1), shape_box(
                        x0 + depth * i - nose, y0, x0 + depth * (i + 1), y1
                    )
                elif up == "n":
                    strip, cap = shape_box(x0, y1 - depth * (i + 1), x1, y1 - depth * i), shape_box(
                        x0, y1 - depth * (i + 1), x1, y1 - depth * i + nose
                    )
                else:
                    strip, cap = shape_box(x0, y0 + depth * i, x1, y0 + depth * (i + 1)), shape_box(
                        x0, y0 + depth * i - nose, x1, y0 + depth * (i + 1)
                    )
                bricks += mass(strip, top, b, 0.04)
                caps.append(prism(cap, top - 0.04, top))
        name = flight.get("name", f"Scala {index}")
        glb.add_mesh(f"{name} — muratura", *_merge(bricks), brick, {"id": f"stair{index}", **layer})
        glb.add_mesh(f"{name} — pedate", *_merge(caps), stone, {"id": f"stair{index}t", **layer})

    for index, parapet in enumerate(spec.get("parapets", []), start=1):
        from shapely.geometry import Polygon

        along = parapet["along"]
        conv_u, conv_a = (mx, my) if along == "x" else (my, mx)
        points = [(conv_u(u), float(z)) for u, z in parapet["points"]]
        bottom = float(parapet.get("base", 0.0))
        at, half = conv_a(parapet["at"]), float(parapet.get("t", 0.2)) / 2
        body = Polygon([(points[0][0], bottom), (points[-1][0], bottom), *reversed(points)])
        glb.add_mesh(
            parapet.get("name", "Parapetto"),
            *elevation(body, along, at - half, at + half),
            brick,
            {"id": f"parapet{index}", **layer},
        )
        coping = [
            Polygon([(ua, za), (ub, zb), (ub, zb + 0.07), (ua, za + 0.07)])
            for (ua, za), (ub, zb) in zip(points, points[1:])
            if abs(ub - ua) > 1e-6
        ]
        glb.add_mesh(
            f"{parapet.get('name', 'Parapetto')} — copertina",
            *_merge([elevation(c, along, at - half - 0.025, at + half + 0.025) for c in coping]),
            stone,
            {"id": f"parapet{index}c", **layer},
        )

    urns, plants, piers, pier_caps = [], [], [], []
    for pier in spec.get("piers", []):
        shape, top = rect(pier["rect"]), float(pier["top"])
        piers.append(prism(shape, 0.0, top - 0.07))
        pier_caps.append(prism(shape.buffer(0.03, join_style=2), top - 0.07, top))
        if pier.get("urn", True):
            c = shape.centroid
            for r, za, zb in ((0.11, 0.0, 0.12), (0.16, 0.12, 0.2), (0.24, 0.2, 0.5), (0.27, 0.5, 0.57)):
                urns.append(prism(Point(c.x, c.y).buffer(r, 6), top + za, top + zb))
            plants.append(prism(Point(c.x, c.y).buffer(0.21, 5), top + 0.57, top + 0.75))
    if piers:
        glb.add_mesh("Pilastrini", *_merge(piers), brick, {"id": "piers", **layer})
        glb.add_mesh("Pilastrini — cimase", *_merge(pier_caps), stone, {"id": "piersc", **layer})
    if urns:
        glb.add_mesh(
            "Vasi in pietra", *_merge(urns), glb.material(palette["urn"], roughness=0.6), {"id": "urns", **layer}
        )
        glb.add_mesh("Piante nei vasi", *_merge(plants), glb.finish("hedge"), {"id": "urnsp", **layer})

    iron = glb.material(palette["iron"], roughness=0.5, metallic=0.3)
    for index, railing in enumerate(spec.get("railings", []), start=1):
        (ax, ay), (bx, by) = (mx(railing["a"][0]), my(railing["a"][1])), (mx(railing["b"][0]), my(railing["b"][1]))
        z, h = float(railing["z"]), float(railing.get("h", 1.0))
        horizontal = abs(by - ay) < abs(bx - ax)
        lo, hi = sorted((ax, bx)) if horizontal else sorted((ay, by))
        at = ay if horizontal else ax

        def bar(u0, u1, z0_, z1_, w=0.012):
            return (
                plan_box(u0, at - w, u1, at + w, z0_, z1_) if horizontal else plan_box(at - w, u0, at + w, u1, z0_, z1_)
            )

        boxes = [
            bar(lo, hi, z + h - 0.04, z + h, 0.025),
            bar(lo, hi, z + 0.08, z + 0.11),
            bar(lo, hi, z + 0.55, z + 0.57),
        ]
        count = max(2, int((hi - lo) / 0.12))
        for k in range(count + 1):
            u = lo + (hi - lo) * k / count
            boxes.append(bar(u - 0.01, u + 0.01, z, z + h))
        glb.add(railing.get("name", "Ringhiera"), boxes, iron, {"id": f"railing{index}", **layer})

    for index, arch in enumerate(spec.get("arches", []), start=1):
        u0, u1 = sorted((mx(arch["range"][0]), mx(arch["range"][1])))
        o0, o1 = sorted((mx(arch["opening"][0]), mx(arch["opening"][1])))
        top, at, half = float(arch["top"]), my(arch["at"]), float(arch.get("t", 0.3)) / 2
        body = shape_box(u0, 0.0, u1, top - 0.06).difference(
            _segment(o0, o1, float(arch["spring"]), float(arch["crown"]))
        )
        glb.add_mesh(
            arch.get("name", "Arco"),
            *elevation(body, "x", at - half, at + half),
            brick,
            {"id": f"arch{index}", **layer},
        )
        glb.add_mesh(
            f"{arch.get('name', 'Arco')} — cimasa",
            *elevation(shape_box(u0, top - 0.06, u1, top), "x", at - half - 0.02, at + half + 0.02),
            stone,
            {"id": f"arch{index}c", **layer},
        )

    for index, lining in enumerate(spec.get("facade_linings", []), start=1):
        wall = next(w for w in geometry.walls if w["name"] == lining["wall"])
        sign = -_inner_sign(geometry, {**wall, "start": wall["start"], "end": wall["end"]}, wall["t"])
        face = wall["at"] + sign * wall["t"] / 2
        body = shape_box(wall["start"], 0.0, wall["end"], float(lining["to"]))
        for opening in geometry.openings_on(wall):
            bottom, top = opening["heights"]
            body = body.difference(shape_box(opening["start"], bottom, opening["end"], top))
        a0, a1 = sorted((face, face + sign * 0.02))
        glb.add_mesh(
            lining.get("name", f"{wall['name']} — paramento esterno"),
            *elevation(body, "x" if wall["horizontal"] else "y", a0, a1),
            glb.finish(lining.get("finish", "brick")),
            {"id": f"facade{index}", **layer},
        )

    for index, paving in enumerate(spec.get("paving", []), start=1):
        top = float(paving.get("top", 0.02))
        glb.add_mesh(
            paving.get("name", "Pavimentazione esterna"),
            *prism(rect(paving["rect"]), -0.05, top),
            glb.finish(paving["finish"]),
            {"id": f"paving{index}", "layer": "site"},
        )
    for index, hedge in enumerate(spec.get("hedges", []), start=1):
        shape = rect(hedge["rect"])
        glb.add_mesh(
            hedge.get("name", "Siepe"),
            *prism(shape.buffer(-0.04, join_style=1), 0.0, float(hedge.get("h", 0.9))),
            glb.finish("hedge"),
            {"id": f"hedge{index}", "layer": "site"},
        )
