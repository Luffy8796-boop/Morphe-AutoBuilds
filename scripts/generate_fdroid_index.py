"""Generate an F-Droid index-v2.json from manifest.json for ObtainX / F-Droid clients.

ObtainX natively parses F-Droid `index-v2.json` repositories, allowing users to
subscribe to a single repository URL (e.g. the GitHub/GitLab `latest` release)
and automatically track updates for all patched apps in one place.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_PLATFORMS = (
    "apkmirror",
    "uptodown",
    "apkpure",
    "aptoide",
    "github",
    "codeberg",
    "apkcombo",
    "apkfab",
)


def _find_package_id(app_name: str) -> str | None:
    """Resolve Android package ID from apps/<platform>/<app_name>.json."""
    for platform in _PLATFORMS:
        cfg_path = ROOT / "apps" / platform / f"{app_name}.json"
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                pkg = (data.get("package") or "").strip()
                if pkg:
                    return pkg
            except Exception:
                continue
    return None


def _version_to_int(version: str) -> int:
    """Derive a deterministic, monotonic positive 31-bit integer from a version string."""
    nums = [int(x) for x in re.findall(r"\d+", version or "")]
    if not nums:
        return 1
    # Pack up to 4 numeric segments (e.g. 32.19.0.300 -> 32019000300 % 2^31)
    # Keep within signed 32-bit int range required by Android / F-Droid clients.
    value = 0
    for part in nums[:4]:
        value = value * 1000 + min(part, 999)
    if value <= 0:
        return 1
    return min(value, 0x7FFFFFFE)


def _parse_added_ms(updated_at: str | None, fallback_ms: int) -> int:
    if not updated_at:
        return fallback_ms
    try:
        dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return fallback_ms


def _read_version_code(apk_path: Path) -> int | None:
    """Read android:versionCode from binary AndroidManifest.xml using stdlib only."""
    try:
        with zipfile.ZipFile(apk_path) as zf:
            data = zf.read("AndroidManifest.xml")
    except Exception:
        return None
    if len(data) < 8 or struct.unpack_from("<HHI", data) != (3, 8, len(data)):
        return None
    version_index = None
    offset = 8
    while offset + 8 <= len(data):
        kind, header, size = struct.unpack_from("<HHI", data, offset)
        if header < 8 or size < header or offset + size > len(data):
            break
        if kind == 0x0180:
            for index in range((size - header) // 4):
                if struct.unpack_from("<I", data, offset + header + index * 4)[0] == 0x0101021B:
                    version_index = index
        elif kind == 0x0102 and version_index is not None:
            if header == 16 and size >= header + 20:
                ext = offset + header
                start, width, count = struct.unpack_from("<HHH", data, ext + 8)
                if start >= 20 and width == 20 and header + start + width * count <= size:
                    for index in range(count):
                        attr = ext + start + index * width
                        ns, name, _, val_size, reserved, val_type, value = struct.unpack_from("<IIIHBBI", data, attr)
                        if name == version_index and ns != 0xFFFFFFFF and val_size == 8 and not reserved and val_type in (0x10, 0x11):
                            return value
            break
        offset += size
    return None


def _file_info(apk_path: Path) -> tuple[int | None, int | None, str | None]:
    if not apk_path.exists():
        return None, None, None
    size = apk_path.stat().st_size
    sha256 = hashlib.sha256(apk_path.read_bytes()).hexdigest()
    version_code = _read_version_code(apk_path)
    return version_code, size, sha256


def build_index_v2(
    manifest: dict,
    apks_dir: Path | None = None,
    repo_name: str = "Morphe AutoBuilds",
) -> dict:
    now_ms = int(time.time() * 1000)
    packages: dict[str, dict] = {}
    entries = manifest.get("entries") or {}

    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        app_name = (entry.get("app_name") or "").strip()
        source = (entry.get("source") or "").strip()
        arch = (entry.get("arch") or "arm64-v8a").strip()
        apk_name = (entry.get("apk") or "").strip()
        built_version = (entry.get("built_version") or "").strip()
        if not app_name or not apk_name:
            continue

        package_id = (entry.get("package") or "").strip() or _find_package_id(app_name)
        if not package_id:
            continue

        apk_path = (apks_dir / apk_name) if apks_dir else Path(apk_name)
        read_vc, size, sha256 = _file_info(apk_path)

        version_code = read_vc or entry.get("version_code") or _version_to_int(built_version)
        version_name = built_version or str(version_code)
        added_ms = _parse_added_ms(entry.get("updated_at"), now_ms)

        file_obj: dict[str, object] = {"name": f"/{apk_name}"}
        if size is not None:
            file_obj["size"] = size
        if sha256 is not None:
            file_obj["sha256"] = sha256

        manifest_obj: dict[str, object] = {
            "versionName": version_name,
            "versionCode": int(version_code),
        }
        if arch and arch != "universal":
            manifest_obj["nativecode"] = [arch]

        pkg_entry = packages.setdefault(
            package_id,
            {
                "metadata": {
                    "name": {"en-US": app_name.replace("-", " ").title()},
                    "summary": {"en-US": f"Patched Android build ({source})"},
                    "authorName": source or "Morphe-AutoBuilds",
                },
                "versions": {},
            },
        )
        ver_key = sha256 or f"{version_code}-{source}-{arch}"
        pkg_entry["versions"][ver_key] = {
            "added": added_ms,
            "file": file_obj,
            "manifest": manifest_obj,
        }

    return {
        "repo": {
            "name": {"en-US": repo_name},
            "timestamp": now_ms,
        },
        "packages": packages,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate F-Droid index-v2.json from manifest.json")
    parser.add_argument("--manifest", default="manifest.json", help="Path to manifest.json")
    parser.add_argument("--apks-dir", default="release-apks", help="Directory containing built APKs")
    parser.add_argument("--output", default="index-v2.json", help="Output path for index-v2.json")
    parser.add_argument("--repo-name", default="Morphe AutoBuilds", help="F-Droid repo display name")
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print(f"Manifest not found: {manifest_path}; skipping index-v2.json generation")
        return 0

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    apks_dir = Path(args.apks_dir) if args.apks_dir else None
    index = build_index_v2(manifest, apks_dir=apks_dir, repo_name=args.repo_name)

    output_path = Path(args.output)
    output_path.write_text(json.dumps(index, indent=2), encoding="utf-8")
    print(f"Wrote {output_path} with {len(index['packages'])} package(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
