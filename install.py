#!/usr/bin/env python3
"""
Burp MCP Bridge - one-shot installer.

Running `python install.py` sets up everything a new user needs:

1. Installs the official PortSwigger MCP stdio proxy (mcp-proxy-all.jar),
   kept in step with the MCP Server extension published on the Burp BApp Store.
2. Installs the bridge script + proxy jar into ~/.burp-mcp/  (the home
   directory is resolved by Python, so this works on Windows, macOS and
   Linux without hardcoding any paths).
3. Installs the global agent skill into
   ~/.agents/skills/burp-mcp/SKILL.md  (the standard skills location used
   by Freebuff / Claude Code) with the resolved absolute path already
   written inside.

After this, any Freebuff session can use the `burp-mcp` skill from any
workspace folder, connecting to the local Burp MCP Server on
127.0.0.1:9876.

STAYING IN SYNC WITH THE OFFICIAL EXTENSION
-------------------------------------------
The user is expected to install MCP Server from Burp's BApp Store and let it
update itself, so this installer follows the official release channel:

1. It reads the BApp Store page, resolves the current release serial, and
   downloads that .bapp. The archive embeds the exact mcp-proxy-all.jar
   PortSwigger shipped with that extension release; it is extracted and
   installed, so proxy and extension always stay in step.
2. If the BApp Store page or the download is unreachable (or its layout
   changed), it falls back to libs/mcp-proxy-all.jar on the repository's
   main branch and says so.

`python install.py --pinned` keeps the old, fully reproducible behaviour:
download one specific verified commit and enforce its SHA-256, failing loudly
on any mismatch. Use it to reproduce a known-good build.

Whatever channel is used, the installed version and checksum are recorded in
~/.burp-mcp/proxy.installed.json so an update is never silent.

The proxy jar is a third-party artifact (PortSwigger, GPL-3.0). This project
does NOT redistribute it - the installer only downloads it from the official
sources.
"""

import hashlib
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile

JAR_NAME = "mcp-proxy-all.jar"
USER_AGENT = "Mozilla/5.0 (compatible; burp-mcp-bridge-installer)"

# Official release channel: the "MCP Server" BApp from the Burp BApp Store.
# The download URL carries a release serial that changes with every release,
# so it is resolved from the BApp Store page instead of being hardcoded.
BAPP_UUID = "9952290f04ed4f628e624d0aa9dccebc"
BAPP_STORE = f"https://portswigger.net/bappstore/{BAPP_UUID}"
BAPP_DOWNLOAD = f"https://portswigger.net/bappstore/bapps/download/{BAPP_UUID}"

# Fallback channel: the proxy jar committed on PortSwigger's main branch.
MAIN_URL = f"https://raw.githubusercontent.com/PortSwigger/mcp-server/main/libs/{JAR_NAME}"

# Reproducible channel (--pinned). Pinned to the exact commit we verified
# (PortSwigger/mcp-server main, 2026-05-26), checksum verified 2026-08-04.
PROXY_COMMIT = "5f76126409780ecba2b766c7f7388f465c5b5f94"
PINNED_URL = f"https://github.com/PortSwigger/mcp-server/raw/{PROXY_COMMIT}/libs/{JAR_NAME}"
EXPECTED_SHA256 = "b376b860f114f67e8301e50b06760f1edd23dd99e860c3646cbeac144ce7821a"

# Retry policy for flaky connections.
MAX_ATTEMPTS = 5
RETRY_DELAY_SECONDS = 3

# Install locations (standard user-directory conventions, resolved by Python).
HOME = pathlib.Path.home()
BURP_DIR = HOME / ".burp-mcp"
BRIDGE_DST = BURP_DIR / "burp_mcp_bridge.py"
JAR_PATH = BURP_DIR / JAR_NAME
META_PATH = BURP_DIR / "proxy.installed.json"
SKILL_DIR = HOME / ".agents" / "skills" / "burp-mcp"
SKILL_PATH = SKILL_DIR / "SKILL.md"

