"""Remove APKs and manifest/index entries for a retired source from GitHub and GitLab releases.

Usage (usually invoked via .github/workflows/remove-release-source.yml):
    python scripts/remove_source_from_releases.py --match kazexor --tag latest

Env:
    GITHUB_TOKEN / GH_TOKEN   - token with contents:write for GitHub release cleanup
    GITHUB_REPOSITORY         - owner/repo (auto-set in GitHub Actions)
    GITLAB_TOKEN              - GitLab token with api scope
    GITLAB_PROJECT_ID         - GitLab numeric project ID (e.g. 90277943)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests

import importlib.util as _ilu

# Load src/gitlab_api.py directly to avoid importing src/__init__.py (which needs curl_cffi).
_spec = _ilu.spec_from_file_location(
    "gitlab_api", Path(__file__).resolve().parent.parent / "src" / "gitlab_api.py"
)
gitlab_api = _ilu.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(gitlab_api)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("remove_source")


def filter_manifest(data: dict[str, Any], needle: str) -> tuple[dict[str, Any], list[str]]:
    needle_l = needle.lower()
    removed: list[str] = []
    entries = data.get("entries")
    if isinstance(entries, dict):
        new_entries: dict[str, Any] = {}
        for k, v in entries.items():
            src = str(v.get("source", "")) if isinstance(v, dict) else ""
            apk = str(v.get("apk", "")) if isinstance(v, dict) else ""
            if needle_l in k.lower() or needle_l in src.lower() or needle_l in apk.lower():
                removed.append(k)
            else:
                new_entries[k] = v
        data = {**data, "entries": new_entries}
    return data, removed


def _configured_source_for_apk(apk_name: str) -> str | None:
    cfg_path = Path(__file__).resolve().parent.parent / "patch-config.json"
    if not cfg_path.exists():
        return None
    base = Path(apk_name).name.lower()
    try:
        entries = json.loads(cfg_path.read_text(encoding="utf-8")).get("patch_list", [])
    except Exception:
        return None
    for entry in entries:
        app = str(entry.get("app_name", "")).lower()
        src = str(entry.get("source", ""))
        if app and src and (base.startswith(f"{app}-") or base == f"{app}.apk"):
            return src
    return None


def filter_index_v2(data: dict[str, Any], needle: str) -> tuple[dict[str, Any], list[str]]:
    needle_l = needle.lower()
    removed: list[str] = []
    packages = data.get("packages")
    if isinstance(packages, dict):
        new_packages: dict[str, Any] = {}
        for pkg, pdata in packages.items():
            if not isinstance(pdata, dict) or not isinstance(pdata.get("versions"), dict):
                new_packages[pkg] = pdata
                continue
            new_versions: dict[str, Any] = {}
            for vk, vdata in pdata["versions"].items():
                fname = ""
                if isinstance(vdata, dict):
                    fobj = vdata.get("file")
                    if isinstance(fobj, dict):
                        fname = str(fobj.get("name", ""))
                if needle_l in vk.lower() or needle_l in fname.lower():
                    removed.append(f"{pkg}:{fname or vk}")
                else:
                    new_versions[vk] = vdata
            if new_versions:
                meta = pdata.get("metadata")
                if isinstance(meta, dict):
                    meta_json = json.dumps(meta).lower()
                    if needle_l in meta_json:
                        first_file = next(
                            (
                                str(v.get("file", {}).get("name", ""))
                                for v in new_versions.values()
                                if isinstance(v, dict) and isinstance(v.get("file"), dict)
                            ),
                            "",
                        )
                        replacement_src = _configured_source_for_apk(first_file)
                        new_meta = dict(meta)
                        if needle_l in str(new_meta.get("authorName", "")).lower():
                            if replacement_src:
                                new_meta["authorName"] = replacement_src
                            else:
                                new_meta.pop("authorName", None)
                            removed.append(f"{pkg}:metadata.authorName")
                        summary = new_meta.get("summary")
                        if isinstance(summary, dict):
                            new_summary = dict(summary)
                            for lang, text in list(new_summary.items()):
                                if needle_l in str(text).lower():
                                    if replacement_src:
                                        new_summary[lang] = f"Patched Android build ({replacement_src})"
                                    else:
                                        new_summary[lang] = "Patched Android build"
                                    removed.append(f"{pkg}:metadata.summary.{lang}")
                            new_meta["summary"] = new_summary
                        pdata = {**pdata, "metadata": new_meta}
                new_packages[pkg] = {**pdata, "versions": new_versions}
            else:
                removed.append(f"package:{pkg} (empty)")
        data = {**data, "packages": new_packages}
    return data, removed


def _clean_json_bytes(raw: bytes, filename: str, needle: str) -> tuple[bytes | None, list[str]]:
    data = json.loads(raw.decode("utf-8"))
    if filename == "manifest.json":
        cleaned, removed = filter_manifest(data, needle)
    elif filename == "index-v2.json":
        cleaned, removed = filter_index_v2(data, needle)
    else:
        return None, []
    if not removed:
        return None, []
    return (json.dumps(cleaned, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), removed


def clean_gitlab(tag: str, needle: str, dry_run: bool) -> None:
    token = os.environ.get("GITLAB_RELEASE_TOKEN") or os.environ.get("GITLAB_TOKEN")
    project_id = os.environ.get("GITLAB_PROJECT_ID") or os.environ.get("CI_PROJECT_ID")
    if not token or not project_id:
        log.warning("Skipping GitLab: GITLAB_TOKEN or GITLAB_PROJECT_ID not set")
        return

    needle_l = needle.lower()
    log.info("GitLab: cleaning project %s tag '%s' matching '%s'", project_id, tag, needle)

    # 1. Remove matching release asset links
    links = gitlab_api.list_asset_links(tag)
    matching_links = [l for l in links if needle_l in l.get("name", "").lower()]
    log.info("GitLab: found %d matching release link(s) out of %d", len(matching_links), len(links))
    for l in matching_links:
        if dry_run:
            log.info("  [dry-run] would delete link id=%s %s", l["id"], l["name"])
        else:
            ok = gitlab_api.delete_asset_link(tag, l["id"])
            log.info("  deleted link id=%s %s (ok=%s)", l["id"], l["name"], ok)

    # 2. Remove matching package files (by exact ID so duplicates are removed too)
    pkg_id = gitlab_api._package_id()
    files = gitlab_api.list_package_files()
    matching_files = [f for f in files if needle_l in f.get("file_name", "").lower()]
    log.info("GitLab: found %d matching package file(s) out of %d", len(matching_files), len(files))
    for f in matching_files:
        if dry_run:
            log.info("  [dry-run] would delete package file id=%s %s", f["id"], f["file_name"])
        else:
            r = gitlab_api.api("DELETE", f"/packages/{pkg_id}/package_files/{f['id']}")
            log.info("  deleted package file id=%s %s (status=%s)", f["id"], f["file_name"], r.status_code)

    # 3. Clean manifest.json & index-v2.json
    with tempfile.TemporaryDirectory() as tmp:
        for fname in ("manifest.json", "index-v2.json"):
            dest = Path(tmp) / fname
            downloaded = gitlab_api.download_package_file(fname, dest)
            if not downloaded:
                log.info("GitLab: %s not found in package registry", fname)
                continue
            new_bytes, removed = _clean_json_bytes(dest.read_bytes(), fname, needle)
            if not new_bytes:
                log.info("GitLab: %s has no '%s' entries", fname, needle)
                continue
            log.info("GitLab: %s removing %d entries: %s", fname, len(removed), removed)
            if dry_run:
                continue
            dest.write_bytes(new_bytes)
            # Delete existing package-file rows for this filename before uploading
            # so the registry keeps only the single cleaned copy.
            for f in files:
                if f.get("file_name") == fname:
                    r = gitlab_api.api("DELETE", f"/packages/{pkg_id}/package_files/{f['id']}")
                    log.info("  deleted old %s id=%s (status=%s)", fname, f["id"], r.status_code)
            url = gitlab_api.upload_package_file(dest)
            # Update asset link if one exists for fname
            old_links = [l for l in links if l.get("name") == fname]
            for l in old_links:
                gitlab_api.delete_asset_link(tag, l["id"])
            r = gitlab_api.api(
                "POST",
                f"/releases/{tag}/assets/links",
                json={"name": fname, "url": url, "link_type": "package"},
            )
            if r.status_code not in (200, 201):
                raise RuntimeError(f"GitLab link recreate failed for {fname}: {r.status_code} {r.text[:200]}")
            log.info("  re-uploaded and re-linked cleaned %s", fname)


def clean_github(tag: str, needle: str, dry_run: bool) -> None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        log.warning("Skipping GitHub: GITHUB_TOKEN or GITHUB_REPOSITORY not set")
        return

    needle_l = needle.lower()
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    log.info("GitHub: cleaning %s tag '%s' matching '%s'", repo, tag, needle)
    r = requests.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}", headers=headers, timeout=60)
    r.raise_for_status()
    rel = r.json()
    upload_base = rel["upload_url"].split("{", 1)[0]
    assets = rel.get("assets", [])

    # 1. Delete matching APK/assets
    matching_assets = [a for a in assets if needle_l in a.get("name", "").lower()]
    log.info("GitHub: found %d matching asset(s) out of %d", len(matching_assets), len(assets))
    for a in matching_assets:
        if dry_run:
            log.info("  [dry-run] would delete asset id=%s %s", a["id"], a["name"])
        else:
            dr = requests.delete(f"https://api.github.com/repos/{repo}/releases/assets/{a['id']}", headers=headers, timeout=60)
            log.info("  deleted asset id=%s %s (status=%s)", a["id"], a["name"], dr.status_code)

    # 2. Clean manifest.json & index-v2.json
    for fname in ("manifest.json", "index-v2.json"):
        asset = next((a for a in assets if a.get("name") == fname), None)
        if not asset:
            log.info("GitHub: %s not found on release '%s'", fname, tag)
            continue
        raw = requests.get(asset["browser_download_url"], timeout=60).content
        new_bytes, removed = _clean_json_bytes(raw, fname, needle)
        if not new_bytes:
            log.info("GitHub: %s has no '%s' entries", fname, needle)
            continue
        log.info("GitHub: %s removing %d entries: %s", fname, len(removed), removed)
        if dry_run:
            continue
        dr = requests.delete(f"https://api.github.com/repos/{repo}/releases/assets/{asset['id']}", headers=headers, timeout=60)
        if dr.status_code not in (200, 204):
            raise RuntimeError(f"GitHub delete failed for {fname}: {dr.status_code} {dr.text[:200]}")
        ur = requests.post(
            f"{upload_base}?name={fname}",
            headers={**headers, "Content-Type": "application/json"},
            data=new_bytes,
            timeout=120,
        )
        if ur.status_code not in (200, 201):
            raise RuntimeError(f"GitHub upload failed for {fname}: {ur.status_code} {ur.text[:200]}")
        log.info("  re-uploaded cleaned %s", fname)


def main() -> int:
    ap = argparse.ArgumentParser(description="Remove a retired source from GitHub and GitLab releases.")
    ap.add_argument("--match", required=True, help="Substring to match (case-insensitive), e.g. kazexor")
    ap.add_argument("--tag", default="latest", help="Release tag (default: latest)")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without deleting/uploading")
    args = ap.parse_args()

    clean_gitlab(args.tag, args.match, args.dry_run)
    clean_github(args.tag, args.match, args.dry_run)
    log.info("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
