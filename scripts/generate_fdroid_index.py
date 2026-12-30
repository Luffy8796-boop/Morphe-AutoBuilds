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


def _safe_filename(name: str) -> str:
    """Match src/gitlab_api.py safe_filename() for GitLab generic package URLs."""
    name = name.replace("(", "-").replace(")", "")
    safe = "".join(c for c in name if c.isascii() and (c.isalnum() or c in "._-"))
    return safe or "file"


def build_index_v2(
    manifest: dict,
    apks_dir: Path | None = None,
    repo_name: str = "Morphe AutoBuilds",
    safe_filenames: bool = False,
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

        apk_path = (apks_dir / apk_name) if apks_dir else Path(apk_name)
        read_vc, read_size, read_sha256 = _file_info(apk_path)
        size = read_size if read_size is not None else entry.get("size")
        sha256 = read_sha256 or (entry.get("sha256") or None)

        package_id = (entry.get("package") or "").strip() or _find_package_id(app_name)
        if app_name == "telegram" and apk_path.exists():
            try:
                with zipfile.ZipFile(apk_path) as zf:
                    manifest_bytes = zf.read("AndroidManifest.xml")
                if "org.telegram.messenger.web".encode("utf-16le") in manifest_bytes or b"org.telegram.messenger.web" in manifest_bytes:
                    package_id = "org.telegram.messenger.web"
                else:
                    package_id = "org.telegram.messenger"
            except Exception:
                pass
        if not package_id:
            continue

        version_code = read_vc or entry.get("version_code") or _version_to_int(built_version)
        if read_vc is not None:
            entry["version_code"] = read_vc
        if read_size is not None:
            entry["size"] = read_size
        if read_sha256 is not None:
            entry["sha256"] = read_sha256
        entry["package"] = package_id
        version_name = built_version or str(version_code)
        added_ms = _parse_added_ms(entry.get("updated_at"), now_ms)

        indexed_name = _safe_filename(apk_name) if safe_filenames else apk_name
        file_obj: dict[str, object] = {"name": f"/{indexed_name}"}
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
        elif "-arm64-v8a-" in apk_name:
            manifest_obj["nativecode"] = ["arm64-v8a"]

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


def _parse_apk_filename(apk_name: str, app_name: str = "", source: str = "", arch: str = "arm64-v8a") -> tuple[str, str, str, str]:
    """Extract (app_name, arch, source, version) from <app>-<arch>-<source>-v<version>.apk."""
    stem = Path(apk_name).stem
    version = ""
    if "-v" in stem:
        prefix, version = stem.rsplit("-v", 1)
    else:
        prefix = stem
    if app_name and prefix.lower().startswith(app_name.lower() + "-"):
        rest = prefix[len(app_name) + 1 :]
        if rest.startswith(arch + "-"):
            rest_src = rest[len(arch) + 1 :]
            if not source:
                source = re.sub(r"-b\d+$", "", rest_src)
    return app_name, arch, source, version


def _configured_arch(app_name: str, source: str, default_arch: str) -> str:
    """Return the planned arch from arch-config.json if configured, else default_arch."""
    arch_cfg = ROOT / "arch-config.json"
    if arch_cfg.exists():
        try:
            for item in json.loads(arch_cfg.read_text(encoding="utf-8")):
                if item.get("app_name") == app_name and item.get("source") == source:
                    arches = item.get("arches") or []
                    if arches:
                        return str(arches[0])
        except Exception:
            pass
    return default_arch


def _upsert_manual_apks(manifest: dict, apk_files: list[Path], app_name: str, source: str, arch: str) -> None:
    """Upsert manually built APK(s) into manifest['entries'] so manual builds stay in sync."""
    entries = manifest.setdefault("entries", {})
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for apk_path in apk_files:
        if not apk_path.exists():
            continue
        parsed_app, parsed_arch, parsed_src, parsed_ver = _parse_apk_filename(
            apk_path.name, app_name=app_name, source=source, arch=arch
        )
        target_arch = _configured_arch(parsed_app, parsed_src, parsed_arch)
        univ_key = f"{parsed_app}|{parsed_src}|universal"
        if univ_key in entries:
            target_arch = "universal"
        key = f"{parsed_app}|{parsed_src}|{target_arch}"
        entry = entries.setdefault(
            key,
            {
                "app_name": parsed_app,
                "source": parsed_src,
                "arch": target_arch,
            },
        )
        entry["apk"] = apk_path.name
        if parsed_ver:
            entry["built_version"] = parsed_ver
        vc = _read_version_code(apk_path)
        if vc is not None:
            entry["version_code"] = vc
        entry["size"] = apk_path.stat().st_size
        entry["sha256"] = hashlib.sha256(apk_path.read_bytes()).hexdigest()
        entry["updated_at"] = now_iso


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate F-Droid index-v2.json from manifest.json")
    parser.add_argument("--manifest", default="manifest.json", help="Path to manifest.json")
    parser.add_argument("--existing-index", default="", help="Optional existing index-v2.json to preserve packages from")
    parser.add_argument("--apks-dir", default="release-apks", help="Directory containing built APKs")
    parser.add_argument("--update-apks", nargs="*", default=[], help="Manually built APK file(s) to upsert into manifest")
    parser.add_argument("--app-name", default="", help="App name for --update-apks")
    parser.add_argument("--source", default="", help="Source name for --update-apks")
    parser.add_argument("--arch", default="arm64-v8a", help="Arch for --update-apks")
    parser.add_argument("--output", default="index-v2.json", help="Output path for index-v2.json")
    parser.add_argument("--repo-name", default="Morphe AutoBuilds", help="F-Droid repo display name")
    parser.add_argument("--gitlab-safe-names", action="store_true", help="Sanitize APK filenames in index-v2.json to match GitLab generic package uploads")
    args = parser.parse_args()

    manifest_path = Path(args.manifest)
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    elif args.update_apks:
        manifest = {"entries": {}}
    else:
        print(f"Manifest not found: {manifest_path}; skipping index-v2.json generation")
        return 0

    if args.update_apks:
        apk_paths = [Path(p) for p in args.update_apks]
        _upsert_manual_apks(manifest, apk_paths, args.app_name, args.source, args.arch)
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    apks_dir = Path(args.apks_dir) if args.apks_dir else None
    index = build_index_v2(
        manifest,
        apks_dir=apks_dir,
        repo_name=args.repo_name,
        safe_filenames=args.gitlab_safe_names,
    )
    # Persist enriched metadata (version_code, size, sha256, package) back to manifest.json
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    if args.existing_index and Path(args.existing_index).exists():
        try:
            existing = json.loads(Path(args.existing_index).read_text(encoding="utf-8"))
            existing_pkgs = existing.get("packages") or {}
            # Keep any packages from existing index-v2.json not yet in manifest
            for pkg_id, pkg_data in existing_pkgs.items():
                if args.gitlab_safe_names and isinstance(pkg_data, dict):
                    for vdata in (pkg_data.get("versions") or {}).values():
                        fobj = vdata.get("file") if isinstance(vdata, dict) else None
                        if isinstance(fobj, dict) and isinstance(fobj.get("name"), str):
                            raw_name = fobj["name"].lstrip("/")
                            fobj["name"] = f"/{_safe_filename(raw_name)}"
                index["packages"].setdefault(pkg_id, pkg_data)
        except Exception:
            pass

    output_path = Path(args.output)
    output_path.write_text(json.dumps(index, indent=2), encoding="utf-8")
    print(f"Wrote {output_path} with {len(index['packages'])} package(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
