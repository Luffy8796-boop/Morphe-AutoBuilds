import json
import logging
import re
import os
import time
from sys import exit
from pathlib import Path
from os import getenv
import subprocess
import shutil
from src import (
    r2,
    utils,
    release,
    downloader
)

def _normalize_build_arch(arch: str | None) -> str:
    """Keep the produced APK architecture fixed to arm64-v8a."""
    return "arm64-v8a"


def _normalize_source_arch(arch: str | None) -> str:
    """Normalize the requested stock APK variant independently of output ABI."""
    normalized = (arch or "arm64-v8a").strip().lower()
    aliases = {
        "arm64": "arm64-v8a",
        "arm64-v8a": "arm64-v8a",
        "arm64v8a": "arm64-v8a",
        "arm-v7a": "armeabi-v7a",
        "armeabi-v7a": "armeabi-v7a",
        "armeabi": "armeabi-v7a",
        "armv7": "armeabi-v7a",
        "armv7a": "armeabi-v7a",
        "armv7-abi": "armeabi-v7a",
        "universal": "universal",
        "noarch": "universal",
        "all": "universal",
    }
    if normalized not in aliases:
        raise ValueError(f"Unsupported source APK architecture: {arch}")
    return aliases[normalized]


_APPLYING_ZERO_PATCHES = re.compile(r"applying\s+0\s+patches\b", re.IGNORECASE)
_FILTERING_PATCHES = re.compile(
    r"Filtering patches for\s+(\S+)\s+v(\S+(?:\s+build\s+\d+|\s*\(\d+\))?)",
    re.IGNORECASE,
)
_BUILD_SUFFIX = re.compile(r"(?:\s+build\s+\d+|\s*\(\d+\))\s*$", re.IGNORECASE)
_PATCH_APP_ALIASES = {"x-new": "x"}


def _version_without_build(version: str) -> str:
    """Drop a trailing build number from a version string."""
    return _BUILD_SUFFIX.sub("", version).strip()

def _should_force_build_suffix_match(output: str | None, downloaded_version: str) -> bool:
    """Return True when Morphe CLI applied 0 patches solely because the APK's
    manifest version includes a trailing build suffix (e.g. '32.41.0(1667052)')
    while its base version matches the downloaded target ('32.41.0')."""
    if not output or not _APPLYING_ZERO_PATCHES.search(output):
        return False
    downloaded_base = utils.normalize_version(_version_without_build(downloaded_version))
    for match in _FILTERING_PATCHES.finditer(output):
        filtered = match.group(2).strip().rstrip(".")
        base = _version_without_build(filtered)
        if base != filtered and utils.normalize_version(base) == downloaded_base:
            return True
    return False

def _unpatched_build_reason(output: str | None, downloaded_version: str) -> str | None:
    """Reject a zero-exit patch run that applied no patches or used another version."""
    if not output:
        return None

    if _APPLYING_ZERO_PATCHES.search(output):
        return (
            f"Patch CLI applied 0 patches to v{downloaded_version}; "
            "refusing to sign an unpatched APK"
        )

    downloaded = utils.normalize_version(_version_without_build(downloaded_version))
    for match in _FILTERING_PATCHES.finditer(output):
        package, filtered = match.group(1), match.group(2).strip().rstrip(".")
        if utils.normalize_version(_version_without_build(filtered)) != downloaded:
            return (
                f"Patch CLI filtered {package} v{filtered}, "
                f"which is not the downloaded v{downloaded_version}"
            )
    return None

def _telegram_api_credential_options(app_name: str, source: str) -> list[str]:
    if app_name.lower() != "telegram" or not source.lower().startswith("hushtelegram"):
        return []

    api_id = getenv("TELEGRAM_API_ID", "").strip()
    api_hash = getenv("TELEGRAM_API_HASH", "").strip()
    if not api_id and not api_hash:
        return []
    if not api_id or not api_hash:
        raise ValueError("Both TELEGRAM_API_ID and TELEGRAM_API_HASH must be set")

    return [
        "-e",
        "Use registered Telegram API credentials",
        f"-OapiId={api_id}",
        f"-OapiHash={api_hash}",
    ]


