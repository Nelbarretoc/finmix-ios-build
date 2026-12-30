#!/usr/bin/env python3
"""Manual App Store release helper; no secrets or IPA become public artifacts.

Apple tool contracts, checked 2026-11-03:
https://help.apple.com/xcode/mac/current/en.lproj/deva1f2ab5a2.html
https://developer.apple.com/documentation/technotes/tn3125-inside-code-signing-provisioning-profiles
https://developer.apple.com/documentation/appstoreconnectapi/generating-tokens-for-api-requests
altool 26.40.1 help: https://github.com/Nelbarretoc/finmix-ios-build/actions/runs/41688047289
Runtime xcodebuild/altool help is checked before decoding credentials.
"""

import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import urllib.request
import zipfile

BUNDLE_ID = "com.th3rdgroup.finmix"
REPOSITORY = "Nelbarretoc/finmix-ios-build"
UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
SECRET_NAMES = (
    "APPLE_DISTRIBUTION_P12_BASE64",
    "APPLE_DISTRIBUTION_P12_PASSWORD",
    "APPLE_PROVISIONING_PROFILE_BASE64",
    "APP_STORE_CONNECT_API_KEY_BASE64",
    "APP_STORE_CONNECT_KEY_ID",
    "APP_STORE_CONNECT_ISSUER_ID",
)
NONCOMPILED_EVIDENCE_PATHS = frozenset({
    ".github/scripts/ios-app-store.py",
    ".github/scripts/ios-store-capture.py",
    ".github/workflows/ios-app-store.yml",
    ".github/workflows/ios-store-capture.yml",
    "README.md", "SOURCE_COMMIT", ".gitignore",
})


class ReleaseError(Exception):
    """Messages are deliberately safe for public CI logs."""


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def tool_environment(env=None):
    clean = dict(os.environ if env is None else env)
    # Build tools need neither the original encoded credentials nor CI tokens.
    # Pass only the explicit file paths/arguments needed for each operation.
    for name in (*SECRET_NAMES, "GH_TOKEN", "GITHUB_TOKEN"):
        clean.pop(name, None)
    return clean


def config(env):
    rules = {
        "FINMIX_SOURCE_COMMIT": r"[0-9a-f]{40}",
        "FINMIX_UNSIGNED_RUN_ID": r"[1-9][0-9]{5,19}",
        "FINMIX_APPLE_TEAM_ID": r"[A-Z0-9]{10}",
        "FINMIX_PROFILE_UUID": UUID,
        "FINMIX_BUILD_NUMBER": r"[1-9][0-9]{0,3}",
        "FINMIX_APP_APPLE_ID": r"[1-9][0-9]{5,14}",
        "FINMIX_ASC_PUBLIC_ID": UUID,
        "FINMIX_UPLOAD": r"true|false",
    }
    result = {}
    for name, pattern in rules.items():
        value = env.get(name, "")
        require(bool(re.fullmatch(pattern, value)), f"Invalid release input: {name}")
        result[name] = value
    require(env.get("GITHUB_REPOSITORY") == REPOSITORY, "Unexpected repository")
    require(env.get("GITHUB_REF") == "refs/heads/main", "Release requires main")
    require(env.get("GITHUB_EVENT_NAME") == "workflow_dispatch", "Manual dispatch required")
    require(bool(re.fullmatch(r"[0-9a-f]{40}", env.get("GITHUB_SHA", ""))), "Invalid wrapper commit")
    if result["FINMIX_UPLOAD"] == "true":
        require(env.get("GITHUB_RUN_ATTEMPT") == "1", "Reconcile the previous upload in App Store Connect before a new dispatch; automatic upload reruns are disabled")
    return result


def capture(command, label):
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tool_environment())
    require(result.returncode == 0, f"{label} failed; no secret output was printed")
    return result.stdout


def check_source(cfg):
    require(Path("SOURCE_COMMIT").read_text().strip() == cfg["FINMIX_SOURCE_COMMIT"], "Wrapper does not contain the requested application revision")
    require(capture(["git", "rev-parse", "HEAD"], "Wrapper revision check").decode().strip() == os.environ["GITHUB_SHA"], "Checkout does not match the dispatched wrapper revision")
    capture(["git", "diff", "--exit-code", "--quiet", "HEAD", "--"], "Tracked release input integrity check")


