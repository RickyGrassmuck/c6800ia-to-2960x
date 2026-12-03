"""Patches for the web Device Manager.

Each patch is a folder in `webui_patches/`:

    webui_patches/<patch-id>/
        patch.json     what to change and which IOS releases it was tested on
        *.js           code the patch adds (referenced from patch.json)

patch.json keys:
    id, summary, description     text shown to the user / written to the report
    tested_versions              IOS versions as `show version` prints them, e.g. "15.2(7)E14"
    marker                       a string present in every file once patched (used to detect
                                 files already patched on the switch; must be a plain word)
    replace                      [{"files": glob relative to html/, "pattern": regex,
                                   "replacement": regex replacement}]
    prepend                      [{"file": file in the patch folder, "to": html-relative file,
                                   "if_missing": "each-changed-file" | "skip"}]
                                 prepended only if `replace` changed something
    expected_files               {version: [html-relative files]}: on a tested version the
                                 patch must change exactly these files, or it's not used

Patches are applied on this PC to the JavaScript inside the firmware tar; the changed
files are copied onto the switch after `archive download-sw` has installed the web UI.
A patch is used automatically only on its tested versions. For other versions the user
has to agree (interactive) or pass --force-webui-patch (non-interactive).
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import tarfile
from dataclasses import dataclass, field

from .switch import SwitchError, cli_path

HERE = os.path.dirname(os.path.abspath(__file__))
PATCH_DIR = os.path.join(HERE, "webui_patches")
TFTP_SUBDIR = "webui-patch"


class WebUIPatchError(Exception):
    pass


@dataclass
class PatchDef:
    id: str
    folder: str
    summary: str
    description: str
    tested_versions: list[str]
    marker: str
    replace: list[dict]
    prepend: list[dict]
    expected_files: dict[str, list[str]]

    def asset(self, name: str) -> str:
        path = os.path.join(self.folder, name)
        if os.path.dirname(os.path.relpath(path, self.folder)) or not os.path.isfile(path):
            raise WebUIPatchError(f"patch {self.id}: missing file {name}")
        with open(path, encoding="utf-8") as f:
            return f.read()


@dataclass
class PatchSet:
    """The patches chosen for one firmware, built into files ready to copy to the switch."""
    patches: list[PatchDef] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)          # html-relative path -> local file
    markers: dict[str, list[str]] = field(default_factory=dict)  # html-relative path -> markers
    untested: list[str] = field(default_factory=list)            # ids applied outside tested_versions

    def tftp_files(self) -> dict[str, str]:
        return {f"{TFTP_SUBDIR}/{rel}": local for rel, local in self.files.items()}


def load_all(patch_dir: str = PATCH_DIR) -> list[PatchDef]:
    out = []
    if not os.path.isdir(patch_dir):
        return out
    for name in sorted(os.listdir(patch_dir)):
        folder = os.path.join(patch_dir, name)
        manifest = os.path.join(folder, "patch.json")
        if not os.path.isfile(manifest):
            continue
        try:
            with open(manifest, encoding="utf-8") as f:
                d = json.load(f)
            desc = d.get("description", "")
            p = PatchDef(id=d["id"], folder=folder, summary=d["summary"],
                         description=" ".join(desc) if isinstance(desc, list) else desc,
                         tested_versions=list(d.get("tested_versions", [])), marker=d["marker"],
                         replace=list(d.get("replace", [])), prepend=list(d.get("prepend", [])),
                         expected_files=dict(d.get("expected_files", {})))
        except (KeyError, ValueError, TypeError) as e:
            raise WebUIPatchError(f"{manifest}: invalid ({e})")
        if not re.fullmatch(r"[A-Za-z0-9_]+", p.marker):
            raise WebUIPatchError(f"{manifest}: marker must be a plain word (it's used in 'more | include')")
        for r in p.replace:
            re.compile(r["pattern"])
        out.append(p)
    return out


def select(version: str, ui, force: bool) -> tuple[list[PatchDef], list[str]]:
    """Decide which patches to use for this IOS version. Returns (patches, untested ids)."""
    chosen, untested = [], []
    for p in load_all():
        if version in p.tested_versions:
            ui.info(f"Web UI patch '{p.id}': tested on {version}. ({p.summary})")
            chosen.append(p)
            continue
        tested = ", ".join(p.tested_versions) or "no versions"
        ui.warn(f"Web UI patch '{p.id}' ({p.summary}) was tested on {tested}, not on {version}. "
                f"Without it the web interface may show a blank page after login.")
        if force:
            ui.info("--force-webui-patch given: trying it anyway (it's only used if it applies cleanly).")
        elif not ui.interactive:
            ui.info("Not using it (pass --force-webui-patch to try it on this version).")
            continue
        elif not ui.yes_no(f"Try patch '{p.id}' on {version} anyway? (Only the web UI's JavaScript "
                           f"files change; the switch itself isn't affected.)", False):
            continue
        chosen.append(p)
        untested.append(p.id)
    return chosen, untested


def _safe_rel(name: str) -> bool:
    return not (name.startswith("/") or ".." in name.split("/"))


def build(patches: list[PatchDef], untested: list[str], tar_path: str, image_base: str,
          version: str, outdir: str, say, warn) -> PatchSet:
    """Apply the patches to the tar's html/*.js and write changed files to outdir."""
    ps = PatchSet(untested=list(untested))
    if not patches:
        return ps
    prefix = f"{image_base}/html/"
    with tarfile.open(tar_path, "r:") as tf:
        members = {}
        for m in tf.getmembers():
            if not (m.isfile() and m.name.startswith(prefix) and _safe_rel(m.name)):
                continue
            rel = m.name[len(prefix):]
            try:
                cli_path(rel, "web UI file")       # these names end up in switch commands
            except SwitchError:
                continue                           # never patched; it can't be copied safely
            members[rel] = m
        if not members:
            warn("This tar has no web UI files; nothing to patch.")
            return ps
        original: dict[str, str] = {}

        def text_of(rel: str) -> str:
            if rel not in original:
                f = tf.extractfile(members[rel])
                if f is None:
                    raise WebUIPatchError(f"can't read html/{rel} from the tar")
                original[rel] = f.read().decode("utf-8", "surrogateescape")
            return original[rel]

        current: dict[str, str] = {}
        markers: dict[str, list[str]] = {}
        for p in patches:
            work: dict[str, str] = {}
            for rule in p.replace:
                rx = re.compile(rule["pattern"])
                pattern = rule.get("files", "*.js")
                for rel in sorted(members):
                    if not fnmatch.fnmatch(rel, pattern):
                        continue
                    before = work.get(rel, current.get(rel) or text_of(rel))
                    after = rx.sub(rule["replacement"], before)
                    if after != before:
                        work[rel] = after
            if not work:
                warn(f"Web UI patch '{p.id}': nothing to change in this release; not used.")
                continue
            for pre in p.prepend:
                code = p.asset(pre["file"])
                try:
                    target = cli_path(pre["to"], f"patch {p.id} 'prepend.to'")
                except SwitchError as e:
                    raise WebUIPatchError(str(e))
                if target in members:
                    work[target] = code + work.get(target, current.get(target) or text_of(target))
                elif pre.get("if_missing", "each-changed-file") == "each-changed-file":
                    for rel in list(work):
                        work[rel] = code + work[rel]
            expected = p.expected_files.get(version)
            if expected is not None and sorted(work) != sorted(expected):
                warn(f"Web UI patch '{p.id}' changed {sorted(work)} but on {version} it should change "
                     f"{sorted(expected)}. This tar differs from the one the patch was tested with; not used.")
                continue
            current.update(work)
            for rel in work:
                markers.setdefault(rel, []).append(p.marker)
            ps.patches.append(p)
            say(f"Web UI patch '{p.id}' prepared: {', '.join(sorted(work))}")

    for rel, text in current.items():
        dst = os.path.join(outdir, TFTP_SUBDIR, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write(text)
        ps.files[rel] = dst
    ps.markers = markers
    ps.untested = [i for i in ps.untested if any(p.id == i for p in ps.patches)]
    return ps


def deploy(sw, ui, pc_ip: str, image_dir: str, ps: PatchSet) -> list[str]:
    """Copy patched files over the installed web UI on the switch (skipping files that are
    already patched) and verify. Returns report lines."""
    html = f"flash:/{image_dir}/html"

    def patched(rel: str) -> bool:
        return all(sw.file_contains(f"{html}/{rel}", m) for m in ps.markers.get(rel, []))

    todo = []
    for rel in sorted(ps.files):
        if patched(rel):
            ui.ok(f"{rel}: already patched")
        else:
            todo.append(rel)
    if todo:
        sw.config(["file prompt quiet"])
        try:
            for rel in todo:
                cli_path(rel, "web UI file")
                r = sw.ios(f"copy tftp://{pc_ip}/{TFTP_SUBDIR}/{rel} {html}/{rel}", timeout=180, check=False,
                           answers=[(r"Destination filename \[[^\]]*\]\? ?$", ""), (r"\[confirm\] ?$", "")])
                if "bytes copied" not in r.output:
                    raise WebUIPatchError(f"copying {rel} to the switch failed:\n{r.output.strip()[-400:]}")
                ui.ok(f"{rel}: patched")
        finally:
            sw.config(["file prompt alert"], check=False)
    bad = [rel for rel in ps.files if not patched(rel)]
    if bad:
        raise WebUIPatchError(f"patch missing on the switch after copying: {', '.join(bad)}")
    lines = []
    for p in ps.patches:
        note = " (NOT tested on this IOS version; applied because you chose to)" if p.id in ps.untested else ""
        lines.append(f"Patch '{p.id}': {p.summary}{note}")
    lines.append(f"Files replaced under {html}/: {', '.join(sorted(ps.files))}")
    return lines
