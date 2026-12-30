#!/usr/bin/env python3
"""Extract inventory and combat ability icons from the user's own 1.12.1 MPQs.

    scripts/server item-icons
    # or: uv run --with mpyq --with pillow python scripts/extract-item-icons.py DATA_DIR OUT_DIR

DATA_DIR holds the client's MPQ archives (scripts/server extract copies them to
$WOWSWARM_DATA_DIR/mangosd/client-data/Data). OUT_DIR must be private storage
outside the repository (REQUIREMENTS.md R24): this art is client data.

ItemDisplayInfo.dbc maps each item display ID to one 64x64 BLP icon. Only the
stock 1.12.1 archives are read; custom patch-N.MPQ files are ignored. Archives
are opened read-only. The output is one WebP per unique icon plus manifest.json
for item display IDs and abilities.json for unambiguous ranked spell names.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import struct
import sys
import tempfile
from pathlib import Path

import mpyq
from PIL import Image

ARCHIVES = ("patch.MPQ", "interface.MPQ", "dbc.MPQ")
ICON_PREFIX = "Interface\\Icons\\"
DBC_PATH = "DBFilesClient\\ItemDisplayInfo.dbc"
DBC_COLUMNS = 23
MAX_DIMENSION = 256

RGB565 = [
    (
        ((value >> 11) & 31) * 255 // 31,
        ((value >> 5) & 63) * 255 // 63,
        (value & 31) * 255 // 31,
    )
    for value in range(65536)
]


class Archives:
    def __init__(self, data_dir: Path):
        self.archives = [
            mpyq.MPQArchive(str(data_dir / name), listfile=False)
            for name in ARCHIVES
            if (data_dir / name).is_file()
        ]
        if not self.archives:
            raise SystemExit(f"No stock MPQ archives in {data_dir}")

    def read(self, name: str) -> bytes | None:
        for archive in self.archives:
            data = archive.read_file(name)
            if data is not None:
                return data
        return None


def dbc_rows(data: bytes, table: str, fields: int):
    magic, count, columns, record_size, string_size = struct.unpack_from("<4s4I", data)
    if magic != b"WDBC" or columns != fields or record_size != fields * 4:
        raise SystemExit(f"unexpected {table} layout, expected 1.12.1 (build 5875)")
    start = 20 + count * record_size
    if start + string_size != len(data):
        raise SystemExit(f"truncated {table}")
    cache: dict[int, str] = {}

    def text(offset: int) -> str:
        if not offset or offset >= string_size:
            return ""
        if offset not in cache:
            end = data.find(b"\0", start + offset, start + string_size)
            if end < 0:
                return ""
            cache[offset] = data[start + offset : end].decode("utf-8", errors="replace")
        return cache[offset]

    for row in struct.iter_unpack(f"<{fields}I", memoryview(data)[20:start]):
        yield row, text


def display_icons(data: bytes) -> list[tuple[int, str]]:
    rows = []
    for row, text in dbc_rows(data, "ItemDisplayInfo.dbc", DBC_COLUMNS):
        icon = text(row[5]) or text(row[6])
        if icon.lower().endswith((".tga", ".blp")):
            icon = icon[:-4]
        if row[0] and icon:
            rows.append((row[0], icon))
    return rows


def ability_icons(spells: bytes, icons: bytes, skills: bytes) -> dict[str, str]:
    """Match AbilityPolicy's exact display labels, including rank, from build 5875."""
    # Triggered effects and training records can share a player's exact spell label.
    learnable = {row[2] for row, _ in dbc_rows(skills, "SkillLineAbility.dbc", 15)}
    paths = {row[0]: text(row[1]) for row, text in dbc_rows(icons, "SpellIcon.dbc", 2)}
    choices: dict[str, set[str]] = {}
    for row, text in dbc_rows(spells, "Spell.dbc", 173):
        if row[0] not in learnable:
            continue
        name = text(row[120])
        if not name:
            continue
        label = f"{name} {text(row[129])}".strip()
        path = paths.get(row[117], "")
        icon = path.split("\\")[-1] if path.lower().startswith(ICON_PREFIX.lower()) else ""
        choices.setdefault(label, set()).add(icon.lower().removesuffix(".blp"))
    # The client supplies a sword for basic attacks. Spell 6603 itself has a placeholder.
    result = {"autoattack": "INV_Sword_04"}
    for label, candidates in choices.items():
        if len(candidates) == 1 and (icon := next(iter(candidates))) not in ("", "temp"):
            result[label] = icon
    return result


