"""Check bundled scene output or extract the page's single inline script."""
import argparse
import json
from pathlib import Path
import re
import sys


def page_script(page):
    scripts = re.findall(rb"<script\b[^>]*>(.*?)</script\b[^>]*>", page, re.S | re.I)
    if len(scripts) != 1 or re.search(rb"<script\b[^>]*\bsrc\s*=", page, re.I):
        raise ValueError("expected exactly one inline script")
    return scripts[0]


def check_bundle(bundle, metadata):
    # Tripwire for unexpected esbuild output, not a JavaScript sandbox (OPS-814).
    if not 0 < len(bundle) <= 1536 * 1024:
        raise ValueError("scene bundle size")
    outputs = list(metadata["outputs"].values())
    # esbuild reports resolvable imports in this output graph. Computed dynamic
    # imports have no edge, so also reject their syntax below.
    if (len(outputs) != 1 or outputs[0]["imports"]
            or outputs[0]["bytes"] != len(bundle)
            or "createLampScene" not in outputs[0]["exports"]):
        raise ValueError("scene bundle must be one self-contained module")
    if re.search(rb"\bimport\s*\(", bundle):
        raise ValueError("scene bundle dynamic import")
    if re.search(rb"\beval\b|\bFunction\s*\(", bundle):
        raise ValueError("scene bundle code generation")
    if re.search(rb"\bfetch\s*\(|\b(?:XMLHttpRequest|WebSocket|EventSource|Worker|"
                 rb"SharedWorker|importScripts|sendBeacon|RTCPeerConnection)\b", bundle):
        raise ValueError("scene bundle network primitive")
    # This pinned XHTML namespace is a DOM identifier, never a network resource.
    # No network URLs survive in the three 0.180.0 bundle; fail on new ones,
    # including documentation URLs, until they have been explicitly reviewed.
    namespace = b'http://www.w3.org/1999/xhtml'
    for match in re.finditer(rb'''\b(?:https?:|wss?://)[^\s"'`<>\\]*''', bundle, re.I):
        prefix = bundle[max(0, match.start() - 32):match.start()]
        if match[0] != namespace or not prefix.endswith((b'document.createElementNS("', b"document.createElementNS('")):
            raise ValueError("scene bundle unreviewed URL")
    if re.search(rb'''["'`]//''', bundle):
        raise ValueError("scene bundle protocol-relative URL")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--page", type=Path, help="extract an inline page script for node --check")
    args = parser.parse_args()
    if args.page is not None:
        sys.stdout.buffer.write(page_script(args.page.read_bytes()))
    else:
        check_bundle(Path("bundle.js").read_bytes(), json.loads(Path("meta.json").read_text()))