def _write_build_meta(version_mode: str | None) -> None:
    """Record how this build chose its app version.

    record_build.py and merge_manifest.py propagate this into manifest.json.
    check_app_updates.py uses it to rebuild a version-agnostic app when the app
    itself ships a new version (store latest), while version-pinned apps are
    still rebuilt only when the patches change.
    """
    try:
        Path("build_meta.json").write_text(
            json.dumps({
                "version_mode": version_mode or "",
                "version_agnostic": version_mode == "latest",
            }),
            encoding="utf-8",
        )
    except Exception as e:
        logging.warning(f"Could not write build_meta.json: {e}")


def _apkmirror_blocked() -> bool:
    """True when the last APKMirror attempt was stopped by Cloudflare."""
    try:
        return bool(downloader.apkmirror._blocked_by_cloudflare)
    except Exception:
        return False


def _is_no_patch_source(source: str) -> bool:
    """Return True when the source config opts out of patch CLI execution."""
    source_path = Path("sources") / f"{source}.json"
    if not source_path.exists():
        return False
    try:
        data = json.loads(source_path.read_text(encoding="utf-8"))
    except Exception:
        return False
    if isinstance(data, dict):
        return bool(data.get("no_patches"))
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return bool(data[0].get("no_patches"))
    return False


def run_build(
    app_name: str,
    source: str,
    arch: str = "arm64-v8a",
    source_arch: str | None = None,
) -> str:
    """Build APK for the optimized arm64-v8a target."""
    arch = _normalize_build_arch(arch)
    source_arch = _normalize_source_arch(source_arch or arch)
    telegram_api_options = _telegram_api_credential_options(app_name, source)
    download_files, name = downloader.download_required(source)

    # Log downloaded files for debugging
    logging.info(f"📦 Downloaded {len(download_files)} files for {source}:")
    for file in download_files:
        logging.info(f"  - {file.name} ({file.stat().st_size} bytes)")

    no_patches = _is_no_patch_source(source)
    is_morphe = False
    is_revanced = False
    cli = None
    patches = None
    patch_bundles: list[Path] = []
    preserve_bundle_signature = False

    if no_patches:
        logging.info(f"🔧 No-patch mode (ABI & locale slimming only) for source: {source}")
    else:
        # DETECT SOURCE TYPE BASED ON DOWNLOADED FILES
        # Check file contents to determine source type
        for file in download_files:
            if "morphe-cli" in file.name.lower():
                is_morphe = True
                break
            elif "revanced-cli" in file.name.lower():
                is_revanced = True
                break

        # If not detected by CLI name, check patch file extension
        if not is_morphe and not is_revanced:
            for file in download_files:
                if file.suffix == ".mpp":
                    is_morphe = True
                    break
                elif file.suffix in [".rvp", ".jar"] and "patches" in file.name.lower():
                    is_revanced = True
                    break

        # If still not detected, fallback to source name
        if not is_morphe and not is_revanced:
            is_morphe = "morphe" in source.lower() or "custom" in source.lower()
            is_revanced = not is_morphe  # Default to ReVanced if not Morphe

        logging.info(f"🔍 Detected: {'Morphe' if is_morphe else 'ReVanced'} source type")

        # FIND FILES BASED ON DETECTED TYPE
        if is_morphe:
            # Find Morphe files - prefer non-dev version
            cli = utils.find_file(download_files, contains="morphe-cli", suffix=".jar", exclude=["dev"])
            if not cli:
                # Fallback to any Morphe CLI
                cli = utils.find_file(download_files, contains="morphe", suffix=".jar")
            
            if not cli:
                cli = utils.find_file(download_files, suffix=".jar")
            patch_bundles = [file for file in download_files if file.suffix.lower() == ".mpp"]
            patches = utils.find_file(download_files, contains="patches", suffix=".mpp")
            if not patches:
                patches = patch_bundles[0] if patch_bundles else None
        else:
            # Find ReVanced files
            cli = utils.find_file(download_files, contains="revanced-cli", suffix=".jar")
            patches = utils.find_file(download_files, contains="patches", suffix=".rvp")
            
            if not patches:
                # Try .jar extension for patches
                patches = utils.find_file(download_files, contains="patches", suffix=".jar")

        # Validate tools
        if not cli:
            logging.error(f"❌ CLI not found for source: {source}")
            logging.error(f"Available files: {[f.name for f in download_files]}")
            return None
        if not patches:
            logging.error(f"❌ Patches not found for source: {source}")
            logging.error(f"Available files: {[f.name for f in download_files]}")
            return None

        logging.info(f"✅ Using CLI: {cli.name}")
        logging.info(f"✅ Using patches: {', '.join(file.name for file in (patch_bundles if is_morphe else [patches]))}")

    download_methods = [
        downloader.download_apkmirror,
        downloader.download_apkpure,
        downloader.download_aptoide,
        downloader.download_uptodown,
        downloader.download_apkfab,
        downloader.download_androidapksbox,
        downloader.download_github,
        downloader.download_codeberg,
        downloader.download_apkcombo,
    ]

    # The Devanced Facebook source is Codeberg-only; HushFacebook uses mirrors.
    if app_name == "facebook" and source.lower() == "devanced":
        download_methods = [downloader.download_codeberg]
        logging.info("Devanced Facebook: using Codeberg only (no mirror fallbacks)")
    elif app_name == "ab-download-manager":
        download_methods = [downloader.download_github]
        logging.info("AB Download Manager: using GitHub only")
    elif app_name == "amazon-india":
        download_methods = [downloader.download_apkpure]
        logging.info("Amazon India: using APKPure only")

    cli_arg = str(cli) if cli else ""
    patches_arg = str(patches) if patches else ""
    input_apk = None
    version = None
    used_method = None
    mismatches: list[str] = []
    declared_code: int | None = None
    # Resolve candidate versions ONCE (patch-declared or pinned), highest
    # first, then try each version across every mirror before falling back to
    # an older version. Source-major looping let a mirror that only hosted an
    # old build win over one that had the exact version the patches target
    # (Aptoide's YouTube 20.26.46 beat Uptodown's 21.35.448).
    if no_patches:
        candidates, version_mode = [None], "latest"
    else:
        candidates, version_mode = downloader.resolve_candidate_versions(
            app_name, cli_arg, patches_arg
        )
    logging.info(
        f"Patch-compatible candidate versions: {candidates} (mode={version_mode})"
    )
    apkmirror_retry_done = False
    unavailable_methods: set = set()
    compat_errors: list[Exception] = []

    for candidate_version in candidates:
        for method in download_methods:
            if method in unavailable_methods:
                continue
            try:
                apk_path, ver, _ = method(
                    app_name,
                    cli_arg,
                    patches_arg,
                    source_arch,
                    override_version=candidate_version,
                )
            except downloader.UnknownPatchCompatibilityError as exc:
                # Each mirror has its own app config, and they can disagree on
                # the package id (stale APKMirror config vs the real package on
                # the other mirrors). One source's package being unsupported
                # must not abort the whole build: try the next source.
                logging.warning(f"{method.__name__}: {exc}")
                logging.warning("Trying the next source (it may use a different package id).")
                compat_errors.append(exc)
                continue
            if (
                not apk_path
                and method is downloader.download_apkmirror
                and _apkmirror_blocked()
            ):
                # APKMirror is the only source for some apps (Facebook's exact
                # uploads are not mirrored anywhere else) and its failure here
                # is a Cloudflare challenge, not a missing build. One clean
                # second attempt usually gets through; without it a single
                # blocked request loses the app for the whole run.
                if not apkmirror_retry_done:
                    apkmirror_retry_done = True
                    logging.warning(
                        "APKMirror was blocked by Cloudflare this attempt; retrying it "
                        "once before trying the remaining mirrors"
                    )
                    time.sleep(10)
                    try:
                        apk_path, ver, _ = method(
                            app_name,
                            cli_arg,
                            patches_arg,
                            source_arch,
                            override_version=candidate_version,
                        )
                    except downloader.UnknownPatchCompatibilityError as exc:
                        logging.warning(f"{method.__name__}: {exc}")
                        compat_errors.append(exc)
                if not apk_path and _apkmirror_blocked():
                    # Do not pay the FlareSolverr timeout again for every
                    # remaining candidate version.
                    unavailable_methods.add(method)
                    continue
            if not apk_path:
                continue
            # A corrupt download must never reach the patcher: repair it, and
            # if it is still unusable, discard it and try the next source.
            apk_path = utils.ensure_usable_apk(apk_path, app_name, ver or "")
            if apk_path is None:
                logging.warning(
                    f"Discarding unusable download from {method.__name__}; trying next source"
                )
                continue
            # Reject downloads that provably lack the architecture being built.
            # Mirrors serve per-device variants (for example an XAPK whose only
            # ABI split is armeabi-v7a); patching one and shipping it as
            # "universal" produces an APK that refuses to install on 64-bit-only
            # devices. No ABI evidence (no visible splits or libraries) is not
            # a rejection; the post-merge guard below is the backstop.
            ok_abi, abis = utils.has_required_abis(apk_path, arch)
            if not ok_abi:
                logging.warning(
                    f"Discarding download from {method.__name__}: it provides ABIs "
                    f"{sorted(abis)}, which do not cover {arch}; trying next source"
                )
                downloader.record_rejected_abis(abis)
                apk_path.unlink(missing_ok=True)
                continue
            # Mirrors publish several uploads under one version *name*. The
            # patch CLI declares the exact versionCode it was built against, and
            # patching a different upload silently applies 0 patches. Reject the
            # wrong build here so the next source (or the next ABI) gets a chance.
            expected_code = utils.preferred_version_code(arch, ver)
            actual_code = utils.read_version_code(apk_path)
            if expected_code and actual_code and actual_code != expected_code:
                logging.warning(
                    f"Discarding download from {method.__name__} for {app_name} {ver}: "
                    f"build versionCode {actual_code} but the patches target "
                    f"{expected_code}; trying next source"
                )
                mismatches.append(
                    f"{method.__name__}: versionCode {actual_code} (patches need {expected_code})"
                )
                declared_code = expected_code
                apk_path.unlink(missing_ok=True)
                continue
            input_apk, version = apk_path, ver
            used_method = method
            # Record how the version was chosen (latest store vs patch-declared).
            downloader.set_version_mode(version_mode)
            _write_build_meta(version_mode)
            break
        if input_apk:
            break

    if input_apk is None or not used_method or not version:
        logging.error(f"❌ Failed to download APK for {app_name}")
        logging.error("All download sources failed. Skipping this app.")
        expected = declared_code or utils.preferred_version_code(arch)
        if mismatches and expected:
            # Every source offered a build the patches do not target. Say so
            # plainly instead of the generic "no download" message: the fix is
            # upstream (a mirror publishing the declared build), not in CI.
            detail = "; ".join(mismatches[:6])
            raise downloader.UpstreamUnavailableError(
                f"No source has the build the patches target for {app_name} "
                f"({arch}): patches declare versionCode {expected}, but every "
                f"reachable source served a different upload ({detail}). "
                f"Patch the build for versionCode {expected} or wait for a "
                f"patch update aimed at an available build."
            )
        return None

    # TeraBox's signature-dependent patches need the signed base APK from the
    # original bundle, so let Morphe Desktop merge and extract it itself.
    preserve_bundle_signature = (
        app_name == "terabox" and input_apk.suffix.lower() in {".apkm", ".xapk", ".apks"}
    )

    # Build only the selected compatible version; never silently downgrade.
    versions_to_try = [version]

    exclude_patches = []
    include_patches = []

    patch_app_name = _PATCH_APP_ALIASES.get(app_name, app_name)
    patches_path = Path("patches") / f"{patch_app_name}-{source}.txt"
    if patches_path.exists():
        with patches_path.open('r') as patches_file:
            for line in patches_file:
                line = line.strip()
                if line.startswith('-'):
                    exclude_patches.extend(["-d", line[1:].strip()])
                elif line.startswith('+'):
                    # Inline patch options: + Patch name {key=value, key2=value2}
                    # become: -e "Patch name" -Okey=value -Okey2=value2
                    name_opts = line[1:].strip()
                    opts: list[str] = []
                    if "{" in name_opts and name_opts.rstrip().endswith("}"):
                        name_part, opts_part = name_opts.split("{", 1)
                        name_opts = name_part.strip()
                        for opt in opts_part.rstrip("}").split(","):
                            opt = opt.strip()
                            if opt:
                                opts.append(f"-O{opt}")
                    include_patches.extend(["-e", name_opts, *opts])

    include_patches.extend(telegram_api_options)

    for ver in versions_to_try:
        # --- Normalize/merge input into .apk when needed ---
        if input_apk.suffix != ".apk" and not preserve_bundle_signature:
            # Check if it is a split bundle (contains multiple .apk files or is .apkm/.xapk/.apks)
            is_bundle = False
            try:
                import zipfile
                if zipfile.is_zipfile(input_apk):
                    with zipfile.ZipFile(input_apk, "r") as z:
                        namelist = z.namelist()
                        has_split_apks = any(n.endswith(".apk") for n in namelist)
                        is_bundle = has_split_apks or input_apk.suffix.lower() in [".apkm", ".xapk", ".apks", ".zip"]
            except Exception as e:
                logging.debug(f"Zip inspection failed for {input_apk}: {e}")

            target_apk = input_apk.with_name(f"{input_apk.stem}.apk" if not input_apk.name.endswith(".apk") else input_apk.name)

            if is_bundle:
                logging.info(f"Input file is a bundle ({input_apk.name}), using APKEditor to merge")
                apk_editor = downloader.download_apkeditor()
                merged_apk = input_apk.with_suffix(".apk")
                merged_apk.unlink(missing_ok=True)

                try:
                    utils.run_process([
                        "java", "-jar", str(apk_editor), "m",
                        "-f",
                        "-i", str(input_apk),
                        "-o", str(merged_apk)
                    ], silent=True, check=True)
                    input_apk.unlink(missing_ok=True)
                    input_apk = merged_apk
                except Exception as e:
                    logging.warning(f"APKEditor merge failed ({e}); checking if file can be used as standalone APK")
                    if input_apk.exists():
                        target_apk.unlink(missing_ok=True)
                        os.replace(input_apk, target_apk)
                        input_apk = target_apk
            else:
                logging.info(f"Normalizing standalone APK filename to {target_apk.name}")
                if input_apk != target_apk:
                    target_apk.unlink(missing_ok=True)
                    os.replace(input_apk, target_apk)
                    input_apk = target_apk

            if not input_apk.exists():
                logging.error("Processed APK file not found")
                raise RuntimeError("Processed APK file not found")

            # Clean up filename: remove build number like (1575420) and -1575420.
            # Only strip 6+ digit build-number tokens so legitimate short version
            # segments (e.g. "app-2_0") are not mangled.
            clean_name = re.sub(r'\(\d+\)', '', input_apk.name)  # Remove (1575420)
            clean_name = re.sub(r'-\d{6,}_', '_', clean_name)  # Remove -1575420_ -> _
            if clean_name != input_apk.name:
                clean_apk = input_apk.with_name(clean_name)
                clean_apk.unlink(missing_ok=True)
                os.replace(input_apk, clean_apk)
                input_apk = clean_apk

            logging.info(f"Normalized APK file: {input_apk}")
        elif preserve_bundle_signature:
            logging.info("Passing the untouched TeraBox bundle to Morphe to preserve its base APK signature")

        preserve_source_signature = app_name == "proton-mail" or preserve_bundle_signature
        skip_locale_slimming = getenv("SKIP_LOCALE_SLIMMING", "").strip().lower() in {
            "1", "true", "yes", "on"
        }
        if preserve_source_signature:
            logging.info("Skipping locale slimming for Proton Mail to preserve its source signature")
        elif skip_locale_slimming:
            logging.info("Skipping locale slimming as requested")
        else:
            # Slim translated resources before applying the arm64 CPU filter.
            apk_editor = downloader.download_apkeditor()
            keep_locales = [
                locale.strip()
                for locale in getenv("KEEP_LOCALES", "en").split(",")
                if locale.strip()
            ]
            try:
                utils.slim_apk_locales(input_apk, apk_editor, keep_locales)
            except Exception:
                input_apk.unlink(missing_ok=True)
                raise

        # --- ARCHITECTURE-SPECIFIC PROCESSING ---
        logging.info(f"Optimizing APK for arm64-v8a CPU target...")
        if preserve_source_signature:
            logging.info("Skipping pre-patch ABI stripping for Proton Mail to preserve its source signature")
        else:
            utils.strip_non_arm64_libraries(input_apk)

        # Final ABI guard: never ship a build whose native libraries do not
        # cover the architecture in its label. (2026-10-30: "universal" X and
        # Reddit builds merged from a single armeabi-v7a variant would not
        # install on 64-bit-only devices.) Failing the attempt is correct;
        # the store keeps serving the previous good build.
        merged_abis = utils.download_abis(input_apk)
        if merged_abis:
            if arch == "universal" and "arm64-v8a" not in merged_abis:
                logging.error(
                    f"Universal build for {app_name} v{version} contains only "
                    f"{sorted(merged_abis)} native libraries; refusing to ship "
                    f"a build that 64-bit-only devices cannot install"
                )
                downloader.record_rejected_abis(merged_abis)
                input_apk.unlink(missing_ok=True)
                continue
            if arch != "universal" and arch not in merged_abis:
                logging.error(
                    f"Build for {app_name} v{version} contains only "
                    f"{sorted(merged_abis)} native libraries, not {arch}; "
                    f"refusing to ship it under the {arch} label"
                )
                downloader.record_rejected_abis(merged_abis)
                input_apk.unlink(missing_ok=True)
                continue

        # Validate APK integrity (safety net: downloads were already validated,
        # but bundle merging / arch stripping can corrupt the file).
        # Note: Only check integrity here, NOT signature. Merged bundles are
        # unsigned (APKEditor doesn't sign); the APK gets signed after patching.
        logging.info("Checking APK integrity...")
        input_apk = utils.ensure_usable_apk(
            input_apk,
            app_name,
            version or "",
            require_signature=False,
        )
        if input_apk is None:
            logging.error(f"APK for {app_name} v{version} is corrupt and could not be repaired; skipping this app")
            continue

        # Include architecture in output filename
        output_apk = Path(f"{app_name}-{arch}-patch-v{version}.apk")

        cli_output = None
        try:
            # USE DIFFERENT COMMANDS BASED ON SOURCE TYPE
            if no_patches:
                logging.info("📦 Skipping patch CLI (no-patch slim build); preparing APK for signing...")
                output_apk.unlink(missing_ok=True)
                os.replace(input_apk, output_apk)
            elif is_morphe:
                logging.info("🔧 Using Morphe patching system...")
                morphe_cmd = [
                    "java", "-jar", str(cli),
                    "patch",
                ]
                for patch_bundle in patch_bundles:
                    morphe_cmd.extend([
                        "--patches", str(patch_bundle),
                        *exclude_patches, *include_patches,
                    ])
                if app_name == "amazon-india" and source == "amazon-india-combined":
                    morphe_cmd.extend(["-f", "--continue-on-error"])
                morphe_cmd.extend([
                    "--out", str(output_apk), str(input_apk),
                ])
                cli_output = utils.run_process(morphe_cmd, capture=True, stream=True)
                if _should_force_build_suffix_match(cli_output, version):
                    logging.info(
                        f"Retrying Morphe patch with -f because APK manifest appends a build suffix to {version}"
                    )
                    output_apk.unlink(missing_ok=True)
                    cli_output = utils.run_process([*morphe_cmd, "-f"], capture=True, stream=True)
            else:
                logging.info("🔧 Using ReVanced patching system...")
                cli_name = Path(cli).name.lower()
                is_revanced_v6_or_newer = (
                    'revanced-cli-6' in cli_name or 'revanced-cli-7' in cli_name or 'revanced-cli-8' in cli_name
                )

                if is_revanced_v6_or_newer:
                    cli_output = utils.run_process([
                        "java", "-jar", str(cli),
                        "patch", "-p", str(patches), "-b",
                        "--out", str(output_apk), str(input_apk),
                        *exclude_patches, *include_patches
                    ], capture=True, stream=True)
                else:
                    cli_output = utils.run_process([
                        "java", "-jar", str(cli),
                        "patch", "--patches", str(patches),
                        "--out", str(output_apk), str(input_apk),
                        *exclude_patches, *include_patches
                    ], capture=True, stream=True)

        except subprocess.CalledProcessError as e:
            # Remove temp input apk; we'll re-download if retrying.
            input_apk.unlink(missing_ok=True)
            output_apk.unlink(missing_ok=True)

            raise

        try:
            utils.strip_non_arm64_libraries(output_apk)
            if not utils.check_apk_integrity(output_apk):
                raise RuntimeError("Patched APK failed integrity validation after ABI filtering")
        except Exception:
            output_apk.unlink(missing_ok=True)
            raise

        if not no_patches:
            rejection = _unpatched_build_reason(cli_output, version)
            if rejection:
                logging.error(f"❌ {rejection}")
                input_apk.unlink(missing_ok=True)
                output_apk.unlink(missing_ok=True)
                return None

        # Patch succeeded -> cleanup input and sign.
        input_apk.unlink(missing_ok=True)

        run_num = getenv("GITHUB_RUN_NUMBER", "").strip()
        build_tag = f"-b{run_num}" if run_num.isdigit() else ""
        signed_apk = Path(f"{app_name}-{arch}-{name}{build_tag}-v{version}.apk")

        apksigner = utils.find_apksigner()
        if not apksigner:
            raise RuntimeError("apksigner not found")

        # --- ARCHITECTURE-SPECIFIC LIB STRIPPING (POST-PATCH, PRE-SIGN) ---
        # Strip excluded ABIs on output_apk after patching succeeds so input_apk
        # retains its stock developer signature for patches that inspect it.
        strip_patterns = {
            "arm64-v8a": ["lib/x86/*", "lib/x86_64/*", "lib/armeabi-v7a/*"],
            "armeabi-v7a": ["lib/x86/*", "lib/x86_64/*", "lib/arm64-v8a/*"],
        }.get(arch, ["lib/x86/*", "lib/x86_64/*"])
        stripped = utils.strip_zip_entries(output_apk, strip_patterns)

        need_align = stripped or no_patches
        if app_name in ("tiktok", "twitter", "x-new", "amazon-india", "google-messages"):
            from src.play_updates import disable_play_store_updates
            disable_play_store_updates(output_apk)
            need_align = True

        if need_align:
            zipalign = shutil.which("zipalign")
            if not zipalign:
                for cand in (
                    Path(apksigner).with_name("zipalign"),
                    Path(apksigner).with_name("zipalign.exe"),
                ):
                    if cand.exists():
                        zipalign = str(cand)
                        break
            if zipalign:
                aligned_apk = output_apk.with_suffix(".aligned.apk")
                utils.run_process([zipalign, "-f", "-P", "16", "4", str(output_apk), str(aligned_apk)])
                aligned_apk.replace(output_apk)
            elif app_name in ("tiktok", "twitter", "x-new"):
                raise RuntimeError("zipalign not found")

        try:
            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--ks", "keystore/public.jks",
                "--ks-pass", "pass:public",
                "--key-pass", "pass:public",
                "--ks-key-alias", "public",
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)
        except Exception as e:
            logging.warning(f"Standard signing failed: {e}")
            logging.info("Trying alternative signing method...")

            utils.run_process([
                str(apksigner), "sign", "--verbose",
                "--min-sdk-version", "21",
                "--ks", "keystore/public.jks",
                "--ks-pass", "pass:public",
                "--key-pass", "pass:public",
                "--ks-key-alias", "public",
                "--in", str(output_apk), "--out", str(signed_apk)
            ], capture=True, stream=True)

        output_apk.unlink(missing_ok=True)
        print(f"✅ APK built: {signed_apk.name}")
        return str(signed_apk)

    # The selected version could not be built.
    return None