# Sources inside this repo.
BASE_DIR = pathlib.Path(__file__).resolve().parent
BRIDGE_SRC = BASE_DIR / "burp_mcp_bridge.py"
SKILL_TEMPLATE_SRC = BASE_DIR / "templates" / "burp-mcp" / "SKILL.md"
PLACEHOLDER = "__BURP_MCP_BRIDGE__"
# The exact Python interpreter that ran this installer (e.g. "python" on
# Windows, "python3" on most Linux). Using the full resolved path guarantees
# the skill's commands work on any OS and with any venv - even when the bare
# name would not be found in PATH. Forward slashes keep it shell-safe.
PYTHON_CMD = sys.executable.replace("\\", "/")
# Marker replaced in the skill template (Python portability: see above).
PYTHON_PLACEHOLDER = "__BURP_MCP_PYTHON__"


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, timeout=120):
    tmp = str(dest) + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    os.replace(tmp, dest)


def download_with_retries(url, dest, label="proxy"):
    last_err = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"[*] Downloading {label} from {url} (attempt {attempt}/{MAX_ATTEMPTS})", flush=True)
        try:
            download(url, dest)
            return
        except Exception as e:
            last_err = e
            if os.path.exists(str(dest) + ".part"):
                os.remove(str(dest) + ".part")
            if attempt < MAX_ATTEMPTS:
                print(f"[!] Attempt {attempt} failed: {e}", file=sys.stderr)
                print(f"[!] Retrying in {RETRY_DELAY_SECONDS} seconds...", file=sys.stderr)
                time.sleep(RETRY_DELAY_SECONDS)
    raise last_err


