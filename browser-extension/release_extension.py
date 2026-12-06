"""Build + sign an extension release for the one-click in-extension updater.

    # once per machine that publishes releases: create the signing key and put
    # its PUBLIC half into the extension (update-config.js) and the backend
    # (backend/extension_release_public_key.txt, used to check uploads)
    python release_extension.py init-key --ext tool-hub-autologin-updater-test
    # the key is stored ENCRYPTED: builds ask for its passphrase (or read
    # RMW_SIGNING_PASSPHRASE). A key made before that: encrypt it once with
    python release_extension.py encrypt-key

    # every release: raise "version" in manifest.json, then
    python release_extension.py build --ext tool-hub-autologin-updater-test --notes "Fixes Freepik logout"
    # -> release-output/version.json + release-output/extension.zip
    # -> upload both in the dashboard: Admin Queue -> Extension Versions -> Publish release

    # emergency rollback: download the good old release from Release history,
    # then re-sign it under a version HIGHER than the bad one and upload as usual
    python release_extension.py rollback --zip rmw-tool-hub-extension-0.1.95.zip --version 0.1.97

The build writes extension.zip (manifest.json at the top) and version.json
(version, size, sha256, ECDSA P-256 signature). Once uploaded, the backend
stores them and serves them to every extension. The extension refuses any zip whose signature does
not match the public key it carries, so the PRIVATE key is what makes a
release trusted: it stays outside the repo (default ~/.rmw-extension-signing/)
and must never be committed or uploaded. Lose it = make a new one with
init-key --force and ship that extension version by hand once.

Run with the backend venv's Python (it has the `cryptography` package).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

DEFAULT_KEY = Path.home() / ".rmw-extension-signing" / "private_key.pem"
DEFAULT_OUT = Path(__file__).resolve().parent / "release-output"
BACKEND_PUBLIC_KEY = Path(__file__).resolve().parents[1] / "backend" / "extension_release_public_key.txt"
EXCLUDE_DIRS = {"tests", "__pycache__", ".git", "node_modules"}
EXCLUDE_SUFFIXES = {".zip", ".pem", ".pyc"}
EXCLUDE_NAMES = {".DS_Store", "Thumbs.db"}
CONFIG_TEMPLATE = """// Written by browser-extension/release_extension.py (init-key). Do not edit by hand.
// The PUBLIC half of the release signing key: update.js refuses any update
// whose signature does not match it. Safe to commit.
globalThis.RMW_UPDATE_CONFIG = {{
  publicKey: '{public_key}',
  releasePath: '/api/extension-release',
}};
"""


PASSPHRASE_ENV = "RMW_SIGNING_PASSPHRASE"
MIN_PASSPHRASE = 12


def _passphrase(confirm: bool = False) -> bytes:
    """LEAK-007 (round 10): the signing key is stored encrypted with this passphrase -
    from RMW_SIGNING_PASSPHRASE (scripted builds) or typed at a hidden prompt."""
    import getpass
    import os

    value = os.environ.get(PASSPHRASE_ENV)
    if value is None:
        value = getpass.getpass("Signing key passphrase: ")
        if confirm and getpass.getpass("Repeat the passphrase: ") != value:
            sys.exit("The two passphrases differ - nothing was written.")
    if confirm and len(value) < MIN_PASSPHRASE:
        sys.exit(f"Use a passphrase of at least {MIN_PASSPHRASE} characters.")
    return value.encode("utf-8")


def _write_encrypted_key(path: Path, key: ec.EllipticCurvePrivateKey, passphrase: bytes) -> None:
    import os

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.BestAvailableEncryption(passphrase)))
    try:
        os.chmod(tmp, 0o600)  # owner-only where the OS supports it (no-op on Windows ACLs)
    except OSError:
        pass
    tmp.replace(path)


def _load_key(path: Path) -> ec.EllipticCurvePrivateKey:
    if not path.exists():
        sys.exit(f"No signing key at {path}. Run: python release_extension.py init-key --ext <extension folder>")
    data = path.read_bytes()
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except TypeError:  # encrypted (LEAK-007) - the normal case for keys made since round 10
        try:
            return serialization.load_pem_private_key(data, password=_passphrase())
        except ValueError:
            sys.exit("Wrong passphrase for the signing key.")
    print(f"WARNING: {path} is not encrypted - anyone who copies it can sign releases. "
          f"Run: python release_extension.py encrypt-key", file=sys.stderr)
    return key


def encrypt_key(args) -> None:
    """LEAK-007 (round 10): encrypt an existing plain signing key in place. The public half
    does not change, so published releases and installed extensions keep verifying."""
    key_path = Path(args.key).expanduser()
    if not key_path.exists():
        sys.exit(f"No signing key at {key_path}.")
    try:
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except TypeError:
        sys.exit(f"{key_path} is already encrypted - nothing to do.")
    _write_encrypted_key(key_path, key, _passphrase(confirm=True))
    print(f"Encrypted {key_path}. Builds now ask for the passphrase (or read {PASSPHRASE_ENV}).")


def _public_b64(key: ec.EllipticCurvePrivateKey) -> str:
    spki = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(spki).decode()


def init_key(args) -> None:
    key_path = Path(args.key).expanduser()
    if key_path.exists() and not args.force:
        key = _load_key(key_path)
        print(f"Using the existing signing key {key_path}")
    else:
        key = ec.generate_private_key(ec.SECP256R1())
        # LEAK-007 (round 10): written encrypted, never as a plain PEM.
        _write_encrypted_key(key_path, key, _passphrase(confirm=True))
        print(f"Created a new signing key: {key_path}  (encrypted; keep it private, never commit it)")
    config = Path(args.ext) / "update-config.js"
    config.write_text(CONFIG_TEMPLATE.format(public_key=_public_b64(key)), encoding="utf-8")
    print(f"Wrote the public key into {config}")
    BACKEND_PUBLIC_KEY.write_text(_public_b64(key) + "\n", encoding="utf-8")
    print(f"Wrote the public key into {BACKEND_PUBLIC_KEY} (the server checks uploads with it - commit + deploy it)")


def _release_files(ext: Path):
    for path in sorted(ext.rglob("*")):
        rel = path.relative_to(ext)
        if path.is_dir() or any(part in EXCLUDE_DIRS for part in rel.parts):
            continue
        if path.suffix.lower() in EXCLUDE_SUFFIXES or path.name in EXCLUDE_NAMES:
            continue
        yield rel.as_posix(), path


def _version_tuple(value: str):
    return tuple(int(part) if part.isdigit() else 0 for part in f"{value}".split("."))


# SEC-061 (round 10): the SEC-001 fix sat in the code while the released zip still had the
# old wildcard trust. A release now refuses any script that trusts a whole hosting domain
# (the old DASHBOARD_HOST_SUFFIXES list or a bare '.onrender.com' / '.workers.dev' suffix).
# Exact host names (task-dashboard-xxxx.onrender.com) are fine.
_WILDCARD_TRUST = re.compile(r"DASHBOARD_HOST_SUFFIXES|['\"`]\.(?:onrender\.com|workers\.dev|vercel\.app|netlify\.app)['\"`]")


def _wildcard_trust_problems(ext: Path) -> list:
    problems = []
    for rel, path in _release_files(ext):
        if not rel.endswith(".js"):
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            code = line.split("//", 1)[0]  # comments may mention the old rule
            if _WILDCARD_TRUST.search(code):
                problems.append(f"{rel}:{number}: {line.strip()[:120]}")
    return problems


def build(args) -> None:
    ext, out = Path(args.ext), Path(args.out)
    manifest = json.loads((ext / "manifest.json").read_text(encoding="utf-8"))
    version = manifest["version"]
    if not (ext / "update-config.js").exists():
        sys.exit("update-config.js is missing - run init-key first.")
    previous = out / "version.json"
    if previous.exists() and not args.allow_same:
        old = json.loads(previous.read_text(encoding="utf-8")).get("version", "0")
        if _version_tuple(version) <= _version_tuple(old):
            sys.exit(f"manifest.json version {version} is not newer than the last release {old}. Raise it first.")

    problems = _wildcard_trust_problems(ext)
    if problems:
        sys.exit("Refusing to build: these files still trust a whole hosting domain "
                 "(SEC-001 - anyone can create a page there):\n  " + "\n  ".join(problems))

    buffer = io.BytesIO()
    count = 0
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for rel, path in _release_files(ext):
            zf.write(path, rel)
            count += 1
    data = buffer.getvalue()

    key = _load_key(Path(args.key).expanduser())
    der = key.sign(data, ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    signature = base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()   # WebCrypto's raw r||s

    out.mkdir(parents=True, exist_ok=True)
    (out / "extension.zip").write_bytes(data)
    info = {
        "version": version,
        "name": manifest.get("name"),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "signature": signature,
        "releasedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "notes": args.notes or "",
        "files": count,
    }
    (out / "version.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(f"Release {version}: {count} files, {len(data) // 1024} KB, signed.")
    print("Now upload BOTH files in the dashboard (Admin Queue -> Extension Versions -> Publish release):")
    print(f"    {(out / 'version.json').resolve()}")
    print(f"    {(out / 'extension.zip').resolve()}")


def _sign(data: bytes, key: ec.EllipticCurvePrivateKey) -> str:
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return base64.b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).decode()   # WebCrypto's raw r||s


def rollback(args) -> None:
    """Emergency rollback: re-sign an OLD release under a NEW, higher version.

    Extensions only ever install a version newer than their own, so serving
    the old zip again would not reach browsers already on the bad release.
    This takes an archived zip (Admin Queue -> Extension Versions -> Release
    history -> Download), changes only the version in its manifest.json, signs
    it and writes the usual version.json + extension.zip to upload."""
    source, out, new_version = Path(args.zip).expanduser(), Path(args.out), f"{args.version}".strip()
    if not source.is_file():
        sys.exit(f"No zip at {source}. Download the old release from the dashboard first.")
    try:
        archive = zipfile.ZipFile(source)
    except zipfile.BadZipFile:
        sys.exit(f"{source} is not a valid zip file.")
    names = archive.namelist()
    manifests = sorted((n for n in names if n == "manifest.json" or n.endswith("/manifest.json")), key=len)
    if not manifests:
        sys.exit("That zip has no manifest.json - it is not an extension release.")
    manifest_name = manifests[0]
    manifest_text = archive.read(manifest_name).decode("utf-8")
    manifest = json.loads(manifest_text)
    old_version = f"{manifest.get('version') or ''}"
    if not new_version or _version_tuple(new_version) <= _version_tuple(old_version):
        sys.exit(f"--version {new_version} must be higher than the old release's own version {old_version}.")
    previous = out / "version.json"
    if previous.exists():
        last = json.loads(previous.read_text(encoding="utf-8")).get("version", "0")
        if _version_tuple(new_version) <= _version_tuple(last):
            sys.exit(f"--version {new_version} is not newer than the last release built here ({last}). "
                     "It must be higher than the version people have now, or their browsers will ignore it.")

    # Change ONLY the version string; every other file stays byte-identical.
    pattern = re.compile(r'("version"\s*:\s*")' + re.escape(old_version) + '"')
    new_manifest_text, replaced = pattern.subn(lambda m: f'{m.group(1)}{new_version}"', manifest_text, count=1)
    if not replaced or json.loads(new_manifest_text).get("version") != new_version:
        sys.exit("Could not change the version inside manifest.json.")

    key = _load_key(Path(args.key).expanduser())
    config_name = manifest_name[: -len("manifest.json")] + "update-config.js"
    if config_name in names:
        found = re.search(r"publicKey:\s*'([^']+)'", archive.read(config_name).decode("utf-8", "replace"))
        if found and found.group(1) != _public_b64(key):
            print("WARNING: the old release carries a different public key than your signing key. Browsers that "
                  "roll back to it will NOT be able to verify later updates. Continue only if you know why.")

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for info in archive.infolist():
            if info.is_dir():
                continue
            payload = new_manifest_text.encode("utf-8") if info.filename == manifest_name else archive.read(info)
            zf.writestr(info.filename, payload)
    data = buffer.getvalue()

    out.mkdir(parents=True, exist_ok=True)
    (out / "extension.zip").write_bytes(data)
    notes = args.notes or f"Rollback: same code as {old_version}"
    info = {
        "version": new_version,
        "name": manifest.get("name"),
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "signature": _sign(data, key),
        "releasedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "notes": notes,
        "files": sum(1 for i in archive.infolist() if not i.is_dir()),
        "rollbackOf": old_version,
    }
    (out / "version.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    print(f"Rollback release {new_version} = the code of {old_version} ({info['files']} files, {len(data) // 1024} KB), signed.")
    print("Now upload BOTH files in the dashboard (Admin Queue -> Extension Versions -> Publish release):")
    print(f"    {(out / 'version.json').resolve()}")
    print(f"    {(out / 'extension.zip').resolve()}")
    print(f"Before your NEXT normal release, set manifest.json \"version\" in the source folder higher than {new_version}.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init-key", help="create the signing key and write its public half into the extension")
    p.add_argument("--ext", required=True)
    p.add_argument("--key", default=str(DEFAULT_KEY))
    p.add_argument("--force", action="store_true", help="replace an existing key (old releases stop verifying)")
    p.set_defaults(run=init_key)
    p = sub.add_parser("encrypt-key", help="encrypt an existing plain signing key with a passphrase (same public key)")
    p.add_argument("--key", default=str(DEFAULT_KEY))
    p.set_defaults(run=encrypt_key)
    p = sub.add_parser("build", help="zip + sign the extension and write version.json")
    p.add_argument("--ext", required=True)
    p.add_argument("--out", default=str(DEFAULT_OUT), help="where to write the two files (default: release-output/)")
    p.add_argument("--key", default=str(DEFAULT_KEY))
    p.add_argument("--notes", default="")
    p.add_argument("--allow-same", action="store_true", help="rebuild the current version (testing)")
    p.set_defaults(run=build)
    p = sub.add_parser("rollback", help="re-sign an old release (downloaded zip) under a new, higher version")
    p.add_argument("--zip", required=True, help="the old release zip, downloaded from Release history")
    p.add_argument("--version", required=True, help="the new version number, higher than every published one")
    p.add_argument("--out", default=str(DEFAULT_OUT))
    p.add_argument("--key", default=str(DEFAULT_KEY))
    p.add_argument("--notes", default="")
    p.set_defaults(run=rollback)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
