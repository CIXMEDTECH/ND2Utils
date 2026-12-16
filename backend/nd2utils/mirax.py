"""MIRAX bundles use a fixed internal basename independent of the workspace name."""
from __future__ import annotations

import configparser
import re
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import openslide
from PIL import Image
from pydantic import BaseModel, Field


class Member(BaseModel):
    name: str
    size: int = Field(ge=0)


def manifest(name: str, members: list[Member], size: int) -> list[dict]:
    """The first part is the marker. All remaining parts are direct children of its sibling."""
    if not members or members[0].name != name or name[:-5].strip(". ") == "":
        raise ValueError("Missing MRXS marker")
    if sum(m.size for m in members) != size:
        raise ValueError("Invalid MRXS size")
    names = set()
    parts = [{"path": "slide.mrxs", "size": members[0].size}]
    for m in members[1:]:
        if not re.fullmatch(r"[\w-][\w .-]*\.(?:dat|ini)", m.name, re.I) or m.name.casefold() in names:
            raise ValueError("Invalid or duplicate MRXS member")
        names.add(m.name.casefold())
        filename = "Slidedat.ini" if m.name.lower() == "slidedat.ini" else m.name
        if filename == "Slidedat.ini" and m.size > 16 * 1024 * 1024:
            raise ValueError("MRXS metadata too large")
        parts.append({"path": f"slide/{filename}", "size": m.size})
    if "slidedat.ini" not in names:
        raise ValueError("Missing Slidedat.ini")
    return parts


def validate(root: Path, parts: list[dict]) -> None:
    for part in parts:
        path = root / part["path"]
        if not path.is_file() or path.stat().st_size != part["size"]:
            raise ValueError(f"Incomplete MRXS upload: {path.name}")
    # Only allow local filenames in the index and data references passed to OpenSlide.
    ini = configparser.ConfigParser(interpolation=None, delimiters=("=",), strict=False)
    try:
        ini.read_string((root / "slide/Slidedat.ini").read_text(encoding="utf-8-sig", errors="replace"))
        data = ini["DATAFILE"]
        count = int(data["FILE_COUNT"])
        if not 0 < count <= len(parts) - 2:
            raise ValueError("Incomplete MRXS data files")
        refs = [ini["HIERARCHICAL"]["INDEXFILE"], *(data[f"FILE_{i}"] for i in range(count))]
    except (configparser.Error, KeyError, ValueError) as exc:
        raise ValueError("Invalid or incomplete Slidedat.ini / data files") from exc
    available = {p.name for p in (root / "slide").iterdir()}
    for ref in refs:
        if ref not in available:
            raise ValueError(f"Missing MRXS file: {ref}")


def write_original(archive: ZipFile, marker: Path, name: Path) -> None:
    archive.write(marker, name)
    for child in sorted(marker.with_suffix("").iterdir()):
        archive.write(child, name.with_suffix("") / child.name)


def pack(dest: Path, marker: Path, name: str) -> None:
    with ZipFile(dest, "w") as archive:
        write_original(archive, marker, Path(name))


class Reader:
    def __init__(self, path: Path):
        self.handle = openslide.OpenSlide(path)
        self.last = None

    def close(self):
        self.last = None
        self.handle.close()

    def rgb(self, level: int, x: int, y: int, w: int, h: int) -> np.ndarray:
        """A region decoded once, all three colours (rows, cols, 3)."""
        scale = self.handle.level_downsamples[level]
        rgba = self.handle.read_region((round(x * scale), round(y * scale)), level, (w, h))
        bg = self.handle.properties.get(openslide.PROPERTY_NAME_BACKGROUND_COLOR, "ffffff")
        image = Image.new("RGB", (w, h), "#" + bg)
        image.paste(rgba, mask=rgba.getchannel("A"))
        return np.asarray(image)

    def region(self, level: int, channel: int, x: int, y: int, w: int, h: int) -> np.ndarray:
        # The viewer requests channels separately. Decode each RGB tile just once.
        key = (level, x, y, w, h)
        if self.last is not None and self.last[0] == key:
            return self.last[1][:, :, channel]
        rgb = self.rgb(level, x, y, w, h)
        if w * h <= 2048**2:
            self.last = (key, rgb)
        return rgb[:, :, channel]