def _build_arches_with_fallback(app_name: str, source: str, arches: list[str]) -> list[str]:
    """Build the requested architectures, degrading to the next best ABI on failure.

    Every app follows the same preference order: universal -> arm64-v8a ->
    armeabi-v7a. If a requested target cannot be produced (typically because the
    only downloadable APK for that version is a lower-ABI split), the next best
    ABI is attempted instead of shipping the lower-ABI build as "universal" or
    failing outright. Once a target in a fallback chain succeeds, the chain
    stops: a universal build that degrades to arm64-v8a does not also produce
    an armeabi-v7a APK. Explicitly requested architectures are still all built
    (for example an app configured for both arm64-v8a and armeabi-v7a).
    """
    downloader.clear_rejected_abis()
    built_apks: list[str] = []
    attempted: set[str] = set()

    for requested in arches:
        chain = [downloader.normalize_arch(requested), *downloader.fallback_arches(requested)]
        for arch in chain:
            if arch in attempted:
                continue
            attempted.add(arch)
            logging.info(f"🔨 Building {app_name} for {arch} architecture...")
            # A raised error means the APK was produced but patching/merging
            # failed; retrying another ABI would re-download the same app build
            # and fail the same way. Only a None return (no usable download for
            # this ABI) is worth retrying with the next ABI.
            apk_path = run_build(app_name, source, arch)
            if apk_path:
                built_apks.append(apk_path)
                print(f"✅ Built {arch} version: {Path(apk_path).name}")
                break
            further = [a for a in downloader.fallback_arches(arch) if a not in attempted]
            if further:
                logging.warning(
                    f"{arch} build for {app_name} produced no APK; falling back to "
                    f"{', '.join(further)} (preference: {' -> '.join(downloader.ARCH_PRIORITY)})"
                )
    return built_apks


