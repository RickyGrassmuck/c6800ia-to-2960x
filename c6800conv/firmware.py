"""Firmware checks: MD5, extracting the IOS image from the .tar, and building the
web Device Manager patch.

Web UI patch: the Device Manager's JavaScript works out the port count and PoE type
from the model name with `name.split('-')[2]`, which assumes names like
`WS-C2960X-48FPD-L`. On a C6800IA the model is `C6800IA-48FPDR` (only two parts), so the
page crashes and stays blank after login. The patch adds a helper `cdModelSeg()` that
falls back to the first part starting with two digits ("48FPDR"), and rewrites every
`<model>.split('-')[N]` to use it. It is generated from the tar's own files, so it
adapts to other IOS releases.
"""
from __future__ import annotations

import hashlib
import os
import re
import tarfile
from dataclasses import dataclass, field

IMAGE_RE = re.compile(r"^(c2960x-universalk9-mz\.\d{3}-[0-9a-z]+\.[A-Za-z0-9]+)(\.bin)?$")
TAR_RE = re.compile(r"^c2960x-universalk9-tar\.\d{3}-[0-9a-z]+\.[A-Za-z0-9]+\.tar$")

PATCH_RX = re.compile(r"(versionInfo\.ShowVersion\.name|modelNumber)\.split\('-'\)\[([0-9])\]")
PATCH_HELPER = """/* C6800IA patch: model names like "C6800IA-48FPDR" have fewer '-' parts than
   "WS-C2960X-48FPD-L". Return part [idx] if present, else the first part that
   starts with two digits (e.g. "48FPDR"). Unchanged behaviour for normal names. */
function cdModelSeg(name, idx) {
    var p = String(name).split('-');
    if (p[idx] !== undefined) { return p[idx]; }
    for (var i = 0; i < p.length; i++) { if (/^[0-9]{2}/.test(p[i])) { return p[i]; } }
    return p[p.length - 1];
}
"""
HELPER_HOST = "utils/services/commonServices.js"   # loaded on every page: define the helper here


class FirmwareError(Exception):
    pass


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def md5_stream(fobj) -> tuple[str, int]:
    h, n = hashlib.md5(), 0
    for block in iter(lambda: fobj.read(1 << 20), b""):
        h.update(block)
        n += len(block)
    return h.hexdigest(), n


def find_md5_sidecar(path: str) -> str | None:
    """Look for <file>.md5 / <file>.md5sum / <file>.md5.txt containing a 32-hex hash."""
    for ext in (".md5", ".md5sum", ".md5.txt"):
        p = path + ext
        if os.path.isfile(p):
            m = re.search(r"\b[0-9a-fA-F]{32}\b", open(p, errors="replace").read())
            if m:
                return m.group(0).lower()
    return None


def ios_version(image_base: str) -> str:
    """c2960x-universalk9-mz.152-7.E14 -> 15.2(7)E14 (the form `show version` prints)."""
    m = re.search(r"mz\.(\d\d)(\d)-([0-9a-z]+)\.([A-Za-z0-9]+)$", image_base)
    if not m:
        raise FirmwareError(f"can't work out the IOS version from {image_base!r}")
    return f"{m.group(1)}.{m.group(2)}({m.group(3)}){m.group(4)}"


@dataclass
class Firmware:
    source: str                  # the file the user gave
    kind: str                    # "tar" or "bin"
    image_base: str              # c2960x-universalk9-mz.152-7.E14
    version: str                 # 15.2(7)E14
    bin_path: str                # local .bin (extracted from the tar if needed)
    bin_size: int
    bin_md5: str
    tar_path: str | None = None
    tar_size: int = 0
    patches: dict[str, str] = field(default_factory=dict)   # html-relative path -> local patched file

    @property
    def bin_name(self) -> str:
        return self.image_base + ".bin"

    @property
    def image_dir(self) -> str:
        """Directory `archive download-sw` installs into."""
        return self.image_base

    @property
    def tar_name(self) -> str | None:
        return os.path.basename(self.tar_path) if self.tar_path else None


def _safe_rel(name: str) -> bool:
    return not (name.startswith("/") or ".." in name.split("/"))