def _color_palette(
    first: int, second: int, *, four_color: bool
) -> tuple[list[tuple[int, int, int]], bool]:
    a, b = RGB565[first], RGB565[second]
    if four_color or first > second:
        return [
            a,
            b,
            tuple((2 * x + y) // 3 for x, y in zip(a, b, strict=True)),
            tuple((x + 2 * y) // 3 for x, y in zip(a, b, strict=True)),
        ], False
    return [a, b, tuple((x + y) // 2 for x, y in zip(a, b, strict=True)), (0, 0, 0)], True


def _decode_dxt1(data: bytes, width: int, height: int, *, alpha: bool) -> Image.Image:
    output = bytearray(width * height * 4)
    offset = 0
    for block_y in range(0, height, 4):
        for block_x in range(0, width, 4):
            first, second, indices = struct.unpack_from("<HHI", data, offset)
            offset += 8
            colors, transparent = _color_palette(first, second, four_color=not alpha)
            alphas = [255, 255, 255, 0 if transparent else 255]
            for pixel in range(16):
                x = block_x + (pixel & 3)
                y = block_y + (pixel >> 2)
                if x < width and y < height:
                    code = (indices >> (pixel * 2)) & 3
                    target = (y * width + x) * 4
                    output[target : target + 4] = bytes((*colors[code], alphas[code]))
    return Image.frombytes("RGBA", (width, height), bytes(output))


def _decode_dxt3(data: bytes, width: int, height: int) -> Image.Image:
    output = bytearray(width * height * 4)
    offset = 0
    for block_y in range(0, height, 4):
        for block_x in range(0, width, 4):
            alpha_bytes = data[offset : offset + 8]
            first, second, indices = struct.unpack_from("<HHI", data, offset + 8)
            offset += 16
            colors, _ = _color_palette(first, second, four_color=True)
            for pixel in range(16):
                x = block_x + (pixel & 3)
                y = block_y + (pixel >> 2)
                if x < width and y < height:
                    code = (indices >> (pixel * 2)) & 3
                    alpha = ((alpha_bytes[pixel >> 1] >> ((pixel & 1) * 4)) & 15) * 17
                    target = (y * width + x) * 4
                    output[target : target + 4] = bytes((*colors[code], alpha))
    return Image.frombytes("RGBA", (width, height), bytes(output))


def _decode_dxt5(data: bytes, width: int, height: int) -> Image.Image:
    output = bytearray(width * height * 4)
    offset = 0
    for block_y in range(0, height, 4):
        for block_x in range(0, width, 4):
            alpha0, alpha1 = data[offset], data[offset + 1]
            alpha_bits = int.from_bytes(data[offset + 2 : offset + 8], "little")
            first, second, indices = struct.unpack_from("<HHI", data, offset + 8)
            offset += 16
            if alpha0 > alpha1:
                alphas = [alpha0, alpha1] + [
                    ((7 - index) * alpha0 + index * alpha1) // 7 for index in range(1, 7)
                ]
            else:
                alphas = (
                    [alpha0, alpha1]
                    + [((5 - index) * alpha0 + index * alpha1) // 5 for index in range(1, 5)]
                    + [0, 255]
                )
            colors, _ = _color_palette(first, second, four_color=True)
            for pixel in range(16):
                x = block_x + (pixel & 3)
                y = block_y + (pixel >> 2)
                if x < width and y < height:
                    color_code = (indices >> (pixel * 2)) & 3
                    alpha_code = (alpha_bits >> (pixel * 3)) & 7
                    target = (y * width + x) * 4
                    output[target : target + 4] = bytes((*colors[color_code], alphas[alpha_code]))
    return Image.frombytes("RGBA", (width, height), bytes(output))


def _decode_palette_mip(
    palette: bytes, mip: bytes, width: int, height: int, alpha_depth: int
) -> Image.Image:
    pixels = width * height
    if len(mip) < pixels:
        raise ValueError("truncated BLP2 palette mip")
    indices = mip[:pixels]
    if alpha_depth == 8:
        if len(mip) < pixels * 2:
            raise ValueError("truncated BLP2 alpha")
        alpha = mip[pixels : pixels * 2]
    elif alpha_depth == 0:
        alpha = bytes([255]) * pixels
    else:
        raise ValueError(f"unsupported BLP2 palette alpha depth {alpha_depth}")
    output = bytearray(pixels * 4)
    for index, palette_index in enumerate(indices):
        blue, green, red, _ = palette[palette_index * 4 : palette_index * 4 + 4]
        target = index * 4
        output[target : target + 4] = bytes((red, green, blue, alpha[index]))
    return Image.frombytes("RGBA", (width, height), bytes(output))


def decode_blp(data: bytes) -> Image.Image:
    if data[:4] != b"BLP2" or len(data) < 1172:
        raise ValueError("expected a BLP2 icon")
    version, encoding, alpha_depth, alpha_type, _, width, height = struct.unpack_from(
        "<IBBBBII", data, 4
    )
    if version != 1 or not 0 < width <= MAX_DIMENSION or not 0 < height <= MAX_DIMENSION:
        raise ValueError("unsupported BLP2 header")
    mip_offset = struct.unpack_from("<I", data, 20)[0]
    mip_size = struct.unpack_from("<I", data, 84)[0]
    if mip_offset + mip_size > len(data):
        raise ValueError("truncated BLP2 mip")
    mip = data[mip_offset : mip_offset + mip_size]
    if encoding == 1:
        return _decode_palette_mip(data[148:1172], mip, width, height, alpha_depth)
    if encoding != 2:
        raise ValueError(f"unsupported BLP2 encoding {encoding}")
    blocks = ((width + 3) // 4) * ((height + 3) // 4)
    if alpha_depth == 0 or (alpha_depth == 1 and alpha_type == 0):
        if len(mip) < blocks * 8:
            raise ValueError("truncated BLP2 DXT1 data")
        return _decode_dxt1(mip, width, height, alpha=alpha_depth != 0)
    if alpha_depth == 8 and alpha_type in (0, 1):
        if len(mip) < blocks * 16:
            raise ValueError("truncated BLP2 DXT3 data")
        return _decode_dxt3(mip, width, height)
    if alpha_depth == 8 and alpha_type == 7:
        if len(mip) < blocks * 16:
            raise ValueError("truncated BLP2 DXT5 data")
        return _decode_dxt5(mip, width, height)
    raise ValueError(f"unsupported BLP2 DXT parameters {alpha_depth}/{alpha_type}")


def icon_filename(icon: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", icon).strip(".") or "icon"
    if len(safe) > 72:
        digest = hashlib.sha1(icon.encode()).hexdigest()[:10]
        safe = f"{safe[:61]}_{digest}"
    return f"{safe}.webp"


def write_atomic(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as file:
        file.write(data)
    os.chmod(file.name, 0o644)
    os.replace(file.name, path)


def main(data_dir: Path, out_dir: Path) -> None:
    archives = Archives(data_dir)
    display_dbc = archives.read(DBC_PATH)
    if display_dbc is None:
        raise SystemExit("ItemDisplayInfo.dbc missing from the stock archives")
    out_dir.mkdir(parents=True, exist_ok=True)
    icon_files: dict[str, str | None] = {}
    written = 0
    invalid = 0

    def extract(icon: str) -> str | None:
        nonlocal written, invalid
        if icon not in icon_files:
            data = archives.read(f"{ICON_PREFIX}{icon}.blp")
            if data is None:
                icon_files[icon] = None
            else:
                try:
                    image = decode_blp(data)
                except ValueError:
                    icon_files[icon] = None
                    invalid += 1
                else:
                    filename = icon_filename(icon)
                    buffer = io.BytesIO()
                    image.save(buffer, "WEBP", quality=90, method=6)
                    payload = buffer.getvalue()
                    write_atomic(out_dir / filename, payload)
                    icon_files[icon] = filename
                    written += 1
        return icon_files[icon]

    def manifest(name, entries):
        files = {str(key): file for key, icon in entries if (file := extract(icon))}
        write_atomic(
            out_dir / name, json.dumps(files, separators=(",", ":"), sort_keys=True).encode()
        )
        print(f"{name}: {len(files)} entries")

    manifest("manifest.json", display_icons(display_dbc))
    spells = archives.read(r"DBFilesClient\Spell.dbc")
    icons = archives.read(r"DBFilesClient\SpellIcon.dbc")
    skills = archives.read(r"DBFilesClient\SkillLineAbility.dbc")
    if spells and icons and skills:
        manifest("abilities.json", ability_icons(spells, icons, skills).items())
    missing = sum(value is None for value in icon_files.values())
    print(f"Wrote {written} icons to {out_dir} ({missing} missing, {invalid} unsupported)")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(Path(sys.argv[1]), Path(sys.argv[2]))
