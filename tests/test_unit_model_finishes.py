"""build_unit_model: specs without ``finishes`` keep the plain model; with them, textures and fittings are added."""

import json
import struct

from sister.command_tools.build_unit_model import Geometry, build_glb, build_svg


def _doc(glb: bytes) -> dict:
    length = struct.unpack("<I", glb[12:16])[0]
    return json.loads(glb[20 : 20 + length])


def _spec(**extra) -> dict:
    spec = {
        "id": "TEST",
        "source": {"px_per_m": 100, "origin_px": [0, 0]},
        "wall_height_m": 3.0,
        "walls": [
            {"name": "N", "a": [0, 0], "b": [600, 0], "t": 0.3},
            {"name": "S", "a": [0, 400], "b": [600, 400], "t": 0.3},
            {"name": "W", "a": [0, 0], "b": [0, 400], "t": 0.3},
            {"name": "E", "a": [600, 0], "b": [600, 400], "t": 0.3},
            {"name": "Vetro", "a": [300, 0], "b": [300, 400], "t": 0.1},
        ],
        "openings": [
            {"kind": "window", "orientation": "h", "at": 0, "range": [100, 200]},
            {"kind": "door", "orientation": "v", "at": 300, "range": [150, 240]},
        ],
        "rooms": [
            {"name": "A", "rects": [[0, 0, 300, 400]], "height": 3.0},
            {"name": "B", "rects": [[300, 0, 600, 400]], "height": 3.0},
        ],
    }
    spec.update(extra)
    return spec


def test_plain_spec_has_no_textures():
    doc = _doc(build_glb(Geometry(_spec())))
    assert "textures" not in doc and "images" not in doc
    assert all("TEXCOORD_0" not in mesh["primitives"][0]["attributes"] for mesh in doc["meshes"])
    assert all(material["pbrMetallicRoughness"]["metallicFactor"] == 0 for material in doc["materials"])


def test_finishes_add_textures_and_fittings():
    spec = _spec(
        finishes={"wall": "plaster_white"},
        pillars=[[280, 180, 320, 220]],
        beams=[{"a": [0, 200], "b": [600, 200]}],
        fixtures=[{"kind": "wc", "at": [15, 300], "facing": "e"}, {"kind": "radiator", "at": [150, 15], "facing": "s"}],
    )
    spec["walls"][4]["type"] = "glazed"
    spec["openings"][0]["shutters"] = True
    spec["rooms"][0].update(floor="terrazzo", cladding=[{"finish": "mosaic_white", "height": 1.2}])
    spec["rooms"][1].update(floor="stone", ceiling={"vault": {"axis": "y", "spring": 2.0}})
    geometry = Geometry(spec)
    doc = _doc(build_glb(geometry))
    names = [node["name"] for node in doc["nodes"]]
    assert len(doc["images"]) == 4  # plaster, terrazzo, mosaic, stone
    textured = {i for i, m in enumerate(doc["materials"]) if "baseColorTexture" in m["pbrMetallicRoughness"]}
    for mesh in doc["meshes"]:
        primitive = mesh["primitives"][0]
        assert ("TEXCOORD_0" in primitive["attributes"]) == (primitive["material"] in textured)
    assert "Vetro — telaio" in names and "Vetro" not in names  # the glazed partition replaces the solid wall
    assert {"Pilastri", "Travi a vista", "WC sospeso", "Radiatore", "B — volta", "A — soffitto"} <= set(names)
    assert any(name.endswith("scuretti") for name in names)
    layers = {node["name"]: node["extras"].get("layer") for node in doc["nodes"]}
    assert layers["B — volta"] == "ceiling" and layers["WC sospeso"] == "fixtures"
    # Pillars count as wall: room A loses their share of floor.
    assert geometry.rooms[0]["area"] < Geometry(_spec()).rooms[0]["area"]
    assert 'class="glaze"' in build_svg(geometry)


def test_external_stairs_and_window_heights():
    spec = _spec(finishes={"ceilings": False})
    spec["openings"][0].update(sill=2.05, head=2.8)
    spec["rooms"][0]["ceiling"] = {"vault": {"axis": "x", "rise": 0.3, "profile": [[0, 1.6], [300, 2.4]]}}
    spec["external_stairs"] = {
        "flights": [
            {"name": "Rampa", "rect": [300, -100, 500, -10], "from": 0, "to": 1.5, "risers": 9, "up": "w"},
            {"name": "Ripiano", "rect": [0, 10, 300, 200], "from": 2.5, "to": 2.5, "base": 2.0},
        ],
        "parapets": [{"along": "x", "at": -105, "points": [[300, 2.4], [500, 0.9]]}],
        "piers": [{"rect": [490, -110, 510, -90], "top": 1.0}],
        "railings": [{"a": [0, 5], "b": [300, 5], "z": 2.5}],
        "arches": [{"range": [0, 300], "at": 0, "top": 3.0, "opening": [50, 250], "spring": 2.0, "crown": 2.4}],
        "facade_linings": [{"wall": "N", "to": 3.0}],
        "hedges": [{"rect": [0, -200, 200, -150]}],
    }
    geometry = Geometry(spec)
    assert geometry.openings[0]["heights"] == (2.05, 2.8)
    doc = _doc(build_glb(geometry))
    nodes = {node["name"]: node for node in doc["nodes"]}
    assert {
        "Rampa — muratura",
        "Rampa — pedate",
        "Ripiano — muratura",
        "Parapetto",
        "Pilastrini",
        "Vasi in pietra",
        "Ringhiera",
        "Arco",
        "Siepe",
        "A — volta rampante",
    } <= set(nodes)
    assert nodes["Siepe"]["extras"]["layer"] == "site"
    # The window piece of the north wall leaves the void between 2.05 and 2.8 m.
    pieces = geometry.wall_pieces(geometry.walls[0])
    assert any(bottom == 0.0 and top == 2.05 for _s, _e, bottom, top in pieces)
    assert any(bottom == 2.8 for _s, _e, bottom, _t in pieces)