def load(path: str, workdir: str, expected_md5: str | None, say) -> Firmware:
    """Validate the firmware file and prepare everything the switch will download.
    `say(msg)` reports progress. Raises FirmwareError on problems."""
    path = os.path.abspath(os.path.expanduser(path))
    if not os.path.isfile(path):
        raise FirmwareError(f"{path}: no such file")
    name = os.path.basename(path)

    if expected_md5:
        say(f"Checking MD5 of {name} ...")
        got = md5_file(path)
        if got != expected_md5.lower():
            raise FirmwareError(f"MD5 mismatch for {name}: got {got}, expected {expected_md5}. "
                                f"The download is corrupt or it's a different file.")
        say(f"MD5 matches Cisco's published value ({got}).")

    if name.endswith(".tar"):
        if not TAR_RE.match(name):
            raise FirmwareError(f"{name} doesn't look like a 2960-X IOS tar "
                                f"(expected c2960x-universalk9-tar.<version>.tar)")
        return _load_tar(path, workdir, say)
    if name.endswith(".bin"):
        m = IMAGE_RE.match(name)
        if not m:
            raise FirmwareError(f"{name} doesn't look like a 2960-X IOS image "
                                f"(expected c2960x-universalk9-mz.<version>.bin)")
        base = m.group(1)
        say(f"Computing MD5 of {name} ...")
        return Firmware(source=path, kind="bin", image_base=base, version=ios_version(base),
                        bin_path=path, bin_size=os.path.getsize(path), bin_md5=md5_file(path))
    raise FirmwareError(f"{name}: expected a .tar (recommended) or .bin file")


def _load_tar(path: str, workdir: str, say) -> Firmware:
    fwdir = os.path.join(workdir, "firmware")
    os.makedirs(fwdir, exist_ok=True)
    try:
        tf = tarfile.open(path, "r:")
    except tarfile.TarError as e:
        raise FirmwareError(f"can't read {path} as a tar file: {e}")
    with tf:
        members = {m.name.rstrip("/"): m for m in tf.getmembers()}
        bins = [n for n, m in members.items()
                if m.isfile() and _safe_rel(n) and re.fullmatch(r"([^/]+)/\1\.bin", n)]
        if len(bins) != 1:
            raise FirmwareError(f"{os.path.basename(path)}: expected exactly one <dir>/<dir>.bin "
                                f"inside, found {bins or 'none'}")
        image_base = bins[0].split("/")[0]
        if not IMAGE_RE.match(image_base):
            raise FirmwareError(f"image inside the tar is {image_base}, not a c2960x-universalk9 image")

        bin_local = os.path.join(fwdir, image_base + ".bin")
        member = members[bins[0]]
        if os.path.isfile(bin_local) and os.path.getsize(bin_local) == member.size:
            say(f"Using already-extracted {bin_local}")
            bin_md5 = md5_file(bin_local)
        else:
            say(f"Extracting {image_base}.bin from the tar ...")
            src = tf.extractfile(member)
            h = hashlib.md5()
            with open(bin_local + ".part", "wb") as out:
                for block in iter(lambda: src.read(1 << 20), b""):
                    out.write(block)
                    h.update(block)
            os.replace(bin_local + ".part", bin_local)
            bin_md5 = h.hexdigest()
        say(f"Image {image_base}.bin: {member.size} bytes, MD5 {bin_md5}")

        # --- web UI patch ---------------------------------------------------
        patches: dict[str, str] = {}
        html_prefix = f"{image_base}/html/"
        js = [n for n, m in members.items()
              if m.isfile() and n.startswith(html_prefix) and n.endswith(".js") and _safe_rel(n)]
        changed: dict[str, str] = {}
        for n in js:
            text = tf.extractfile(members[n]).read().decode("utf-8", "surrogateescape")
            new = PATCH_RX.sub(r"cdModelSeg(\1, \2)", text)
            if new != text:
                changed[n[len(html_prefix):]] = new
        if changed:
            host = HELPER_HOST if f"{html_prefix}{HELPER_HOST}" in members else None
            if host and host not in changed:
                changed[host] = tf.extractfile(members[html_prefix + host]).read().decode(
                    "utf-8", "surrogateescape")
            for rel, text in changed.items():
                if host is None or rel == host:   # no common file: define the helper in each file
                    text = PATCH_HELPER + text
                dst = os.path.join(fwdir, "webui-patch", rel)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8", errors="surrogateescape") as f:
                    f.write(text)
                patches[rel] = dst
            say(f"Web UI patch prepared for {len(patches)} file(s): {', '.join(sorted(patches))}")
        elif js:
            say("Web UI: no model-name parsing found in this release's JavaScript; no patch needed.")

    return Firmware(source=path, kind="tar", image_base=image_base, version=ios_version(image_base),
                    bin_path=bin_local, bin_size=member.size, bin_md5=bin_md5,
                    tar_path=path, tar_size=os.path.getsize(path), patches=patches)


def inner_bin_md5(tar_path: str) -> tuple[str, str, int] | None:
    """For a backup tar made with `archive tar /create` (no top-level directory):
    return (member name, md5, size) of the .bin inside."""
    with tarfile.open(tar_path, "r:") as tf:
        for m in tf.getmembers():
            if m.isfile() and m.name.endswith(".bin") and _safe_rel(m.name):
                md5, n = md5_stream(tf.extractfile(m))
                return m.name, md5, n
    return None
