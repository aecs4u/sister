"""Prepare a private, request-scoped bundle for property visualisation."""

import io
import json
from pathlib import Path
from zipfile import ZipFile

from starlette.datastructures import FormData, UploadFile


def _engine_inputs(form: FormData) -> dict:
    """Describe the requested scene and walkthrough for downstream authoring."""
    def option(key, *choices):
        value = form.get(key, choices[0])
        if value not in choices:
            raise ValueError(f"Opzione non valida ({key}).")
        return value

    def number(key, default, minimum, maximum):
        try:
            value = type(default)(form.get(key, default))
        except (ValueError, TypeError):
            raise ValueError(f"Valore numerico non valido ({key}).") from None
        if not minimum <= value <= maximum:
            raise ValueError(f"Valore fuori intervallo ({key}).")
        return value

    width, height = map(int, option("resolution", "1920x1080", "3840x2160").split("x"))
    eye_height = number("eye_height_m", 1.65, 0.5, 2.5)
    blender = {
        "units": "m",
        "wall_thickness_m": number("wall_thickness_m", 0.15, 0.01, 2),
        "furnishing": option("furnishing", "reference", "empty", "staged"),
        "lighting": option("lighting", "daylight", "warm", "evening"),
        "materials_and_views": str(form.get("materials", ""))[:2000],
        "camera": {"lens_mm": number("lens_mm", 26, 10, 200), "height_m": eye_height},
        "render": {
            "engine": option("renderer", "CYCLES", "EEVEE"),
            "resolution_x": width, "resolution_y": height,
            "samples": number("samples", 128, 1, 4096),
            "tour_seconds": number("tour_seconds", 30, 0, 600), "fps": 30,
        },
        "export": {"format": "FBX", "evaluated_geometry": True, "scene_metadata": "JSON"},
    }
    unreal = {
        "engine": "Unreal Engine 5",
        "units": "cm",
        "platform": option("platform", "Windows", "Mac", "Linux"),
        "quality": option("quality", "High", "Medium", "Epic"),
        "global_illumination": option("gi", "Lumen", "Baked"),
        "player": {
            "mode": "first_person",
            "controls": option("controls", "keyboard_mouse", "gamepad"),
            "spawn_description": str(form.get("spawn", ""))[:250],
            "eye_height_cm": round(eye_height * 100, 2),
            "speed_cm_s": round(number("speed_m_s", 1.4, 0.1, 5) * 100, 2),
        },
        "collision": {"architecture": True, "furniture": form.get("collision") == "on"},
        "interactions": [key for key in ("doors", "lights") if form.get(key) == "on"],
    }
    return {"blender.json": blender, "unreal_engine_5.json": unreal}


async def build_input_archive(
    form: FormData, source_type: str, suffix: str, data: bytes, limit: int, **details
) -> bytes:
    source = source_type + suffix
    manifest = {
        "source": source, **details,
        "brief": str(form.get("brief", ""))[:4000],
        "cadastral_reference": {
            "province": str(form.get("cadastral_province", ""))[:80],
            "municipality": str(form.get("cadastral_municipality", ""))[:120],
            "type": str(form.get("cadastral_type", "")),
            "parcels": str(form.get("cadastral_parcels", ""))[:2000],
        },
        "photos": [], "cadastral_documents": [],
    }
    remaining = limit - len(data)

    async def read_file(upload: UploadFile) -> bytes:
        nonlocal remaining
        content = await upload.read(remaining + 1)
        remaining -= len(content)
        if remaining < 0:
            raise ValueError("Il materiale supera il limite complessivo di 30 MB.")
        if not content:
            raise ValueError("Uno dei file selezionati è vuoto.")
        return content

    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        archive.writestr(source, data)
        configs = _engine_inputs(form)
        manifest["engine_inputs"] = list(configs)
        for filename, settings in configs.items():
            archive.writestr(filename, json.dumps(settings, ensure_ascii=False, indent=2))
        if source_type == "floor_plan":
            for key in ("calibration", "rooms"):
                upload = form.get(key + "_file")
                if isinstance(upload, UploadFile) and upload.filename:
                    content = await read_file(upload)
                    json.loads(content.decode("utf-8-sig"))
                    archive.writestr(key + ".json", content)
            if form.get("comparison"):
                # The browser supplies the previous result. It is for reference only.
                manifest["user_supplied_comparison"] = json.loads(str(form["comparison"]))
        documents = form.getlist("cadastral_documents")
        if len(documents) > 10:
            raise ValueError("Seleziona al massimo 10 documenti catastali.")
        for i, document in enumerate(documents):
            if not isinstance(document, UploadFile) or not document.filename:
                continue
            if Path(document.filename).suffix.casefold() != ".p7m":
                raise ValueError("I documenti catastali devono essere file .p7m.")
            name = f"cadastral_documents/{i + 1:02d}.p7m"
            archive.writestr(name, await read_file(document))
            manifest["cadastral_documents"].append(name)
        labels = form.getlist("room")
        photos = form.getlist("photos")
        if len(photos) > 20:
            raise ValueError("Seleziona al massimo 20 fotografie.")
        for i, photo in enumerate(photos):
            if not isinstance(photo, UploadFile) or not photo.filename:
                continue
            ext = Path(photo.filename).suffix.lower()
            if ext not in {".jpg", ".jpeg", ".png"}:
                raise ValueError("Per le fotografie usa il formato JPG o PNG.")
            name = f"photos/{i + 1:02d}{ext}"
            archive.writestr(name, await read_file(photo))
            manifest["photos"].append({"file": name, "room": str(labels[i])[:120] if i < len(labels) else ""})
        archive.writestr("project.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()