def check_tools(diagnostics=False):
    version = capture(["xcodebuild", "-version"], "Xcode version check").decode()
    match = re.search(r"Xcode (\d+)", version)
    require(match is not None and int(match[1]) >= 27, "Xcode 27 or later is required")
    sdk_version = capture(["xcrun", "--sdk", "iphoneos", "--show-sdk-version"], "iOS SDK version check").decode().strip()
    sdk = re.fullmatch(r"(\d+)(?:\.\d+)*", sdk_version)
    require(sdk is not None and int(sdk[1]) >= 27, "iOS SDK 27 or later is required")
    print(f"iOS SDK {sdk_version}", flush=True)
    help_result = subprocess.run(["xcodebuild", "-help"], capture_output=True, env=tool_environment())
    help_text = (help_result.stdout + help_result.stderr).decode(errors="replace")
    missing = [option for option in ("app-store-connect", "provisioningProfiles", "signingCertificate", "signingStyle", "manageAppVersionAndBuildNumber", "destination", "teamID") if option not in help_text]
    require(not missing, f"Runner xcodebuild help (exit {help_result.returncode}) is missing required export options: {', '.join(missing)}")
    help_result = subprocess.run(["xcrun", "altool", "--help"], capture_output=True, env=tool_environment())
    help_text = (help_result.stdout + help_result.stderr).decode(errors="replace")
    missing = [option for option in ("--upload-package", "--validate-app", "--api-key", "--api-issuer", "--provider-public-id", "--output-format", "API_PRIVATE_KEYS_DIR") if not re.search(r"(?<![\w-])" + re.escape(option) + r"(?![\w-])", help_text)]
    if missing and diagnostics:
        # Only the fixed, unauthenticated help command may be printed. Never
        # reuse this path for signing, validation, upload or credential errors.
        credential_names = (*SECRET_NAMES, "API_PRIVATE_KEYS_DIR", "GH_TOKEN", "GITHUB_TOKEN")
        if not any(os.environ.get(name) for name in credential_names):
            print(f"Installed xcrun altool --help (exit {help_result.returncode}; no authentication supplied):", flush=True)
            print(help_text, flush=True)
        else:
            print("Installed altool help is not printed in a credential-bearing environment.", flush=True)
    require(help_result.returncode == 0 and not missing, f"Runner altool help (exit {help_result.returncode}) is missing required upload options: {', '.join(missing)}")
    manual = capture(["man", "-P", "cat", "codesign"], "Installed codesign documentation")
    manual = re.sub(r".\x08", "", manual.decode(errors="replace"))
    require("--entitlements" in manual and "--xml" in manual, "Runner codesign does not document XML entitlement output")


def validate_unsigned_run(run, expected_id, now):
    require(str(run.get("id")) == expected_id, "Unsigned evidence run ID does not match")
    require(run.get("repository", {}).get("full_name") == REPOSITORY and run.get("head_repository", {}).get("full_name") == REPOSITORY, "Unsigned evidence belongs to another repository or fork")
    require(run.get("path") == ".github/workflows/ios-build.yml" and run.get("head_branch") == "main" and run.get("event") in ("push", "workflow_dispatch"), "Unsigned evidence must be the main unsigned workflow, not a pull request")
    require(run.get("status") == "completed" and run.get("conclusion") == "success", "Selected unsigned workflow has not succeeded")
    sha = run.get("head_sha", "")
    require(bool(re.fullmatch(r"[0-9a-f]{40}", sha)), "Unsigned evidence has an invalid wrapper revision")
    try:
        created = dt.datetime.fromisoformat(run.get("created_at", "").replace("Z", "+00:00"))
        age = (now - created).total_seconds()
    except (TypeError, ValueError):
        raise ReleaseError("Unsigned evidence has an invalid timestamp") from None
    require(0 <= age <= 86400, "Unsigned evidence must have started within the last 24 hours")
    return sha


