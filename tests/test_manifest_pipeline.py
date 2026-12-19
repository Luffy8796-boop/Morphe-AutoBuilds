#!/usr/bin/env python3
"""End-to-end offline tests for build recording, manifest merging, F-Droid index-v2, and cleanup."""
import json
import os
import struct
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts import cleanup_old_apks, generate_fdroid_index, merge_manifest, record_build


def _make_axml(version_code: int) -> bytes:
    """Construct a minimal valid binary AndroidManifest.xml with versionCode."""
    resource_map = struct.pack("<HHII", 0x0180, 8, 12, 0x0101021B)
    attribute = struct.pack("<IIIHBBI", 1, 0, 2, 8, 0, 0x10, version_code)
    root = (
        struct.pack("<HHIII", 0x0102, 16, 56, 1, 0xFFFFFFFF)
        + struct.pack("<IIHHHHHH", 0xFFFFFFFF, 3, 20, 20, 1, 0, 0, 0)
        + attribute
    )
    body = resource_map + root
    return struct.pack("<HHI", 3, 8, 8 + len(body)) + body


def _make_apk(path: Path, version_code: int, extra_marker: bytes = b"") -> None:
    manifest = _make_axml(version_code) + extra_marker
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("AndroidManifest.xml", manifest)


def test_record_merge_and_index() -> None:
    orig_cwd = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        os.chdir(work)
        try:
            # 1. record_build.py with ARCH=universal and -b296 filename
            os.environ["APP_NAME"] = "youtube"
            os.environ["SOURCE"] = "morphe"
            os.environ["ARCH"] = "universal"
            yt_apk = "youtube-arm64-v8a-morphe-b296-v21.35.448.apk"
            os.environ["APK_PATH"] = yt_apk
            assert record_build.main() == 0
            rec_file = work / "build_records" / "youtube__morphe__universal.json"
            assert rec_file.exists(), "Expected universal build record"
            rec = json.loads(rec_file.read_text(encoding="utf-8"))
            assert rec["key"] == "youtube|morphe|universal"
            assert rec["resolved_version"] == "21.35.448"

            # Also record telegram with -b296
            os.environ["APP_NAME"] = "telegram"
            os.environ["SOURCE"] = "hushtelegram"
            os.environ["ARCH"] = "universal"
            tg_apk = "telegram-arm64-v8a-hushtelegram-b296-v13.4.6.apk"
            os.environ["APK_PATH"] = tg_apk
            assert record_build.main() == 0

            # 2. merge_manifest.py with simulated new_manifest.json (including stale ghost entry)
            new_manifest = {
                "entries": {
                    "youtube|morphe|universal": {
                        "app_name": "youtube",
                        "source": "morphe",
                        "arch": "universal",
                        "config_version": "",
                        "source_sig": "",
                        "pending_source_sig": "sig_yt_v260",
                        "apk": "",
                        "built_version": "",
                    },
                    "youtube|morphe|arm64-v8a": {
                        "app_name": "youtube",
                        "source": "morphe",
                        "arch": "arm64-v8a",
                        "config_version": "",
                        "source_sig": "",
                        "apk": "youtube-arm64-v8a-morphe-b295-v21.35.448.apk",
                        "built_version": "21.35.448",
                    },
                    "telegram|hushtelegram|universal": {
                        "app_name": "telegram",
                        "source": "hushtelegram",
                        "arch": "universal",
                        "config_version": "",
                        "source_sig": "",
                        "pending_source_sig": "sig_tg_v0029",
                        "apk": "",
                        "built_version": "",
                    },
                    "youtube-music|morphe|arm64-v8a": {
                        "app_name": "youtube-music",
                        "source": "morphe",
                        "arch": "arm64-v8a",
                        "config_version": "",
                        "source_sig": "sig_ytm_v260",
                        "apk": "youtube-music-arm64-v8a-morphe-b294-v9.35.54.apk",
                        "built_version": "9.35.54",
                        "updated_at": "2026-12-14T09:47:26Z",
                        "version_code": 93554,
                        "size": 123456,
                        "sha256": "deadbeef" * 8,
                    },
                }
            }
            (work / "new_manifest.json").write_text(json.dumps(new_manifest), encoding="utf-8")
            assert merge_manifest.main() == 0

            merged = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
            entries = merged["entries"]
            assert "youtube|morphe|arm64-v8a" not in entries, "Ghost arm64-v8a entry should be removed"
            yt_entry = entries["youtube|morphe|universal"]
            assert yt_entry["apk"] == yt_apk
            assert yt_entry["built_version"] == "21.35.448"
            assert yt_entry["source_sig"] == "sig_yt_v260"
            assert "pending_source_sig" not in yt_entry
            assert yt_entry.get("updated_at")

            ytm_entry = entries["youtube-music|morphe|arm64-v8a"]
            assert ytm_entry["source_sig"] == "sig_ytm_v260"
            assert ytm_entry["updated_at"] == "2026-12-14T09:47:26Z"
            assert ytm_entry["version_code"] == 93554

            # 3. generate_fdroid_index.py with real APKs for rebuilt apps and none for carried-over
            apks_dir = work / "release-apks"
            apks_dir.mkdir()
            _make_apk(apks_dir / yt_apk, 1551234567)
            _make_apk(apks_dir / tg_apk, 74219, extra_marker=b"org.telegram.messenger.web")

            index = generate_fdroid_index.build_index_v2(merged, apks_dir=apks_dir)
            pkgs = index["packages"]
            assert "com.google.android.youtube" in pkgs
            assert "org.telegram.messenger.web" in pkgs
            assert "com.google.android.apps.youtube.music" in pkgs

            yt_rel = next(iter(pkgs["com.google.android.youtube"]["versions"].values()))
            assert yt_rel["manifest"]["versionCode"] == 1551234567
            assert yt_rel["manifest"]["nativecode"] == ["arm64-v8a"]
            assert yt_rel["file"]["name"] == f"/{yt_apk}"
            assert yt_rel["file"]["sha256"] == yt_entry["sha256"]

            ytm_rel = next(iter(pkgs["com.google.android.apps.youtube.music"]["versions"].values()))
            assert ytm_rel["manifest"]["versionCode"] == 93554
            assert ytm_rel["file"]["size"] == 123456
            assert ytm_rel["file"]["sha256"] == "deadbeef" * 8

            # 4. Manual upsert must update existing universal key without creating arm64-v8a ghost
            yt_manual = apks_dir / "youtube-arm64-v8a-morphe-b297-v21.35.448.apk"
            _make_apk(yt_manual, 1551234567)
            generate_fdroid_index._upsert_manual_apks(merged, [yt_manual], "youtube", "morphe", "arm64-v8a")
            assert "youtube|morphe|arm64-v8a" not in merged["entries"]
            assert merged["entries"]["youtube|morphe|universal"]["apk"] == yt_manual.name

            # 5. cleanup_old_apks & gitlab_publish_release identity_prefix handle -b<run> and -prod.01
            assert cleanup_old_apks.identity_prefix(yt_apk) == "youtube-arm64-v8a-morphe"
            assert cleanup_old_apks.identity_prefix(yt_manual.name) == "youtube-arm64-v8a-morphe"
            x_apk_old = "x-new-arm64-v8a-piko-patches-b296-v12.50.0-prod.01.apk"
            x_apk_new = "x-new-arm64-v8a-piko-patches-b300-v12.51.0-prod.01.apk"
            assert cleanup_old_apks.identity_prefix(x_apk_old) == "x-new-arm64-v8a-piko-patches"
            assert cleanup_old_apks.identity_prefix(x_apk_new) == "x-new-arm64-v8a-piko-patches"
            assert cleanup_old_apks.identity_prefix("foo-v2.0-arm64-v8a-src-v1.0.apk") == "foo-v2.0-arm64-v8a-src"

            # Verify gitlab_publish_release regex/prefix matches across -b<run> and -prod.01
            import re as _re
            gl_src = (ROOT / "scripts" / "gitlab_publish_release.py").read_text(encoding="utf-8")
            m_ver = _re.search(r"VERSION_MARKER = re\.compile\(\s*r\"([^\"]+)\"", gl_src)
            assert m_ver, "Expected VERSION_MARKER in gitlab_publish_release.py"
            gl_re = _re.compile(m_ver.group(1), _re.IGNORECASE)
            def _gl_prefix(name: str) -> str:
                mm = gl_re.search(name)
                assert mm, f"Failed to match {name}"
                return _re.sub(r"-b\d+$", "", name[:mm.start()]) + "-"
            assert _gl_prefix(x_apk_old) == "x-new-arm64-v8a-piko-patches-"
            assert _gl_prefix(x_apk_new) == "x-new-arm64-v8a-piko-patches-"
            assert _gl_prefix("foo-v2.0-arm64-v8a-src-v1.0.apk") == "foo-v2.0-arm64-v8a-src-"

            # 6. Telegram switching back from stale .web package to non-.web APK updates package ID
            tg_non_web = "telegram-arm64-v8a-hushtelegram-b301-v13.4.6.apk"
            _make_apk(apks_dir / tg_non_web, 74211)
            stale_manifest = {
                "entries": {
                    "telegram|hushtelegram|universal": {
                        "app_name": "telegram",
                        "source": "hushtelegram",
                        "arch": "universal",
                        "apk": tg_non_web,
                        "built_version": "13.4.6",
                        "package": "org.telegram.messenger.web",
                    }
                }
            }
            tg_idx = generate_fdroid_index.build_index_v2(stale_manifest, apks_dir=apks_dir)
            assert "org.telegram.messenger" in tg_idx["packages"]
            assert "org.telegram.messenger.web" not in tg_idx["packages"]
            assert stale_manifest["entries"]["telegram|hushtelegram|universal"]["package"] == "org.telegram.messenger"

            # 7. _parse_apk_filename strips -b<run> when source is not supplied
            assert generate_fdroid_index._parse_apk_filename(yt_manual.name, app_name="youtube", arch="arm64-v8a") == (
                "youtube",
                "arm64-v8a",
                "morphe",
                "21.35.448",
            )
        finally:
            os.chdir(orig_cwd)
            for k in ("APP_NAME", "SOURCE", "ARCH", "APK_PATH"):
                os.environ.pop(k, None)


if __name__ == "__main__":
    test_record_merge_and_index()
    print("PASS: record_build, merge_manifest, generate_fdroid_index, manual upsert, cleanup_old_apks")