def fetch_text(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def resolve_bapp_serial():
    """Return the release serial of the current MCP Server BApp."""
    page = fetch_text(BAPP_STORE)
    match = re.search(r"bapps/download/%s/(\d+)" % re.escape(BAPP_UUID), page)
    if not match:
        raise RuntimeError("could not find the current download link on the BApp Store page")
    return int(match.group(1))


def parse_manifest(text):
    """Parse a BappManifest.bmf ("Key: Value" lines) into a dict."""
    info = {}
    for line in text.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            info[key.strip().lower()] = value.strip()
    return info


def proxy_from_bapp(dest, workdir, serial):
    """Install the proxy jar embedded in the current official MCP Server release."""
    print(f"[*] Latest MCP Server release on the BApp Store: serial {serial}", flush=True)
    bapp_path = workdir / "mcp-server.bapp"
    download_with_retries(f"{BAPP_DOWNLOAD}/{serial}", bapp_path, label="MCP Server BApp")

    with zipfile.ZipFile(bapp_path) as bapp:
        names = bapp.namelist()
        manifest_name = next((n for n in names if n.endswith(".bmf")), None)
        extension_name = next((n for n in names if n.endswith(".jar")), None)
        if not extension_name:
            raise RuntimeError("no extension jar found inside the .bapp")
        info = parse_manifest(bapp.read(manifest_name).decode("utf-8", "replace")) if manifest_name else {}
        bapp.extract(extension_name, workdir)

    with zipfile.ZipFile(workdir / extension_name) as extension:
        member = next((n for n in extension.namelist() if n.rsplit("/", 1)[-1] == JAR_NAME), None)
        if not member:
            raise RuntimeError(f"{JAR_NAME} is not embedded in {extension_name}")
        data = extension.read(member)

    dest.write_bytes(data)
    return {
        "channel": "bapp",
        "extension_version": info.get("screenversion", "unknown"),
        "bapp_serial": serial,
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def proxy_from_main(dest):
    """Install the proxy jar committed on PortSwigger's main branch."""
    download_with_retries(MAIN_URL, dest, label="proxy jar (GitHub main)")
    return {
        "channel": "github-main",
        "extension_version": "unknown",
        "bapp_serial": None,
        "sha256": sha256_of(dest),
    }


def proxy_pinned(dest):
    """Install the exact verified proxy build (fully reproducible)."""
    if dest.is_file() and sha256_of(dest) == EXPECTED_SHA256:
        print(f"[+] {JAR_NAME} already present and verified against the pinned checksum.", flush=True)
    else:
        download_with_retries(PINNED_URL, dest, label="pinned proxy jar")
        actual = sha256_of(dest)
        if actual != EXPECTED_SHA256:
            dest.unlink(missing_ok=True)
            raise RuntimeError(
                f"checksum mismatch (got {actual}, expected {EXPECTED_SHA256}); file removed"
            )
    return {
        "channel": "pinned",
        "extension_version": "pinned commit " + PROXY_COMMIT[:7],
        "bapp_serial": None,
        "sha256": EXPECTED_SHA256,
    }


def read_meta():
    try:
        return json.loads(META_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def write_meta(meta):
    record = dict(meta)
    record["installed_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    META_PATH.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def latest_proxy(dest, workdir):
    """Keep the proxy in step with the official MCP Server release."""
    previous = read_meta()
    try:
        serial = resolve_bapp_serial()
    except Exception as e:
        print(f"[!] Could not query the BApp Store: {e}", file=sys.stderr)
        print("[!] Falling back to PortSwigger's main branch.", file=sys.stderr)
        return proxy_from_main(dest)

    if (dest.is_file()
            and previous.get("bapp_serial") == serial
            and previous.get("sha256") == sha256_of(dest)):
        print(f"[+] Proxy already in sync with MCP Server release serial {serial}.", flush=True)
        return previous

    try:
        return proxy_from_bapp(dest, workdir, serial)
    except Exception as e:
        print(f"[!] Could not install from the BApp Store: {e}", file=sys.stderr)
        print("[!] Falling back to PortSwigger's main branch.", file=sys.stderr)
        return proxy_from_main(dest)


def report(meta):
    if meta["channel"] == "bapp":
        print(f"[+] Proxy installed from MCP Server {meta['extension_version']} "
              f"(BApp release {meta['bapp_serial']}).", flush=True)
    elif meta["channel"] == "github-main":
        print("[!] Proxy installed from PortSwigger's main branch, not from a BApp Store release.", file=sys.stderr)
        print("[!] It may be newer than the MCP Server version installed in Burp.", file=sys.stderr)
    else:
        print(f"[+] Proxy installed from the pinned commit {PROXY_COMMIT[:7]}.", flush=True)
    print(f"    - SHA-256: {meta['sha256']}", flush=True)
    print(f"    - Record:  {META_PATH}", flush=True)


def install_skill():
    if not SKILL_TEMPLATE_SRC.is_file():
        print(f"[!] Skill template not found: {SKILL_TEMPLATE_SRC}", file=sys.stderr)
        sys.exit(1)
    template = SKILL_TEMPLATE_SRC.read_text(encoding="utf-8")
    # Forward slashes keep the path shell-safe on every OS (bash/cmd/PowerShell).
    bridge_path = str(BRIDGE_DST).replace("\\", "/")
    skill = template.replace(PYTHON_PLACEHOLDER, PYTHON_CMD)
    skill = skill.replace(PLACEHOLDER, bridge_path)
    SKILL_DIR.mkdir(parents=True, exist_ok=True)
    SKILL_PATH.write_text(skill, encoding="utf-8")
    print(f"[+] Skill installed: {SKILL_PATH}", flush=True)


def main():
    pinned = "--pinned" in sys.argv[1:]

    if not shutil.which("java"):
        print("[!] Java not found in PATH. The bridge needs Java to run the proxy jar.", file=sys.stderr)
        sys.exit(1)
    if not BRIDGE_SRC.is_file():
        print(f"[!] burp_mcp_bridge.py not found next to this script: {BRIDGE_SRC}", file=sys.stderr)
        sys.exit(1)

    print(f"[*] Installing into: {BURP_DIR}", flush=True)
    BURP_DIR.mkdir(parents=True, exist_ok=True)

    # 1) Proxy jar (official release by default, or the pinned build).
    with tempfile.TemporaryDirectory() as tmp:
        workdir = pathlib.Path(tmp)
        try:
            meta = proxy_pinned(JAR_PATH) if pinned else latest_proxy(JAR_PATH, workdir)
        except Exception as e:
            print(f"[!] Cannot install the proxy jar: {e}", file=sys.stderr)
            if not pinned:
                print("[!] Check your internet connection and try again.", file=sys.stderr)
            sys.exit(1)
        write_meta(meta)
        report(meta)

    # 2) Bridge script.
    shutil.copy2(BRIDGE_SRC, BRIDGE_DST)
    print(f"[+] Bridge installed: {BRIDGE_DST}", flush=True)

    # 3) Global skill.
    install_skill()

    print("\n[+] Done! The 'burp-mcp' skill is now available globally.", flush=True)
    print(f"    - Bridge + proxy: {BURP_DIR}", flush=True)
    print(f"    - Skill:          {SKILL_PATH}", flush=True)
    print("    Start a Freebuff session in any workspace and ask for Burp Suite help.", flush=True)


if __name__ == "__main__":
    main()