def resolve_build_arches(app_name: str, source: str, arch_config: list, requested: str = "") -> list[str]:
    """Decide which architectures to build for one (app, source).

    ``arch-config.json`` is the build plan; a manual run may still ask for a
    specific architecture. When it asks for one the app is not configured for
    (the manual workflow defaults to ``universal``), the configured set wins:
    publishing an unplanned architecture adds a release asset the planner never
    tracks, i.e. a duplicate of the app that is never updated or pruned.
    """
    configured = None
    for config in arch_config or []:
        if config.get("app_name") == app_name and config.get("source") == source:
            configured = config.get("arches") or ["universal"]
            break

    requested = (requested or "").strip()
    if requested and configured:
        known = {downloader.normalize_arch(a) for a in configured}
        if downloader.normalize_arch(requested) in known:
            return [requested]
        logging.warning(
            f"{app_name}/{source} is configured for {configured}, not {requested!r}; "
            f"building {configured} instead so the release stays consistent with "
            f"the build plan"
        )
        return configured
    if requested:
        return [requested]
    return configured or ["universal"]


def _skip_reason(exc: Exception) -> str:
    """Explain why an app cannot be built without blaming the pipeline."""
    if isinstance(exc, downloader.UpstreamUnavailableError):
        return f"the exact build the patches target is not available on any reachable mirror: {exc}"
    return f"the patch source does not support this app: {exc}"


