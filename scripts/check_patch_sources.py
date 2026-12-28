#!/usr/bin/env python3
"""Check configured Morphe patch sources for archived/missing repos, dropped apps,
stale updates, and renamed/removed patch names in patches/*.txt.

Uses only the Python standard library (zero extra dependencies).

Usage:
    python scripts/check_patch_sources.py [--stale-days 60] [--strict]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _gh_get_json(url: str) -> tuple[int, Any]:
    headers = {
        "User-Agent": "Morphe-AutoBuilds-Source-Checker",
        "Accept": "application/vnd.github+json",
    }
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, None
    except Exception:
        return 0, None


def _get_app_package(app_name: str) -> str | None:
    for subdir in ("apkmirror", "apkpure", "uptodown", "aptoide", "github", "codeberg", "apkfab"):
        p = ROOT / "apps" / subdir / f"{app_name}.json"
        if p.exists():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if data.get("package"):
                    return str(data["package"])
            except Exception:
                pass
    return None


def _get_source_repos(source: str) -> tuple[bool, list[dict[str, str]]]:
    p = ROOT / "sources" / f"{source}.json"
    if not p.exists():
        return False, []
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict) and data.get("no_patches"):
        return True, []
    if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("no_patches"):
        return True, []
    repos: list[dict[str, str]] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        user = item.get("user")
        repo = item.get("repo")
        tag = item.get("tag", "latest")
        if user and repo and repo.lower() not in ("morphe-cli", "revanced-cli"):
            repos.append({"user": user, "repo": repo, "tag": tag})
    return False, repos


def _load_patches_list(user: str, repo: str, tag: str, default_branch: str) -> tuple[list[dict[str, Any]] | None, str]:
    # 1. Try patches-list.json from the release matching tag (or latest)
    rel_url = (
        f"https://api.github.com/repos/{user}/{repo}/releases/latest"
        if tag in ("latest", "", None)
        else f"https://api.github.com/repos/{user}/{repo}/releases/tags/{tag}"
    )
    status, rel = _gh_get_json(rel_url)
    rel_tag = rel.get("tag_name", tag) if (status == 200 and isinstance(rel, dict)) else str(tag)
    if status == 200 and isinstance(rel, dict):
        for asset in rel.get("assets", []):
            if asset.get("name") == "patches-list.json":
                st, data = _gh_get_json(asset["browser_download_url"])
                if st == 200 and data is not None:
                    ps = data.get("patches", data) if isinstance(data, dict) else data
                    if isinstance(ps, list):
                        return ps, rel_tag

    # 2. Fallback to repo default branch patches-list.json
    for branch in dict.fromkeys([default_branch, "main", "dev", "master"]):
        if not branch:
            continue
        url = f"https://raw.githubusercontent.com/{user}/{repo}/{branch}/patches-list.json"
        st, data = _gh_get_json(url)
        if st == 200 and data is not None:
            ps = data.get("patches", data) if isinstance(data, dict) else data
            if isinstance(ps, list):
                return ps, rel_tag
    return None, rel_tag


def _read_configured_patches(app_name: str, source: str) -> list[str]:
    p = ROOT / "patches" / f"{app_name}-{source}.txt"
    if not p.exists():
        return []
    names: list[str] = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or not line[0] in ("+", "-"):
            continue
        body = line[1:].strip()
        if "{" in body:
            body = body.split("{", 1)[0].strip()
        if body:
            names.append(body)
    return names


def main() -> int:
    ap = argparse.ArgumentParser(description="Check Morphe patch sources for health issues.")
    ap.add_argument("--stale-days", type=int, default=60, help="Warn if no push in this many days (default: 60)")
    ap.add_argument("--strict", action="store_true", help="Also exit non-zero on stale/unknown-patch warnings")
    args = ap.parse_args()

    cfg = json.loads((ROOT / "patch-config.json").read_text(encoding="utf-8"))
    patch_list = cfg.get("patch_list", [])

    repo_cache: dict[str, tuple[int, Any]] = {}
    plist_cache: dict[str, tuple[list[dict[str, Any]] | None, str]] = {}

    now = dt.datetime.now(dt.timezone.utc)
    rows: list[dict[str, str]] = []
    critical_count = 0
    warning_count = 0

    for entry in patch_list:
        app = entry["app_name"]
        source = entry["source"]
        pkg = _get_app_package(app)
        no_patches, repos = _get_source_repos(source)
        if no_patches:
            rows.append({
                "app": app, "source": source, "repo": "(no_patches)",
                "release": "-", "pushed": "-", "status": "OK",
                "details": "Slimming/no-patch mode",
            })
            continue
        if not repos:
            critical_count += 1
            rows.append({
                "app": app, "source": source, "repo": f"sources/{source}.json",
                "release": "-", "pushed": "-", "status": "FAIL",
                "details": "Source file missing or has no patch repos",
            })
            continue

        cfg_patches = _read_configured_patches(app, source)

        for rinfo in repos:
            slug = f"{rinfo['user']}/{rinfo['repo']}"
            if slug not in repo_cache:
                repo_cache[slug] = _gh_get_json(f"https://api.github.com/repos/{slug}")
            st, info = repo_cache[slug]

            if st == 404:
                critical_count += 1
                rows.append({
                    "app": app, "source": source, "repo": slug,
                    "release": "-", "pushed": "-", "status": "FAIL",
                    "details": "Repository not found (404 / deleted or private)",
                })
                continue
            if st != 200 or not isinstance(info, dict):
                warning_count += 1
                rows.append({
                    "app": app, "source": source, "repo": slug,
                    "release": "-", "pushed": "-", "status": "WARN",
                    "details": f"GitHub API error (HTTP {st})",
                })
                continue

            archived = bool(info.get("archived"))
            pushed_raw = info.get("pushed_at", "")
            pushed_date = pushed_raw[:10] if pushed_raw else "?"
            days_stale = None
            if pushed_raw:
                try:
                    pushed_dt = dt.datetime.fromisoformat(pushed_raw.replace("Z", "+00:00"))
                    days_stale = (now - pushed_dt).days
                except Exception:
                    pass

            plist_key = f"{slug}@{rinfo['tag']}"
            if plist_key not in plist_cache:
                plist_cache[plist_key] = _load_patches_list(
                    rinfo["user"], rinfo["repo"], rinfo["tag"], info.get("default_branch", "main")
                )
            plist, rel_tag = plist_cache[plist_key]

            issues: list[str] = []
            level = "OK"

            if archived:
                level = "FAIL"
                issues.append("ARCHIVED")

            if plist is not None and pkg:
                bundle_pkgs = {
                    cp.get("packageName")
                    for p in plist
                    if isinstance(p, dict)
                    for cp in (p.get("compatiblePackages") or [])
                    if isinstance(cp, dict) and cp.get("packageName")
                }
                app_patches = [
                    p for p in plist
                    if isinstance(p, dict) and (
                        not p.get("compatiblePackages")
                        or any(cp.get("packageName") == pkg for cp in (p.get("compatiblePackages") or []) if isinstance(cp, dict))
                    )
                ]
                specific_patches = [
                    p for p in plist
                    if isinstance(p, dict) and any(
                        cp.get("packageName") == pkg for cp in (p.get("compatiblePackages") or []) if isinstance(cp, dict)
                    )
                ]
                if bundle_pkgs and not specific_patches:
                    level = "FAIL"
                    issues.append(f"App `{pkg}` NOT found in bundle")
                elif cfg_patches:
                    available_names = {p.get("name") for p in app_patches if isinstance(p, dict)}
                    missing = [n for n in cfg_patches if n not in available_names]
                    if missing:
                        if level == "OK":
                            level = "WARN"
                        sample = ", ".join(missing[:3])
                        more = f" (+{len(missing) - 3} more)" if len(missing) > 3 else ""
                        issues.append(f"{len(missing)} patch name(s) missing: {sample}{more}")

            if days_stale is not None and days_stale >= args.stale_days:
                if level == "OK":
                    level = "WARN"
                issues.append(f"No push for {days_stale}d")

            if level == "FAIL":
                critical_count += 1
            elif level == "WARN":
                warning_count += 1

            rows.append({
                "app": app,
                "source": source,
                "repo": slug,
                "release": rel_tag or "-",
                "pushed": pushed_date,
                "status": level,
                "details": "; ".join(issues) if issues else "Healthy",
            })

    # Render Markdown table
    lines = [
        "### Morphe Patch Source Health Check",
        "",
        "| Status | App | Source | Repo | Release | Last Push | Details |",
        "|---|---|---|---|---|---|---|",
    ]
    icon = {"OK": "✅ OK", "WARN": "⚠️ WARN", "FAIL": "❌ FAIL"}
    for r in rows:
        lines.append(
            f"| {icon[r['status']]} | `{r['app']}` | `{r['source']}` | `{r['repo']}` "
            f"| `{r['release']}` | {r['pushed']} | {r['details']} |"
        )
    lines.append("")
    lines.append(f"**Summary:** {len(rows)} checked — {critical_count} critical, {warning_count} warning(s).")
    report = "\n".join(lines) + "\n"
    print(report)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(report)

    if critical_count > 0 or (args.strict and warning_count > 0):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