def compiled_inputs(revision):
    require(bool(re.fullmatch(r"[0-9a-f]{40}", revision)), "Invalid compiled input revision")
    raw = capture(["git", "ls-tree", "-r", "-z", "--full-tree", revision], "Complete compiled input tree lookup")
    result = {}
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, blob = metadata.decode("ascii").split(" ")
        path = path.decode("utf-8")
        require(bool(re.fullmatch(r"[0-7]{6}", mode)) and kind in ("blob", "commit") and bool(re.fullmatch(r"[0-9a-f]{40}", blob)), "Invalid compiled input tree entry")
        require(path not in result, "Duplicate compiled input path")
        if path not in NONCOMPILED_EVIDENCE_PATHS:
            result[path] = (mode, kind, blob)
    required = {"package.json", "package-lock.json", "capacitor.config.json", ".github/workflows/ios-build.yml", "ios/App/App.xcodeproj/project.pbxproj", "ios/App/App/Info.plist", "dist-native/index.html"}
    require(required.issubset(result), "Compiled input tree is missing required app or build files")
    return result


def compiled_input_digest(entries):
    return hashlib.sha256(json.dumps(entries, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def compare_compiled_inputs(baseline, current):
    require(baseline == current, "Compiled application inputs or unsigned workflow differ from the successful evidence run; run the unsigned workflow again")
    return compiled_input_digest(current)


def check_unsigned(cfg):
    token = os.environ.get("GH_TOKEN", "")
    require(bool(token), "GitHub read token is missing")
    url = f"https://api.github.com/repos/{REPOSITORY}/actions/runs/{cfg['FINMIX_UNSIGNED_RUN_ID']}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
    with urllib.request.urlopen(request, timeout=30) as response:
        run = json.load(response)
    baseline = validate_unsigned_run(run, cfg["FINMIX_UNSIGNED_RUN_ID"], dt.datetime.now(dt.timezone.utc))
    require(not capture(["git", "status", "--porcelain", "--untracked-files=all"], "Release checkout cleanliness check").strip(), "Release checkout has unreviewed changes")
    if baseline != os.environ["GITHUB_SHA"]:
        capture(["git", "fetch", "--no-tags", "--depth=1", f"https://github.com/{REPOSITORY}.git", baseline], "Verified unsigned revision fetch")
    require(capture(["git", "rev-parse", f"{baseline}^{{commit}}"], "Unsigned commit identity check").decode().strip() == baseline, "Fetched unsigned revision does not match")
    digest = compare_compiled_inputs(compiled_inputs(baseline), compiled_inputs(os.environ["GITHUB_SHA"]))
    proof = {"runId": cfg["FINMIX_UNSIGNED_RUN_ID"], "baselineWrapperCommit": baseline, "releaseWrapperCommit": os.environ["GITHUB_SHA"], "sourceCommit": cfg["FINMIX_SOURCE_COMMIT"], "compiledInputDigest": digest}
    (workspace().parent / "finmix-unsigned-evidence.json").write_text(json.dumps(proof) + "\n")
    return proof


def validate_profile(profile, cfg, now):
    team = cfg["FINMIX_APPLE_TEAM_ID"]
    require(profile.get("UUID", "").lower() == cfg["FINMIX_PROFILE_UUID"].lower(), "Provisioning profile UUID does not match")
    require(profile.get("TeamIdentifier") == [team], "Provisioning profile belongs to another team")
    expiry = profile.get("ExpirationDate")
    require(isinstance(expiry, dt.datetime), "Provisioning profile has no valid expiry")
    require(expiry.replace(tzinfo=dt.timezone.utc) > now, "Provisioning profile is expired")
    entitlements = profile.get("Entitlements", {})
    require(entitlements.get("application-identifier") == f"{team}.{BUNDLE_ID}", "Provisioning profile does not match the exact FinMix bundle")
    require(entitlements.get("com.apple.developer.team-identifier") == team, "Provisioning entitlement team mismatch")
    require(entitlements.get("get-task-allow") is False, "Development provisioning profile is not allowed")
    require(not profile.get("ProvisionedDevices") and not profile.get("ProvisionsAllDevices"), "An App Store distribution profile is required")
    require(entitlements.get("beta-reports-active") is True, "Provisioning profile is not enabled for App Store/TestFlight distribution")
    domains = entitlements.get("com.apple.developer.associated-domains", [])
    require("*" in domains or "applinks:finmix.th3rdgroup.com" in domains, "Profile is missing FinMix Associated Domains capability")
    certs = profile.get("DeveloperCertificates", [])
    require(bool(certs) and all(isinstance(cert, bytes) for cert in certs), "Provisioning profile has no signing certificates")
    return {hashlib.sha1(cert).hexdigest().upper() for cert in certs}


def select_identity(output, allowed, team):
    matches = [(digest.upper(), name) for digest, name in re.findall(r'([0-9A-Fa-f]{40}) "([^"\n]+)"', output) if digest.upper() in allowed and name.startswith("Apple Distribution:") and name.endswith(f"({team})")]
    require(len(matches) == 1, "Exactly one valid matching Apple Distribution identity is required")
    return matches[0][0]


def export_options(cfg, identity):
    return {
        "method": "app-store-connect",
        "destination": "export",
        "teamID": cfg["FINMIX_APPLE_TEAM_ID"],
        "signingStyle": "manual",
        "signingCertificate": identity,
        "provisioningProfiles": {BUNDLE_ID: cfg["FINMIX_PROFILE_UUID"]},
        "manageAppVersionAndBuildNumber": False,
    }


def signing_settings(cfg, identity, keychain):
    # Only the App Release target consumes these variables. Standard signing
    # settings on the command line would also override dependency frameworks.
    return [
        "FINMIX_SIGNING_STYLE=Manual",
        f"FINMIX_SIGNING_TEAM={cfg['FINMIX_APPLE_TEAM_ID']}",
        f"FINMIX_SIGNING_IDENTITY={identity}",
        f"FINMIX_SIGNING_PROFILE={cfg['FINMIX_PROFILE_UUID']}",
        f"CURRENT_PROJECT_VERSION={cfg['FINMIX_BUILD_NUMBER']}",
        f"OTHER_CODE_SIGN_FLAGS=--keychain {keychain}",
    ]


def validate_build_settings(targets, cfg, identity):
    apps = [target for target in targets if target.get("target") == "App"]
    require(len(apps) == 1, "Expected exactly one App build target")
    expected = {
        "PRODUCT_BUNDLE_IDENTIFIER": BUNDLE_ID,
        "CODE_SIGN_STYLE": "Manual",
        "CODE_SIGN_IDENTITY": identity,
        "DEVELOPMENT_TEAM": cfg["FINMIX_APPLE_TEAM_ID"],
        "PROVISIONING_PROFILE_SPECIFIER": cfg["FINMIX_PROFILE_UUID"],
    }
    settings = apps[0].get("buildSettings", {})
    require(all(settings.get(key) == value for key, value in expected.items()), "App signing settings did not resolve to the verified identity and profile")
    for target in targets:
        if target.get("target") != "App":
            require(not target.get("buildSettings", {}).get("PROVISIONING_PROFILE_SPECIFIER"), "App provisioning profile leaked into a dependency target")


def apple_command(operation, ipa, cfg, key_id, issuer_id):
    require(operation in ("--validate-app", "--upload-package"), "Unsupported App Store operation")
    # altool 26 reads the already verified bundle/version from the IPA itself.
    return ["xcrun", "altool", operation, str(ipa), "--provider-public-id", cfg["FINMIX_ASC_PUBLIC_ID"], "--api-key", key_id, "--api-issuer", issuer_id, "--output-format", "json"]


def verify_apple_app(cfg, key_path, key_id, issuer_id):
    # One read-only, two-minute scoped token. Neither token nor response is logged.
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")

    path = f"/v1/apps/{cfg['FINMIX_APP_APPLE_ID']}"
    now = int(dt.datetime.now(dt.timezone.utc).timestamp())
    header = {"alg": "ES256", "kid": key_id, "typ": "JWT"}
    claims = {"iss": issuer_id, "iat": now, "exp": now + 120, "aud": "appstoreconnect-v1", "scope": [f"GET {path}"]}
    unsigned = b".".join(encode(json.dumps(value, separators=(",", ":")).encode()) for value in (header, claims))
    # Node 24 is already installed by this workflow. Its built-in crypto emits
    # JWT's P1363 signature directly, without custom ASN.1 conversion or a package.
    signer = "const fs=require('node:fs'),crypto=require('node:crypto');process.stdout.write(crypto.sign('sha256',fs.readFileSync(0),{key:fs.readFileSync(process.argv[1]),dsaEncoding:'ieee-p1363'}));"
    signed = subprocess.run(["node", "-e", signer, str(key_path)], input=unsigned, capture_output=True, env=tool_environment())
    require(signed.returncode == 0 and len(signed.stdout) == 64, "App identity token signing failed; no sensitive output was printed")
    token = (unsigned + b"." + encode(signed.stdout)).decode()
    request = urllib.request.Request("https://api.appstoreconnect.apple.com" + path, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response).get("data", {})
        require(data.get("type") == "apps" and data.get("id") == cfg["FINMIX_APP_APPLE_ID"] and data.get("attributes", {}).get("bundleId") == BUNDLE_ID, "App Store app ID does not match the verified FinMix bundle")
    except ReleaseError:
        raise
    except Exception:
        raise ReleaseError("App Store app identity lookup failed; no sensitive response was printed") from None


def workspace():
    root = Path(os.environ.get("RUNNER_TEMP", ""))
    require(root.is_absolute() and root.is_dir(), "Valid runner temporary directory required")
    return root / "finmix-app-store-private"


def profile_directories():
    # Xcode 16+ uses Developer/Xcode/UserData; see Apple DTS thread 812538.
    # Keep the legacy location only for cleanup of an interrupted older helper.
    return (
        Path.home() / "Library/Developer/Xcode/UserData/Provisioning Profiles",
        Path.home() / "Library/MobileDevice/Provisioning Profiles",
    )


def cleanup():
    private = workspace()
    if not private.exists():
        return
    require(not private.is_symlink(), "Unexpected temporary workspace link")
    saved = {}
    failure = None
    try:
        state = private / "cleanup.json"
        if state.exists():
            try:
                saved = json.loads(state.read_text())
            except (ValueError, OSError):
                failure = "Interrupted cleanup state; runner teardown still required"
        # Remove only links into this exact temporary workspace, even if the
        # preceding process was interrupted before saving its cleanup metadata.
        for directory in profile_directories():
            if directory.exists():
                for link in directory.glob("*.mobileprovision"):
                    if link.is_symlink() and link.resolve() == private / "profile.mobileprovision":
                        link.unlink()
        keychain = private / "signing.keychain-db"
        if keychain.exists():
            subprocess.run(["security", "delete-keychain", str(keychain)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=tool_environment())
        if "previous_keychains" in saved:
            result = subprocess.run(["security", "list-keychains", "-d", "user", "-s", *saved["previous_keychains"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=tool_environment())
            if result.returncode != 0:
                failure = "Failed to restore runner keychain search list"
    finally:
        shutil.rmtree(private)
    require(failure is None, failure)


def run_private(command, label, private, env=None):
    # Security/Apple output can include credential material or customer data.
    # Discard it instead of persisting a diagnostic log, even temporarily.
    result = subprocess.run(
        command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env=tool_environment(env),
    )
    require(
        result.returncode == 0,
        f"{label} failed (exit {result.returncode}); sensitive tool output is discarded",
    )


def validate_bundle_entitlements(entitlements, cfg):
    require(entitlements.get("application-identifier") == f"{cfg['FINMIX_APPLE_TEAM_ID']}.{BUNDLE_ID}", "Signed app belongs to another team or bundle")
    require(entitlements.get("com.apple.developer.team-identifier") == cfg["FINMIX_APPLE_TEAM_ID"], "Signed app team mismatch")
    require(entitlements.get("get-task-allow") is not True, "Signed app allows debugging")
    require(entitlements.get("com.apple.developer.associated-domains") == ["applinks:finmix.th3rdgroup.com"], "Signed app must contain the exact FinMix Associated Domains entitlement")


def verify_privacy_manifests(app):
    manifests = (
        (Path("ios/App/App/PrivacyInfo.xcprivacy"), "PrivacyInfo.xcprivacy"),
        (Path("node_modules/@capacitor/ios/Capacitor/Capacitor/PrivacyInfo.xcprivacy"), "Frameworks/Capacitor.framework/PrivacyInfo.xcprivacy"),
        (Path("node_modules/@capacitor/ios/CapacitorCordova/CapacitorCordova/PrivacyInfo.xcprivacy"), "Frameworks/Cordova.framework/PrivacyInfo.xcprivacy"),
    )
    for source, relative in manifests:
        bundled = app / relative
        require(source.is_file() and bundled.is_file(), "Signed app is missing a required privacy manifest")
        require(plistlib.loads(source.read_bytes()) == plistlib.loads(bundled.read_bytes()), "Signed app privacy declaration differs from its reviewed source")


def verify_release_executable(app, info):
    name = info.get("CFBundleExecutable", "")
    require(isinstance(name, str) and name not in ("", ".", "..") and Path(name).name == name, "Signed app has an invalid executable name")
    executable = app / name
    require(executable.is_file() and not executable.is_symlink(), "Signed app executable is missing or linked")
    content = executable.read_bytes()
    require(all(marker not in content for marker in (b"FINMIX_DEBUG_CAPTURE_HARNESS_V1", b"NativeCaptureHarness")), "Signed app contains a debug capture harness")


def verify_photo_permissions(app, info):
    keys = ("NSCameraUsageDescription", "NSPhotoLibraryUsageDescription", "NSPhotoLibraryAddUsageDescription")
    source = Path("ios/App/App/Info.plist")
    require(source.is_file(), "Reviewed app permission plist is missing")
    expected = plistlib.loads(source.read_bytes())
    for key in keys:
        value = expected.get(key)
        require(isinstance(value, str) and bool(value.strip()) and info.get(key) == value, "Signed app photo permission differs from its reviewed source")
    for language in ("en", "es"):
        relative = f"{language}.lproj/InfoPlist.strings"
        source, bundled = Path("ios/App/App") / relative, app / relative
        require(source.is_file() and bundled.is_file(), "Signed app is missing a required localized photo permission resource")
        # Xcode may compile .strings to binary plist; plutil accepts both the
        # reviewed text source and compiled resource without changing either.
        expected = plistlib.loads(capture(["plutil", "-convert", "xml1", "-o", "-", str(source)], "Reviewed localized app permission decoding"))
        actual = plistlib.loads(capture(["plutil", "-convert", "xml1", "-o", "-", str(bundled)], "Bundled localized app permission decoding"))
        for key in keys:
            value = expected.get(key)
            require(isinstance(value, str) and bool(value.strip()) and actual.get(key) == value, "Signed app localized photo permission differs from its reviewed source")


def verify_bundle(app, cfg, private):
    info = plistlib.loads((app / "Info.plist").read_bytes())
    require(info.get("CFBundleIdentifier") == BUNDLE_ID, "Signed bundle ID mismatch")
    require(str(info.get("CFBundleVersion")) == cfg["FINMIX_BUILD_NUMBER"], "Signed build number mismatch")
    require(info.get("ITSAppUsesNonExemptEncryption") is False, "Signed app encryption declaration is missing or differs from the reviewed OS-only configuration")
    version = info.get("CFBundleShortVersionString", "")
    require(bool(re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version)), "Invalid signed app version")
    sdk = re.fullmatch(r"iphoneos(\d+)(?:\.\d+)*", str(info.get("DTSDKName", "")))
    require(sdk is not None and int(sdk[1]) >= 27, "Signed app must use iOS SDK 27 or later")
    verify_release_executable(app, info)
    verify_photo_permissions(app, info)
    run_private(["codesign", "--verify", "--deep", "--strict", str(app)], "verify-signature", private)
    entitlements = plistlib.loads(capture(["codesign", "--display", "--entitlements", "-", "--xml", str(app)], "Signed entitlement check"))
    validate_bundle_entitlements(entitlements, cfg)
    verify_privacy_manifests(app)
    count = 0
    for source in Path("dist-native").rglob("*"):
        if source.is_file():
            bundled = app / "public" / source.relative_to("dist-native")
            require(bundled.is_file() and hashlib.sha256(source.read_bytes()).digest() == hashlib.sha256(bundled.read_bytes()).digest(), "Signed app web assets differ from the tested wrapper")
            count += 1
    require(count > 0, "No frozen native assets found")
    return version, count, sdk[0]


def release(cfg):
    for name in SECRET_NAMES:
        require(bool(os.environ.get(name)), f"Missing existing GitHub secret: {name}")
    key_id = os.environ["APP_STORE_CONNECT_KEY_ID"]
    issuer_id = os.environ["APP_STORE_CONNECT_ISSUER_ID"]
    require(bool(re.fullmatch(r"[A-Z0-9]{10}", key_id)), "Invalid API key ID")
    require(bool(re.fullmatch(UUID, issuer_id)), "Invalid API issuer ID")
    check_source(cfg)
    evidence = json.loads((workspace().parent / "finmix-unsigned-evidence.json").read_text())
    require(evidence.get("releaseWrapperCommit") == os.environ["GITHUB_SHA"] and evidence.get("sourceCommit") == cfg["FINMIX_SOURCE_COMMIT"] and evidence.get("runId") == cfg["FINMIX_UNSIGNED_RUN_ID"], "Unsigned build evidence does not match this release")
    require(evidence.get("compiledInputDigest") == compiled_input_digest(compiled_inputs(os.environ["GITHUB_SHA"])), "Release compiled inputs changed after verification")
    private = workspace()
    require(not private.exists(), "Signing workspace already exists; cleanup is required")
    os.umask(0o077)
    private.mkdir(mode=0o700)
    saved = {}
    result_path = private.parent / "finmix-app-store-result.json"
    result = {"sourceCommit": cfg["FINMIX_SOURCE_COMMIT"], "wrapperCommit": os.environ["GITHUB_SHA"], "bundleId": BUNDLE_ID, "buildNumber": cfg["FINMIX_BUILD_NUMBER"], "unsignedEvidence": evidence, "signedVerified": False, "appleValidation": "not_attempted", "upload": "not_attempted", "appStoreAvailable": False}

    def record():
        result_path.write_text(json.dumps(result, indent=2) + "\n")

    def save_cleanup():
        pending = private / "cleanup.pending.json"
        pending.write_text(json.dumps(saved))
        pending.replace(private / "cleanup.json")

    def decode(name, target):
        try:
            target.write_bytes(base64.b64decode("".join(os.environ[name].split()), validate=True))
        except Exception:
            raise ReleaseError(f"Invalid encoded credential: {name}") from None

    record()
    try:
        decode("APPLE_DISTRIBUTION_P12_BASE64", private / "distribution.p12")
        decode("APPLE_PROVISIONING_PROFILE_BASE64", private / "profile.mobileprovision")
        keys = private / "private_keys"
        keys.mkdir(mode=0o700)
        decode("APP_STORE_CONNECT_API_KEY_BASE64", keys / f"AuthKey_{key_id}.p8")
        run_private(["openssl", "pkey", "-in", str(keys / f"AuthKey_{key_id}.p8"), "-check", "-noout"], "api-key-check", private)
        verify_apple_app(cfg, keys / f"AuthKey_{key_id}.p8", key_id, issuer_id)
        result["appleAppIdentity"] = "verified"
        record()
        profile = plistlib.loads(capture(["security", "cms", "-D", "-i", str(private / "profile.mobileprovision")], "Provisioning profile decoding"))
        allowed = validate_profile(profile, cfg, dt.datetime.now(dt.timezone.utc))
        cfg = {**cfg, "FINMIX_PROFILE_UUID": profile["UUID"]}
        saved["previous_keychains"] = shlex.split(capture(["security", "list-keychains", "-d", "user"], "Keychain search list capture").decode())
        save_cleanup()
        keychain = private / "signing.keychain-db"
        password = secrets.token_urlsafe(32)
        run_private(["security", "create-keychain", "-p", password, str(keychain)], "create-keychain", private)
        saved["keychain_created"] = True
        save_cleanup()
        run_private(["security", "set-keychain-settings", "-lut", "3600", str(keychain)], "keychain-settings", private)
        run_private(["security", "unlock-keychain", "-p", password, str(keychain)], "unlock-keychain", private)
        run_private(["security", "import", str(private / "distribution.p12"), "-k", str(keychain), "-P", os.environ["APPLE_DISTRIBUTION_P12_PASSWORD"], "-T", "/usr/bin/codesign", "-T", "/usr/bin/security"], "import-certificate", private)
        run_private(["security", "set-key-partition-list", "-S", "apple-tool:,apple:,codesign:", "-s", "-k", password, str(keychain)], "keychain-partitions", private)
        run_private(["security", "list-keychains", "-d", "user", "-s", str(keychain), *saved["previous_keychains"]], "keychain-search", private)
        identity = select_identity(capture(["security", "find-identity", "-v", "-p", "codesigning", str(keychain)], "Signing identity check").decode(), allowed, cfg["FINMIX_APPLE_TEAM_ID"])
        profile_dir = profile_directories()[0]
        profile_dir.mkdir(parents=True, exist_ok=True)
        profile_link = profile_dir / f"{profile['UUID']}.mobileprovision"
        require(not profile_link.exists() and not profile_link.is_symlink(), "Provisioning profile already exists on this runner")
        saved["profile_link"] = str(profile_link)
        save_cleanup()
        profile_link.symlink_to(private / "profile.mobileprovision")
        archive = private / "FinMix.xcarchive"
        build = [
            "xcodebuild", "-project", "ios/App/App.xcodeproj", "-scheme", "App",
            "-configuration", "Release", "-sdk", "iphoneos",
            "-destination", "generic/platform=iOS",
            "-derivedDataPath", str(private / "DerivedData"),
            *signing_settings(cfg, identity, keychain),
        ]
        resolved = json.loads(capture([*build, "-showBuildSettings", "-json"], "Resolved app signing settings"))
        validate_build_settings(resolved, cfg, identity)
        run_private([*build, "-archivePath", str(archive), "archive"], "archive", private)
        signed_app = verify_bundle(archive / "Products/Applications/App.app", cfg, private)
        options = private / "ExportOptions.plist"
        options.write_bytes(plistlib.dumps(export_options(cfg, identity)))
        export = private / "export"
        run_private(["xcodebuild", "-exportArchive", "-archivePath", str(archive), "-exportPath", str(export), "-exportOptionsPlist", str(options)], "export", private)
        ipas = list(export.glob("*.ipa"))
        require(len(ipas) == 1, "Expected exactly one exported IPA")
        ipa = ipas[0]
        with zipfile.ZipFile(ipa) as package:
            require(all(not name.startswith("/") and ".." not in Path(name).parts for name in package.namelist()), "Invalid IPA archive paths")
        unpacked = private / "verify-ipa"
        run_private(["ditto", "-x", "-k", str(ipa), str(unpacked)], "unpack-ipa", private)
        apps = list((unpacked / "Payload").glob("*.app"))
        require(len(apps) == 1, "Expected exactly one app in exported IPA")
        require(verify_bundle(apps[0], cfg, private) == signed_app, "Exported IPA metadata mismatch")
        version, count, sdk_name = signed_app
        result.update({"signedVerified": True, "version": version, "iosSdk": sdk_name, "matchedNativeFiles": count, "ipaSha256": hashlib.sha256(ipa.read_bytes()).hexdigest()})
        record()
        upload_env = {**os.environ, "API_PRIVATE_KEYS_DIR": str(keys)}
        run_private(apple_command("--validate-app", ipa, cfg, key_id, issuer_id), "apple-validation", private, upload_env)
        result["appleValidation"] = "passed"
        record()
        if cfg["FINMIX_UPLOAD"] == "true":
            result["upload"] = "attempted_outcome_unknown"
            record()
            run_private(apple_command("--upload-package", ipa, cfg, key_id, issuer_id), "apple-upload", private, upload_env)
            result["upload"] = "uploaded_for_processing"
            record()
        print("Signed IPA verified and Apple validation passed. " + ("Upload accepted for processing; TestFlight and App Store release are not confirmed." if cfg["FINMIX_UPLOAD"] == "true" else "Upload was not requested; private IPA is removed after validation."))
    finally:
        cleanup()


def main():
    try:
        command = sys.argv[1] if len(sys.argv) == 2 else ""
        if command == "cleanup":
            cleanup()
            return 0
        if command == "tools":
            check_tools(diagnostics=True)
            print("Installed Apple archive, export and upload tool options verified; nothing was signed or uploaded.")
            return 0
        cfg = config(os.environ)
        if command == "check":
            check_source(cfg)
            evidence = check_unsigned(cfg)
            check_tools()
            print(f"Reviewed source, equivalent compiled inputs from unsigned run {evidence['runId']}, and Apple tooling verified.")
        elif command == "release":
            release(cfg)
        else:
            raise ReleaseError("Expected check, release or cleanup")
        return 0
    except ReleaseError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"::error::App Store release stopped ({type(error).__name__}); sensitive exception details are not printed", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