def _strict_builds() -> bool:
    """True when a skipped app must fail the job (manual runs, PR checks)."""
    return (getenv("STRICT_BUILD") or "").strip().lower() in ("1", "true", "yes")


_SKIPPED = False


def _was_skipped() -> bool:
    return _SKIPPED


def _build_or_skip(app_name: str, source: str, arches: list[str]) -> list[str]:
    """Build, or report an unfixable upstream gap without failing the run.

    A patch author naming a build no mirror serves, or a patch source that
    stopped supporting an app, is not a pipeline defect: the previous APK stays
    published and the run continues. Scheduled builds therefore warn and skip;
    manual runs set STRICT_BUILD so the job still goes red when you are watching.
    """
    global _SKIPPED
    try:
        return _build_arches_with_fallback(app_name, source, arches)
    except (downloader.UpstreamUnavailableError, downloader.UnknownPatchCompatibilityError) as exc:
        if _strict_builds():
            raise
        _SKIPPED = True
        logging.warning("=" * 70)
        logging.warning(f"⚠️ SKIPPED {app_name} ({source}): {_skip_reason(exc)}")
        logging.warning(
            "The previously published APK stays in the release; nothing was "
            "replaced. This clears up when the mirror publishes that build or "
            "the patch source targets an available one."
        )
        logging.warning("=" * 70)
        return []


def main():
    app_name = getenv("APP_NAME")
    source = getenv("SOURCE")

    if not app_name or not source:
        logging.error("APP_NAME and SOURCE environment variables must be set")
        exit(1)

    requested_arch = _normalize_build_arch(getenv("ARCH"))
    source_arch = _normalize_source_arch(getenv("APK_ARCH") or getenv("ARCH"))
    arches = [requested_arch]

    # Always prefer a single optimized arm64-v8a build. The previous multi-arch
    # config is intentionally ignored to keep output size and compatibility
    # focused on the target device ABI.
    built_apks = []
    for arch in arches:
        logging.info(
            f"🔨 Building {app_name} for {arch}; downloading {source_arch} source APK..."
        )
        apk_path = run_build(app_name, source, arch, source_arch)
        if apk_path:
            built_apks.append(apk_path)
            print(f"✅ Built {arch} version: {Path(apk_path).name}")

    print(f"\n🎯 Built {len(built_apks)} APK(s) for {app_name}:")
    for apk in built_apks:
        print(f"  📱 {Path(apk).name}")
    if not built_apks and not _was_skipped():
        logging.error(f"❌ No APKs built for {app_name}; failing the job.")
        exit(1)


if __name__ == "__main__":
    main()
