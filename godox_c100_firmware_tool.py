#!/usr/bin/env python3
"""Unpack, inspect, verify, and rebuild Godox C100 firmware images.

The tool is deliberately conservative: it preserves the original firmware image
and only replaces resources inside their existing fixed-size slots. It never
moves partitions or rewrites the resource directory.

Tested with gp_cardvr_upgrade.bin, SHA-256:
769733179a81f943c300c4e1a49cec95ff9d2c793618fe037fc8575e95279b64
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


SECTOR_SIZE = 0x200
EXPECTED_RESOURCE_BASE = 0x170000
EXPECTED_UPGRADE_NAME = "gp_cardvr_upgrade.bin"
MANIFEST_NAME = "manifest.json"
BASE_IMAGE_NAME = "base_firmware.bin"

# Dimensions confirmed from decompressed RGB565 byte counts and visual/layout
# inspection. Unknown GPZP assets are still extracted as editable .rgb565 files.
KNOWN_RGB565_DIMENSIONS: dict[str, tuple[int, int]] = {
    "BACKGROUNDGPZP": (320, 240),
    "DAY_SELECTBARGPZP": (32, 32),
    "INSERTSDCGPZP": (192, 162),
    "SELECTBAR_LONGGPZP": (320, 37),
    "SELECTBAR_MIDDGPZP": (192, 36),
    "SELECTBOX_SUBGPZP": (320, 128),
    "TFT_WIFI_SYMGPZP": (320, 240),
    "YEAR_SELECTBARGPZP": (64, 32),
}


class FirmwareError(RuntimeError):
    pass


@dataclass(frozen=True)
class ResourceEntry:
    index: int
    name: str
    sector: int
    offset: int
    slot_size: int
    sentinel: bool


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_u16le(data: bytes, offset: int) -> int:
    return struct.unpack_from("<H", data, offset)[0]


def read_u32le(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("._")
    return cleaned or "unnamed"


def looks_like_resource_directory(image: bytes, base: int) -> bool:
    if base < 0 or base + 24 > len(image) or image[base : base + 2] != b"GP":
        return False
    count = read_u16le(image, base + 2)
    if not 2 <= count <= 128 or base + 24 + count * 24 > len(image):
        return False
    sectors: list[int] = []
    minimum_first_sector = (24 + count * 24 + SECTOR_SIZE - 1) // SECTOR_SIZE
    for index in range(count):
        record = base + 24 + index * 24
        raw_name = image[record : record + 20].split(b"\x00", 1)[0]
        if not raw_name or any(byte < 0x20 or byte > 0x7E for byte in raw_name):
            return False
        sector = read_u32le(image, record + 20)
        sectors.append(sector)
    if sectors != sorted(sectors) or sectors[0] < minimum_first_sector:
        return False
    return base + sectors[-1] * SECTOR_SIZE == len(image)


def find_resource_base(image: bytes) -> int:
    if looks_like_resource_directory(image, EXPECTED_RESOURCE_BASE):
        return EXPECTED_RESOURCE_BASE
    candidates = [
        offset
        for offset in range(0, len(image) - 24, SECTOR_SIZE)
        if looks_like_resource_directory(image, offset)
    ]
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise FirmwareError("GP resource table not found")
    rendered = ", ".join(f"0x{x:X}" for x in candidates)
    raise FirmwareError(f"multiple possible resource tables found: {rendered}")


def parse_entries(image: bytes, base: int) -> list[ResourceEntry]:
    count = read_u16le(image, base + 2)
    records: list[tuple[str, int]] = []
    for index in range(count):
        record = base + 24 + index * 24
        raw_name = image[record : record + 20].split(b"\x00", 1)[0]
        name = raw_name.decode("ascii", errors="strict")
        records.append((name, read_u32le(image, record + 20)))

    entries: list[ResourceEntry] = []
    for index, (name, sector) in enumerate(records):
        offset = base + sector * SECTOR_SIZE
        next_offset = (
            base + records[index + 1][1] * SECTOR_SIZE
            if index + 1 < len(records)
            else len(image)
        )
        if next_offset < offset or next_offset > len(image):
            raise FirmwareError(f"invalid resource slot for {name}")
        entries.append(
            ResourceEntry(
                index=index,
                name=name,
                sector=sector,
                offset=offset,
                slot_size=next_offset - offset,
                sentinel=(index == len(records) - 1 and next_offset == offset),
            )
        )
    return entries


def inflate_gpus_resource(slot: bytes, name: str) -> tuple[bytes, int]:
    if not slot.startswith(b"GPZP"):
        raise FirmwareError(f"{name}: GPZP signature is missing")
    decoder = zlib.decompressobj(wbits=-15)
    try:
        raw = decoder.decompress(slot[4:]) + decoder.flush()
    except zlib.error as exc:
        raise FirmwareError(f"{name}: invalid raw DEFLATE stream: {exc}") from exc
    if not decoder.eof:
        raise FirmwareError(f"{name}: raw DEFLATE stream is incomplete")
    consumed = len(slot[4:]) - len(decoder.unused_data)
    trailer_offset = 4 + consumed
    if trailer_offset + 8 > len(slot):
        raise FirmwareError(f"{name}: CRC32/size trailer is missing")
    expected_crc, expected_size = struct.unpack_from("<II", slot, trailer_offset)
    actual_crc = zlib.crc32(raw) & 0xFFFFFFFF
    if expected_crc != actual_crc:
        raise FirmwareError(
            f"{name}: GPZP CRC32 mismatch: {expected_crc:08x} != {actual_crc:08x}"
        )
    if expected_size != len(raw):
        raise FirmwareError(
            f"{name}: GPZP trailer size is {expected_size}, decoded size is {len(raw)}"
        )
    return raw, trailer_offset + 8


def deflate_gpus_resource(raw: bytes) -> bytes:
    encoder = zlib.compressobj(
        level=9,
        method=zlib.DEFLATED,
        wbits=-15,
        memLevel=8,
        strategy=zlib.Z_FIXED,
    )
    stream = encoder.compress(raw) + encoder.flush()
    trailer = struct.pack("<II", zlib.crc32(raw) & 0xFFFFFFFF, len(raw))
    return b"GPZP" + stream + trailer


def detect_type_and_size(slot: bytes, name: str) -> tuple[str, int, bytes | None]:
    if slot.startswith(b"GPZP"):
        raw, stored_size = inflate_gpus_resource(slot, name)
        return "gpzp-rgb565", stored_size, raw
    if slot.startswith(b"RIFF") and len(slot) >= 12 and slot[8:12] == b"WAVE":
        declared = read_u32le(slot, 4) + 8
        if declared > len(slot):
            raise FirmwareError(f"{name}: RIFF size exceeds its slot")
        return "wav", declared, None
    if slot.startswith(b"\xFF\xD8"):
        eoi = slot.rfind(b"\xFF\xD9")
        if eoi < 0:
            raise FirmwareError(f"{name}: JPEG end marker not found")
        return "jpeg", eoi + 2, None
    stripped = slot.rstrip(b"\xFF\x00")
    if stripped.lstrip().startswith(b"<?xml") or stripped.lstrip().startswith(b"<"):
        return "xml", len(stripped), None
    return "binary", len(slot), None


def extension_for(kind: str) -> str:
    return {
        "gpzp-rgb565": ".rgb565",
        "wav": ".wav",
        "jpeg": ".jpg",
        "xml": ".xml",
        "binary": ".bin",
    }[kind]


def require_pillow() -> Any:
    try:
        from PIL import Image
    except ImportError as exc:
        raise FirmwareError(
            "PNG support requires Pillow; install it with 'python -m pip install Pillow'"
        ) from exc
    return Image


def rgb565_to_png(raw: bytes, width: int, height: int, output: Path) -> None:
    if len(raw) != width * height * 2:
        raise FirmwareError(
            f"RGB565: expected {width * height * 2} bytes, got {len(raw)}"
        )
    Image = require_pillow()
    rgb = bytearray(width * height * 3)
    for pixel_index in range(width * height):
        value = raw[pixel_index * 2] | (raw[pixel_index * 2 + 1] << 8)
        r5, g6, b5 = (value >> 11) & 0x1F, (value >> 5) & 0x3F, value & 0x1F
        out = pixel_index * 3
        rgb[out] = (r5 << 3) | (r5 >> 2)
        rgb[out + 1] = (g6 << 2) | (g6 >> 4)
        rgb[out + 2] = (b5 << 3) | (b5 >> 2)
    image = Image.frombytes("RGB", (width, height), bytes(rgb))
    image.save(output, format="PNG", optimize=False)


def png_to_rgb565(path: Path, width: int, height: int) -> bytes:
    Image = require_pillow()
    with Image.open(path) as image:
        image.load()
        if image.size != (width, height):
            raise FirmwareError(
                f"{path.name}: expected dimensions {width}x{height}, got "
                f"{image.width}x{image.height}"
            )
        rgb = image.convert("RGB").tobytes()
    raw = bytearray(width * height * 2)
    for pixel_index in range(width * height):
        src = pixel_index * 3
        value = (
            ((rgb[src] >> 3) << 11)
            | ((rgb[src + 1] >> 2) << 5)
            | (rgb[src + 2] >> 3)
        )
        struct.pack_into("<H", raw, pixel_index * 2, value)
    return bytes(raw)


def load_image(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise FirmwareError(f"failed to read {path}: {exc}") from exc


def validate_firmware(image: bytes, verbose: bool = False) -> tuple[int, list[ResourceEntry]]:
    errors: list[str] = []
    warnings: list[str] = []
    if len(image) % 0x100 != 0:
        errors.append("image size is not aligned to a 0x100-byte SPI page")
    if image[:10] != b"PGpssiipps":
        errors.append("PGpssiipps boot signature is missing at offset 0")
    if len(image) < 0x10200:
        errors.append("image is too short")
    else:
        if image[0x10000:0x10002] != b"GP":
            errors.append("GP signature is missing from the application header at 0x10000")
        if b"GPCODEROM" not in image[0x10000:0x10200]:
            errors.append("GPCODEROM signature is missing from the application header")
    if errors:
        raise FirmwareError("; ".join(errors))

    base = find_resource_base(image)
    entries = parse_entries(image, base)
    for entry in entries:
        if entry.sentinel:
            continue
        slot = image[entry.offset : entry.offset + entry.slot_size]
        try:
            kind, stored_size, raw = detect_type_and_size(slot, entry.name)
        except FirmwareError as exc:
            errors.append(str(exc))
            continue
        padding = slot[stored_size:]
        if kind != "binary" and padding and any(byte != 0xFF for byte in padding):
            warnings.append(f"{entry.name}: data padding contains bytes other than FF")
        if raw is not None:
            dimensions = KNOWN_RGB565_DIMENSIONS.get(entry.name)
            if dimensions and len(raw) != dimensions[0] * dimensions[1] * 2:
                errors.append(
                    f"{entry.name}: RGB565 size {len(raw)} does not match "
                    f"{dimensions[0]}x{dimensions[1]}"
                )
        if verbose:
            details = f"raw={len(raw)}" if raw is not None else f"data={stored_size}"
            print(
                f"[{entry.index:02d}] {entry.name:<20} "
                f"off=0x{entry.offset:06X} slot={entry.slot_size:6d} "
                f"{kind:<12} {details}"
            )
    if entries[-1].offset != len(image) or not entries[-1].sentinel:
        errors.append("the last directory entry is not an EOF sentinel")
    if errors:
        raise FirmwareError("; ".join(errors))
    for warning in warnings:
        print(f"WARNING: {warning}", file=sys.stderr)
    return base, entries


def refuse_existing(path: Path, force: bool) -> None:
    if path.exists() and not force:
        raise FirmwareError(f"{path} already exists; use --force to overwrite it")


def atomic_write(path: Path, data: bytes, force: bool) -> None:
    refuse_existing(path, force)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def command_info(args: argparse.Namespace) -> None:
    path = Path(args.firmware)
    image = load_image(path)
    base, entries = validate_firmware(image, verbose=True)
    print()
    print(f"File:       {path}")
    print(f"Size:       {len(image)} bytes (0x{len(image):X})")
    print(f"SHA-256:    {sha256_bytes(image)}")
    print(f"Resources:  0x{base:X}, entries: {len(entries)}")


def command_verify(args: argparse.Namespace) -> None:
    path = Path(args.firmware)
    image = load_image(path)
    base, entries = validate_firmware(image, verbose=args.verbose)
    print(
        f"OK: {path} - {len(image)} bytes, SHA-256 {sha256_bytes(image)}, "
        f"resources at 0x{base:X}, files: {len(entries) - 1}"
    )


def command_unpack(args: argparse.Namespace) -> None:
    source = Path(args.firmware).resolve()
    output = Path(args.output).resolve()
    image = load_image(source)
    base, entries = validate_firmware(image)
    refuse_existing(output, args.force)
    if output.exists() and args.force:
        if not output.is_dir():
            raise FirmwareError(f"{output} exists and is not a directory")
        shutil.rmtree(output)
    output.mkdir(parents=True)
    resources_dir = output / "resources"
    resources_dir.mkdir()
    (output / BASE_IMAGE_NAME).write_bytes(image)

    manifest_entries: list[dict[str, Any]] = []
    for entry in entries:
        item: dict[str, Any] = {
            "index": entry.index,
            "name": entry.name,
            "sector": entry.sector,
            "offset": entry.offset,
            "slot_size": entry.slot_size,
            "sentinel": entry.sentinel,
        }
        if entry.sentinel:
            manifest_entries.append(item)
            continue

        slot = image[entry.offset : entry.offset + entry.slot_size]
        kind, stored_size, raw = detect_type_and_size(slot, entry.name)
        payload = raw if raw is not None else slot[:stored_size]
        filename = f"{entry.index:02d}_{safe_name(entry.name)}{extension_for(kind)}"
        relative = Path("resources") / filename
        (output / relative).write_bytes(payload)
        item.update(
            {
                "type": kind,
                "file": relative.as_posix(),
                "file_size": len(payload),
                "file_sha256": sha256_bytes(payload),
                "stored_size": stored_size,
            }
        )

        dimensions = KNOWN_RGB565_DIMENSIONS.get(entry.name) if raw is not None else None
        if dimensions:
            item["width"], item["height"] = dimensions
            item["pixel_format"] = "RGB565 little-endian"
            if args.png:
                png_relative = relative.with_suffix(".png")
                rgb565_to_png(raw, dimensions[0], dimensions[1], output / png_relative)
                item["png_file"] = png_relative.as_posix()
                item["png_sha256"] = sha256_file(output / png_relative)
        manifest_entries.append(item)

    manifest = {
        "format": "godox-c100-resource-patch",
        "format_version": 1,
        "source_name": source.name,
        "source_size": len(image),
        "source_sha256": sha256_bytes(image),
        "base_image": BASE_IMAGE_NAME,
        "resource_base": base,
        "sector_size": SECTOR_SIZE,
        "directory_header_hex": image[base : base + 24].hex(),
        "entries": manifest_entries,
    }
    (output / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    preview_note = " and PNG previews" if args.png else ""
    print(
        f"Unpacked {len(entries) - 1} resources{preview_note} into {output}\n"
        f"To rebuild: {Path(sys.argv[0]).name} pack {output} {EXPECTED_UPGRADE_NAME}"
    )


def load_manifest(directory: Path) -> dict[str, Any]:
    path = directory / MANIFEST_NAME
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FirmwareError(f"failed to read {path}: {exc}") from exc
    if manifest.get("format") != "godox-c100-resource-patch" or manifest.get(
        "format_version"
    ) != 1:
        raise FirmwareError("unsupported manifest.json")
    return manifest


def changed_payload(directory: Path, item: dict[str, Any]) -> tuple[bytes | None, str]:
    resource_path = directory / item["file"]
    payload = load_image(resource_path)
    raw_changed = sha256_bytes(payload) != item["file_sha256"]

    png_changed = False
    png_path: Path | None = None
    if "png_file" in item:
        png_path = directory / item["png_file"]
        if not png_path.exists():
            raise FirmwareError(f"PNG file not found: {png_path}")
        png_changed = sha256_file(png_path) != item["png_sha256"]

    if raw_changed and png_changed:
        raise FirmwareError(
            f"{item['name']}: both RGB565 and PNG were modified; modify only one of them"
        )
    if png_changed:
        assert png_path is not None
        return (
            png_to_rgb565(png_path, int(item["width"]), int(item["height"])),
            "PNG",
        )
    if raw_changed:
        return payload, "resource"
    return None, "unchanged"


def command_pack(args: argparse.Namespace) -> None:
    directory = Path(args.directory).resolve()
    manifest = load_manifest(directory)
    base_path = directory / manifest["base_image"]
    base_image = load_image(base_path)
    if len(base_image) != manifest["source_size"]:
        raise FirmwareError("base_firmware.bin size does not match manifest.json")
    if sha256_bytes(base_image) != manifest["source_sha256"]:
        raise FirmwareError("base_firmware.bin SHA-256 does not match manifest.json")
    resource_base, parsed_entries = validate_firmware(base_image)
    if resource_base != manifest["resource_base"]:
        raise FirmwareError("resource table address does not match manifest.json")

    manifest_entries = manifest.get("entries", [])
    if len(manifest_entries) != len(parsed_entries):
        raise FirmwareError("manifest entry count does not match the base image")

    output_image = bytearray(base_image)
    changed: list[str] = []
    for parsed, item in zip(parsed_entries, manifest_entries):
        immutable = (item["index"], item["name"], item["sector"], item["offset"], item["slot_size"])
        actual = (parsed.index, parsed.name, parsed.sector, parsed.offset, parsed.slot_size)
        if immutable != actual:
            raise FirmwareError(f"directory entry {parsed.index} was modified in manifest.json")
        if parsed.sentinel:
            continue

        payload, source_kind = changed_payload(directory, item)
        if payload is None:
            continue
        if item["type"] == "gpzp-rgb565":
            expected_raw_size = int(item["file_size"])
            if len(payload) != expected_raw_size:
                raise FirmwareError(
                    f"{parsed.name}: RGB565 must be exactly {expected_raw_size} bytes, "
                    f"got {len(payload)}"
                )
            stored = deflate_gpus_resource(payload)
        else:
            stored = payload
            if item["type"] == "wav":
                if not stored.startswith(b"RIFF") or len(stored) < 12 or stored[8:12] != b"WAVE":
                    raise FirmwareError(f"{parsed.name}: replacement is not a WAV/RIFF file")
                declared = read_u32le(stored, 4) + 8
                if declared != len(stored):
                    raise FirmwareError(
                        f"{parsed.name}: RIFF size ({declared}) does not equal file size ({len(stored)})"
                    )
            elif item["type"] == "jpeg":
                if not stored.startswith(b"\xFF\xD8") or not stored.endswith(b"\xFF\xD9"):
                    raise FirmwareError(f"{parsed.name}: replacement is not a complete JPEG")
            elif item["type"] == "xml":
                if not stored.lstrip().startswith(b"<"):
                    raise FirmwareError(f"{parsed.name}: replacement does not look like XML")

        if len(stored) > parsed.slot_size:
            raise FirmwareError(
                f"{parsed.name}: packed data ({len(stored)} bytes) does not fit "
                f"its {parsed.slot_size}-byte slot"
            )
        start, end = parsed.offset, parsed.offset + parsed.slot_size
        output_image[start:end] = stored + b"\xFF" * (parsed.slot_size - len(stored))
        changed.append(f"{parsed.name} ({source_kind}, {len(stored)}/{parsed.slot_size} bytes)")

    rebuilt = bytes(output_image)
    validate_firmware(rebuilt)
    if len(rebuilt) != len(base_image):
        raise FirmwareError("internal error: image size changed")

    output = Path(args.output).resolve()
    atomic_write(output, rebuilt, args.force)
    if output.name.lower() != EXPECTED_UPGRADE_NAME:
        print(
            f"WARNING: rename the file to {EXPECTED_UPGRADE_NAME} before flashing",
            file=sys.stderr,
        )
    if changed:
        print("Modified resources:")
        for line in changed:
            print(f"  - {line}")
    else:
        print("No resources changed; created a byte-identical copy.")
    print(f"Done: {output}\nSHA-256: {sha256_bytes(rebuilt)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Conservative Godox C100 firmware unpacker and repacker"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    info = subparsers.add_parser("info", help="show the resource map")
    info.add_argument("firmware", help="input BIN image")
    info.set_defaults(func=command_info)

    verify = subparsers.add_parser("verify", help="validate a BIN image")
    verify.add_argument("firmware", help="BIN image to validate")
    verify.add_argument("-v", "--verbose", action="store_true", help="show resources")
    verify.set_defaults(func=command_verify)

    unpack = subparsers.add_parser("unpack", help="extract firmware resources")
    unpack.add_argument("firmware", help="input BIN image")
    unpack.add_argument("output", help="new output directory")
    unpack.add_argument(
        "--png",
        action="store_true",
        help="create editable PNG files for resources with known dimensions (requires Pillow)",
    )
    unpack.add_argument("--force", action="store_true", help="overwrite the output directory")
    unpack.set_defaults(func=command_unpack)

    pack = subparsers.add_parser("pack", help="rebuild a BIN from an unpacked directory")
    pack.add_argument("directory", help="directory containing manifest.json")
    pack.add_argument(
        "output",
        nargs="?",
        default=EXPECTED_UPGRADE_NAME,
        help=f"output BIN (default: {EXPECTED_UPGRADE_NAME})",
    )
    pack.add_argument("--force", action="store_true", help="overwrite the output BIN")
    pack.set_defaults(func=command_pack)
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except FirmwareError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("ERROR: interrupted by user", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
