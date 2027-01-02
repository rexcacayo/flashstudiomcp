r"""
Slicer MCP - slice with YOUR OrcaSlicer or Flash Studio and YOUR user presets from any MCP client.

- Uses the command line that ships with the slicer. No modified build needed.
- Works with your *user* presets (the ones that inherit from system presets). Orca's CLI only
  resolves that inheritance for presets inside its data dir, so the server keeps a private
  working copy (system bundles + your user presets) and refreshes it before every slice.
  Your real slicer folder is never written to.
- Never overwrites files: saved outputs get _2, _3... suffixes.

Configuration (environment variables, all optional):
  ORCA_MCP_SLICER          "orcaslicer" (default) or "flashstudio" (Flashforge's fork)
  ORCA_MCP_ORCA_EXE        path to orca-slicer(.exe) / OrcaSlicer.app binary  (auto-detected)
  ORCA_MCP_ORCA_DATA       OrcaSlicer data dir                                 (auto-detected)
  ORCA_MCP_DEFAULT_PRINTER default printer preset name or part of it           (first user printer)
  ORCA_MCP_WORKDIR         private working dir                                 (per-user cache)
  ORCA_MCP_TIMEOUT_MIN     max minutes per model                               (30)
"""

import csv
import datetime as _dt
import fnmatch
import glob
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from mcp.server.fastmcp import FastMCP

__version__ = "1.3.4"
KINDS = ("machine", "process", "filament")


# ------------------------------------------------------------------ configuration
def _env(name, default=""):
    v = os.environ.get("ORCA_MCP_" + name, "").strip()
    # unresolved ${user_config.x} placeholders from a bundle count as empty
    return default if (not v or v.startswith("${")) else v


def flash():
    return _env("SLICER", "orcaslicer").lower().replace(" ", "").startswith("flash")


APP = "Flash Studio" if flash() else "OrcaSlicer"


def orca_exe():
    v = _env("ORCA_EXE")
    if v:
        return json.loads(v) if v.startswith("[") else [v]
    cands = []
    s = platform.system()
    if s == "Windows":
        for base in (os.environ.get("ProgramFiles", r"C:\Program Files"),
                     os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if flash():
                cands += [os.path.join(base, "Flashforge", "Flash Studio Desktop", "flash studio.exe"),
                          os.path.join(base, "Flashforge", "Orca-Flashforge", "orca-flashforge.exe"),
                          os.path.join(base, "Orca-Flashforge", "orca-flashforge.exe")]
            else:
                cands += [os.path.join(base, "OrcaSlicer", "orca-slicer.exe")]
    elif flash():
        pass  # only the Windows build is auto-detected: set ORCA_MCP_ORCA_EXE
    elif s == "Darwin":
        cands += ["/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer",
                  os.path.expanduser("~/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer")]
    else:
        cands += [shutil.which("orca-slicer") or "", shutil.which("OrcaSlicer") or "",
                  "/usr/bin/orca-slicer", "/opt/OrcaSlicer/AppRun"]
    for c in cands:
        if c and os.path.isfile(c):
            return [c]
    raise RuntimeError(f"{APP} not found. Set ORCA_MCP_ORCA_EXE to its executable.")


def orca_data():
    v = _env("ORCA_DATA")
    if v:
        return v
    s = platform.system()
    folder = "Orca-Flashforge" if flash() else "OrcaSlicer"
    if s == "Windows":
        return os.path.join(os.environ.get("APPDATA", ""), folder)
    if s == "Darwin":
        return os.path.join(os.path.expanduser("~/Library/Application Support"), folder)
    return os.path.join(os.path.expanduser("~/.config"), folder)


def workdir():
    v = _env("WORKDIR")
    if v:
        return v
    if platform.system() == "Windows":
        return os.path.join(os.environ.get("LOCALAPPDATA", tempfile.gettempdir()), "flashstudio-mcp" if flash() else "orca-mcp")
    return os.path.expanduser("~/.cache/flashstudio-mcp" if flash() else "~/.cache/orca-mcp")


def _timeout():
    try:
        return int(_env("TIMEOUT_MIN", "30")) * 60
    except ValueError:
        return 1800


# Windows: a crash of the hidden slicer process must not pop up the "has stopped working" dialog.
# Child processes inherit the error mode of this process.
if os.name == "nt":
    try:
        import ctypes
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    except Exception:
        pass

_CRASH_CODES = {3221225477: "0xC0000005 (access violation)", -1073741819: "0xC0000005 (access violation)",
                3221226505: "0xC0000409 (stack buffer overrun)", -1073740791: "0xC0000409 (stack buffer overrun)",
                3221225725: "0xC00000FD (stack overflow)", -1073741571: "0xC00000FD (stack overflow)"}


def crash_note(r):
    """Message when the slicer closed because of an internal crash (not a model error)."""
    c = _CRASH_CODES.get(getattr(r, "returncode", None))
    return f"{APP} crashed internally ({c})" if c else ""


def _run(cmd, timeout):
    flags = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
    r = subprocess.run(cmd, capture_output=True, text=True, errors="ignore",
                       timeout=timeout, creationflags=flags)
    if (r.returncode != 0 and platform.system() == "Linux" and "xvfb-run" not in cmd[0]
            and shutil.which("xvfb-run") and not os.environ.get("DISPLAY")):
        r = subprocess.run(["xvfb-run", "-a"] + cmd, capture_output=True, text=True,
                           errors="ignore", timeout=timeout)
    return r


# ------------------------------------------------------------------ presets
def user_dir():
    base = os.path.join(orca_data(), "user")
    if not os.path.isdir(base):
        raise RuntimeError(f"No {APP} user presets found in {base}")
    best = None
    for d in os.listdir(base):
        p = os.path.join(base, d)
        if os.path.isdir(os.path.join(p, "machine")):
            n = sum(len(os.listdir(os.path.join(p, k))) for k in KINDS if os.path.isdir(os.path.join(p, k)))
            if not best or n > best[0]:
                best = (n, p)
    if not best:
        raise RuntimeError(f"No user printer presets in {base}. Create one in {APP} first.")
    return best[1]


def _load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def presets():
    u = user_dir()
    out = {k: {} for k in KINDS}
    for k in KINDS:
        d = os.path.join(u, k)
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            if f.lower().endswith(".json"):
                try:
                    j = _load(os.path.join(d, f))
                except Exception:
                    continue
                out[k][j.get("name") or f[:-5]] = j
    return out


def _nozzle(name):
    m = re.search(r"(\d\.\d+)\s*(?:mm\s*)?nozzle|nozzle\s*(\d\.\d+)", name or "", re.I)
    return (m.group(1) or m.group(2)) if m else None


_SYS = {}


def _system(kind, name):
    """System preset by name (user presets inherit from these)."""
    key = (orca_data(), kind)
    if key not in _SYS:
        _SYS[key] = {os.path.splitext(os.path.basename(p))[0]: p for p in glob.glob(
            os.path.join(key[0], "system", "*", kind, "**", "*.json"), recursive=True)}
    p = _SYS[key].get(name)
    try:
        return _load(p) if p else {}
    except Exception:
        return {}


def nozzles(printer, pdata=None):
    """Nozzle diameter of every head, head 1 first. One item on single-head printers."""
    d = pdata if pdata is not None else presets()["machine"].get(printer, {})
    for _ in range(8):
        v = d.get("nozzle_diameter")
        if v:
            return [f"{float(x):g}" for x in (v if isinstance(v, list) else str(v).split(","))]
        if not d.get("inherits"):
            break
        d = _system("machine", d["inherits"])
    n = _nozzle(printer)
    return [f"{float(n):g}"] if n else []


def pick_head(printer, pdata, filament, head=0):
    """Head (1-based) that prints a filament preset: the asked one, or the first whose nozzle
    is the one the filament preset was tuned for."""
    nz = nozzles(printer, pdata)
    if len(nz) < 2:
        return 1, nz
    want = _nozzle(filament)
    want = f"{float(want):g}" if want else None
    if head:
        if not 1 <= int(head) <= len(nz):
            raise ValueError(f"{printer} has heads 1 to {len(nz)}.")
        if want and nz[int(head) - 1] != want:
            raise ValueError(f"Head {head} has a {nz[int(head) - 1]} nozzle and '{filament}' is tuned for {want}.")
        return int(head), nz
    if want:
        if want not in nz:
            raise ValueError(f"'{filament}' is tuned for a {want} nozzle and {printer} has {', '.join(nz)}.")
        return nz.index(want) + 1, nz
    return 1, nz


def compatible(preset, printer, pdata):
    """Is a process/filament preset usable with this printer?"""
    cp = preset.get("compatible_printers") or []
    if isinstance(cp, str):
        cp = [cp]
    if cp:
        return printer in cp or pdata.get("inherits", "") in cp
    mine = _nozzle(preset.get("name", ""))
    nz = nozzles(printer, pdata)
    if nz and mine:
        return f"{float(mine):g}" in nz
    # neither: go by the printers its parent system preset was made for
    d = preset
    for _ in range(8):
        if not d.get("inherits"):
            return True
        d = _system("process", d["inherits"]) or _system("filament", d["inherits"])
        if d.get("compatible_printers"):
            return pdata.get("inherits", "") in d["compatible_printers"]
    return True


def find(kind, text, allp, printer=None):
    names = list(allp[kind])
    if text in allp[kind]:
        return text
    words = text.lower().split()
    hits = [n for n in names if all(w in n.lower() for w in words)]
    if printer and kind != "machine" and len(hits) > 1:
        pd = allp["machine"].get(printer, {})
        h2 = [n for n in hits if compatible(allp[kind][n], printer, pd)]
        hits = h2 or hits
        # several left: prefer the ones that name this very printer over those shared by its base model
        h3 = [n for n in hits if printer in (allp[kind][n].get("compatible_printers") or [])]
        hits = h3 or hits
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise ValueError(f"No {kind} preset matches '{text}'. Use list_profiles.")
    if kind == "machine":
        # 'AD5M Pro 0.4' also matching '... @MULTIPLEMATERIALS': take the plainest name
        return min(hits, key=lambda n: (len(n), n))
    raise ValueError(f"'{text}' matches several {kind} presets: " + "; ".join(sorted(hits)[:12]))


def _settings_path():
    return os.path.join(workdir(), "settings.json")


def _settings():
    try:
        return _load(_settings_path())
    except Exception:
        return {}


def _save_settings(d):
    os.makedirs(workdir(), exist_ok=True)
    with open(_settings_path(), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def active_printer(allp=None):
    """Explicitly chosen (set_printer) > configured default > plainest user printer."""
    allp = allp or presets()
    if not allp["machine"]:
        raise RuntimeError(f"No user printer presets. Create one in {APP} first.")
    chosen = _settings().get("active_printer")
    if chosen in allp["machine"]:
        return chosen, "set_printer"
    dp = _env("DEFAULT_PRINTER")
    if dp:
        try:
            return find("machine", dp, allp), "default_printer setting"
        except ValueError:
            pass
    return min(allp["machine"], key=lambda n: (len(n), n)), "automatic"


def choose(printer=None, process=None, filament=None):
    allp = presets()
    m = find("machine", printer, allp) if printer else active_printer(allp)[0]
    md = allp["machine"][m]
    if process:
        p = find("process", process, allp, m)
    else:
        p = md.get("default_print_profile")
        if p not in allp["process"]:
            cands = [n for n in allp["process"] if compatible(allp["process"][n], m, md)]
            if not cands:
                raise ValueError(f"Say which process preset to use (no user process preset for {m}).")
            p = sorted(cands)[0]
    if filament:
        f = find("filament", filament, allp, m)
    else:
        f = (md.get("default_filament_profile") or [None])[0]
        if f not in allp["filament"]:
            cands = [n for n in allp["filament"] if compatible(allp["filament"][n], m, md)]
            if not cands:
                raise ValueError(f"Say which filament preset to use (no user filament preset for {m}).")
            f = sorted(cands)[0]
    return m, p, f


def sync():
    """Private data dir: system bundles + user presets under user/default."""
    wd = os.path.join(workdir(), "orca_data")
    src = os.path.join(orca_data(), "system")
    dst = os.path.join(wd, "system")
    os.makedirs(dst, exist_ok=True)
    if os.path.isdir(src):
        for root, _, files in os.walk(src):
            rel = os.path.relpath(root, src)
            for f in files:
                s = os.path.join(root, f)
                d = os.path.join(dst, rel, f)
                if not os.path.exists(d) or os.path.getmtime(s) > os.path.getmtime(d) \
                        or os.path.getsize(s) != os.path.getsize(d):
                    os.makedirs(os.path.dirname(d), exist_ok=True)
                    shutil.copy2(s, d)
    u = user_dir()
    for k in KINDS:
        a, b = os.path.join(u, k), os.path.join(wd, "user", "default", k)
        if not os.path.isdir(a):
            continue
        os.makedirs(b, exist_ok=True)
        for f in os.listdir(a):
            if f.lower().endswith(".json"):
                s, d = os.path.join(a, f), os.path.join(b, f)
                if not os.path.exists(d) or os.path.getmtime(s) > os.path.getmtime(d):
                    shutil.copy2(s, d)
    return wd


def _preset_file(wd, kind, name):
    d = os.path.join(wd, "user", "default", kind)
    p = os.path.join(d, name + ".json")
    if os.path.exists(p):
        return p
    for f in os.listdir(d):
        if f.lower().endswith(".json"):
            try:
                if _load(os.path.join(d, f)).get("name") == name:
                    return os.path.join(d, f)
            except Exception:
                pass
    raise ValueError(f"Preset file not found: {name}")


# ------------------------------------------------------------------ flattened presets (Flash Studio)
_OWN = ("name", "inherits", "from", "type", "instantiation", "description", "setting_id")


def _bundles(kind):
    """{preset name: {bundle folder: path}} for the system presets, by the name inside the file."""
    key = (orca_data(), kind, "bundles")
    if key not in _SYS:
        idx = {}
        root = os.path.join(key[0], "system")
        for p in glob.glob(os.path.join(root, "*", kind, "**", "*.json"), recursive=True):
            try:
                n = _load(p).get("name")
            except Exception:
                continue
            idx.setdefault(n, {})[os.path.relpath(p, root).split(os.sep)[0]] = p
        _SYS[key] = idx
    return _SYS[key]


def flatten(kind, name, allp):
    """A user preset with everything it inherits already merged in. Flash Studio's command line does
    not follow 'inherits' and rejects presets without a 'type'."""
    chain, d, bundle = [], allp[kind][name], None
    while True:
        chain.append(d)
        parent = d.get("inherits")
        if not parent or len(chain) > 12:
            break
        if bundle is None and parent in allp[kind] and allp[kind][parent] is not d:
            d = allp[kind][parent]
            continue
        found = _bundles(kind).get(parent)
        if not found:
            raise RuntimeError(f"{kind} preset '{name}' inherits from '{parent}', which is not in the slicer's system presets.")
        bundle = bundle if bundle in found else sorted(found)[0]  # same-named bases exist in several bundles
        d = _load(found[bundle])
    out = {}
    for x in reversed(chain):
        out.update({k: v for k, v in x.items() if k not in _OWN})
    for k in [k for k in out if k.startswith(("print_host", "printhost_")) or k.endswith("serial_number")]:
        del out[k]  # network details are not needed to slice
    out.update({"type": kind, "name": name, "from": "User", "inherits": allp[kind][name].get("inherits", "")})
    return out


def _single_head(machine, head, n):
    """The same machine reduced to one of its heads (for estimates only)."""
    def pick(v):
        per_head = isinstance(v, list) and len(v) == n and not any(re.fullmatch(r"-?[\d.]+x-?[\d.]+", str(x)) for x in v)
        return [v[head - 1]] if per_head else v
    d = {k: pick(v) for k, v in machine.items()}
    if "printer_extruder_id" in d:
        d["printer_extruder_id"] = ["1"]
    return d


def _same_nozzle(machine, head, n):
    """The same machine with the data of one head copied to all of them. Flash Studio's command line
    sizes the lines with the nozzle of head 1 when the nozzles differ. A slice here uses a single
    head, so this gives the right geometry and still prints with the head that was asked for."""
    keep = ("printer_extruder_id", "extruder_colour", "extruder_offset")
    d = dict(machine)
    for k, v in machine.items():
        if k not in keep and isinstance(v, list) and len(v) == n \
                and not any(re.fullmatch(r"-?[\d.]+x-?[\d.]+", str(x)) for x in v):
            d[k] = [v[head - 1]] * n
    return d


def _flat_files(folder, m, p, fil, supports, head=0, n_heads=1, heads=(), use=1):
    """Write the merged presets of one slice into folder. head > 0: machine reduced to that head."""
    allp = presets()
    md, pd, fd = flatten("machine", m, allp), flatten("process", p, allp), flatten("filament", fil, allp)
    if head:
        md = _single_head(md, head, n_heads)
    elif len(set(heads)) > 1:
        md = _same_nozzle(md, use, len(heads))
    notes = []
    if len(heads) > 1 and not head:
        # system filaments declare themselves printable on the first two heads only (bit mask 3)
        fd["filament_printable"] = [str((1 << len(heads)) - 1)]
        moved = sorted({str(pd[k]) for k in list(pd) if re.search(r"_filament(_id)?$", k)
                        and str(pd[k]).isdigit() and str(pd[k]) not in ("0", str(use))})
        for k in list(pd):
            if re.search(r"_filament(_id)?$", k) and str(pd[k]).isdigit():
                pd[k] = "0"
        # with 0 the supports would be sized with the nozzle of head 1
        pd["support_filament"] = pd["support_interface_filament"] = str(use)
        if moved:
            notes.append(f"This process sends parts of the print (such as supports) to head {', '.join(moved)}. "
                         f"With a single filament everything is printed with head {use}.")
    if supports in SUPPORT_TAG:
        pd["enable_support"] = "0" if supports == "off" else "1"
    for d in (pd, fd):  # the command line compares with the base model, not with the user printer
        cp = d.get("compatible_printers") or []
        cp = [cp] if isinstance(cp, str) else list(cp)
        d["compatible_printers"] = cp + [x for x in (md["inherits"], m) if x and x not in cp]
    out = []
    os.makedirs(folder, exist_ok=True)
    for k, d in (("machine", md), ("process", pd), ("filament", fd)):
        f = os.path.join(folder, k + ".json")
        with open(f, "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False, indent=1)
        out.append(f)
    return out, " ".join(notes) or None


# ------------------------------------------------------------------ slicing
def _read_gcode(path):
    d = {}
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if not line.startswith(";"):
                continue
            if line.startswith("; filament used [g]") and "," in line:
                d["filaments_used"] = [i + 1 for i, x in enumerate(line.split("=", 1)[1].split(",")) if float(x or 0) > 0]
            if "total filament used [g]" in line:
                d["grams"] = sum(float(x) for x in re.findall(r"[\d.]+", line.split("=", 1)[1]))
            elif line.startswith("; estimated printing time (normal mode)") and "{" not in line:
                h = 0.0
                for n, u in re.findall(r"(\d+)\s*([dhms])", line.split("=", 1)[1]):
                    h += int(n) * {"d": 24, "h": 1, "m": 1 / 60, "s": 1 / 3600}[u]
                d["hours"] = h
            elif line.startswith("; enable_support ="):
                d["supports"] = line.split("=", 1)[1].strip() == "1"
            elif line.startswith("; support_type ="):
                d["support_type"] = line.split("=", 1)[1].strip()
            elif line.startswith("; layer_height ="):
                try:
                    d["layer_height"] = float(line.split("=", 1)[1])
                except ValueError:
                    pass
            elif line.startswith("; max_z_height:"):
                try:
                    d["height_mm"] = float(line.split(":", 1)[1])
                except ValueError:
                    pass
            elif line.startswith("; filament_type ="):
                d["material"] = line.split("=", 1)[1].strip().split(";")[0].strip('" ')
            elif line.startswith("; total filament cost") or line.startswith("; filament cost"):
                try:
                    d["cost"] = sum(float(x) for x in re.findall(r"[\d.]+", line.split("=", 1)[1]))
                except Exception:
                    pass
            elif line.startswith("; total layers count") or line.startswith("; total layer number"):
                m = re.search(r"(\d+)", line.split("=", 1)[-1])
                if m:
                    d["layers"] = int(m.group(1))
    return d


def _typical_width(path):
    """Median line width (mm) of walls and infill, or None if the G-code does not say. Supports,
    brim and the like are left out: they can hide walls computed for another nozzle."""
    count, cur, part = {}, None, ""
    with open(path, encoding="utf-8", errors="ignore") as fh:
        for line in fh:
            if line.startswith((";TYPE:", "; FEATURE:")):
                part = line.split(":", 1)[1].strip().lower()
            elif line.startswith((";WIDTH:", "; LINE_WIDTH:")):
                try:
                    cur = round(float(line.split(":", 1)[1]), 2)
                except ValueError:
                    pass
            elif cur and line.startswith(("G1 ", "G2 ", "G3 ")) and " E" in line and (" X" in line or " Y" in line) \
                    and part in ("outer wall", "inner wall", "sparse infill", "internal solid infill", "top surface", "bottom surface"):
                count[cur] = count.get(cur, 0) + 1
    half, acc = sum(count.values()) / 2, 0
    for w in sorted(count):
        acc += count[w]
        if acc >= half:
            return w
    return None


def _no_clobber(path):
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    if base.endswith(".gcode"):
        base, ext = base[:-6], ".gcode" + ext
    i = 2
    while os.path.exists(f"{base}_{i}{ext}"):
        i += 1
    return f"{base}_{i}{ext}"


def _hm(h):
    m = int(round(h * 60))
    return f"{m // 60} h {m % 60:02d} min"


SUPPORT_TAG = {"off": " [orcamcp no supports]", "on": " [orcamcp supports]"}


def _process_variant(wd, name, supports):
    """Copy of a user process with supports forced on/off, inside the private data dir only."""
    if supports not in SUPPORT_TAG:
        return name
    src = _preset_file(wd, "process", name)
    d = _load(src)
    new = name + SUPPORT_TAG[supports]
    d["name"] = new
    d["print_settings_id"] = new
    d["enable_support"] = "0" if supports == "off" else "1"
    with open(os.path.join(os.path.dirname(src), new + ".json"), "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    return new


def slice_files(files, printer=None, process=None, filament=None, save_to=None, name=None,
                copies=1, auto_orient=False, rotate_x=0, rotate_y=0, rotate_z=0, supports="profile", head=0):
    if isinstance(files, str):
        files = [files]
    for f in files:
        if not os.path.isfile(f):
            raise ValueError(f"File not found: {f}")
    m, p, fil = choose(printer, process, filament)
    hd, heads = pick_head(m, presets()["machine"][m], fil, head)
    supports = (supports or "profile").lower()
    n = len(heads)
    wd = sync()
    tmp = tempfile.mkdtemp(prefix="orcamcp_")

    def attempt(label, presets3, fil_count, extra):
        out = os.path.join(tmp, label)
        os.makedirs(out, exist_ok=True)
        cmd = orca_exe() + [
            "--datadir", wd, "--slice", "0", "--arrange", "1", "--orient", "1" if auto_orient else "0",
            "--load-settings", presets3[0] + ";" + presets3[1],
            "--load-filaments", ";".join([presets3[2]] * fil_count), "--outputdir", out] + extra
        if copies and int(copies) > 1:
            cmd += ["--clone-objects", ",".join([str(int(copies))] * len(files))]
        if rotate_x:
            cmd += ["--rotate-x", str(float(rotate_x))]
        if rotate_y:
            cmd += ["--rotate-y", str(float(rotate_y))]
        if rotate_z:
            cmd += ["--rotate", str(float(rotate_z))]
        if save_to:
            cmd += ["--export-3mf", "project.3mf"]
        r = _run(cmd + list(files), _timeout() * max(1, len(files)))
        found = sorted(x for x in os.listdir(out) if x.endswith(".gcode"))
        if found:
            return out, found, ""
        err = ""
        rj = os.path.join(out, "result.json")
        if os.path.exists(rj):
            try:
                err = _load(rj).get("error_string", "")
            except Exception:
                pass
        con = " ".join((r.stdout + r.stderr).split())[-400:]
        return out, [], " | ".join(x for x in (crash_note(r), err, con) if x) or f"exit code {r.returncode}"

    try:
        ids = ["--load-filament-ids", ",".join([str(hd)] * len(files))] if n > 1 else []
        if not flash():
            pv = _process_variant(wd, p, supports)
            tries = [("all", [_preset_file(wd, "machine", m), _preset_file(wd, "process", pv),
                              _preset_file(wd, "filament", fil)], max(1, n), ids)]
        else:
            full, adjusted = _flat_files(os.path.join(tmp, "presets"), m, p, fil, supports, heads=heads, use=hd)
            tries = [("fixed", full, max(1, n), ids)]
            if n > 1:
                every = ",".join(str(i + 1) for i in range(n))
                tries = [("fixed", full, n, ids + ["--filament-map-mode", "Manual", "--filament-map", every]),
                         ("plain", full, n, ids)]
                if not save_to:
                    tries.append(("estimate", _flat_files(os.path.join(tmp, "one"), m, p, fil, supports, hd, n)[0], 1, []))
        errors, estimate = [], False
        adjusted = adjusted if flash() else None
        for label, pr, cnt, extra in tries:
            tmp_out, gcodes, err = attempt(label, pr, cnt, extra)
            if gcodes and n > 1:
                w = [_typical_width(os.path.join(tmp_out, g)) for g in gcodes]
                nz = float(heads[hd - 1])
                bad = [x for x in w if x and not 0.7 * nz <= x <= 1.8 * nz]
                if bad:  # never hand over G-code computed for another nozzle
                    gcodes, err = [], f"lines of {bad[0]:.2f} mm for a {nz:g} mm nozzle: computed for another head"
            if gcodes:
                estimate = label == "estimate"
                break
            errors.append(f"[{label}] {err}" if len(tries) > 1 else err)
        if not gcodes:
            raise RuntimeError(f"{APP} did not slice: " + " ".join(errors))
        plates = [_read_gcode(os.path.join(tmp_out, g)) for g in gcodes]
        g = sum(x.get("grams", 0) for x in plates)
        h = sum(x.get("hours", 0) for x in plates)
        res = {"grams": round(g, 1), "hours": round(h, 2), "time": _hm(h),
               "material": plates[0].get("material", ""), "plates": len(plates),
               "printer": m, "process": p, "filament": fil,
               "supports": plates[0].get("supports"), "layer_height": plates[0].get("layer_height"),
               "height_mm": plates[0].get("height_mm")}
        if len(heads) > 1:
            res["head"] = hd
            res["nozzle_mm"] = heads[hd - 1]
            used = plates[0].get("filaments_used")
            if used and not estimate and used != [hd]:
                res["warning"] = f"The G-code uses filament/head {used}, not {hd}: check it before printing."
            if adjusted and not estimate:
                res["adjusted"] = adjusted
            if estimate:
                res["note"] = "Estimated as a single-head printer with that nozzle: the four-head slice failed."
                res["four_head_error"] = " ".join(errors)
        if supports in SUPPORT_TAG:
            res["supports_forced"] = supports
        if rotate_x or rotate_y or rotate_z:
            res["rotation"] = {"x": rotate_x, "y": rotate_y, "z": rotate_z}
        if any("cost" in x for x in plates):
            res["orca_filament_cost"] = round(sum(x.get("cost", 0) for x in plates), 2)
        if copies and int(copies) > 1:
            res["copies"] = int(copies)
            res["grams_per_copy"] = round(g / int(copies), 2)
            res["hours_per_copy"] = round(h / int(copies), 3)
        if save_to:
            os.makedirs(save_to, exist_ok=True)
            base = name or os.path.splitext(os.path.basename(files[0]))[0]
            saved = []
            for i, gc in enumerate(gcodes):
                suf = "" if len(gcodes) == 1 else f"_plate{i + 1}"
                d = _no_clobber(os.path.join(save_to, f"{base}{suf}.gcode"))
                shutil.copy2(os.path.join(tmp_out, gc), d)
                saved.append(d)
            p3 = os.path.join(tmp_out, "project.3mf")
            if os.path.exists(p3):
                d = _no_clobber(os.path.join(save_to, f"{base}.gcode.3mf"))
                shutil.copy2(p3, d)
                saved.append(d)
            res["saved"] = saved
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _stl_info(path):
    """Size, volume and closed-mesh check straight from the STL."""
    import numpy as np
    t = _read_stl(path)
    p = t.reshape(-1, 3)
    vol = float(np.einsum("ij,ij->i", t[:, 0], np.cross(t[:, 1], t[:, 2])).sum() / 6)
    _, vid = np.unique(np.round(p, 4), axis=0, return_inverse=True)
    vid = vid.reshape(-1, 3)
    e = np.sort(np.concatenate([vid[:, [0, 1]], vid[:, [1, 2]], vid[:, [2, 0]]]), axis=1)
    _, n = np.unique(e, axis=0, return_counts=True)
    return {"size_mm": [round(float(x), 1) for x in np.ptp(p, axis=0)], "volume_mm3": round(abs(vol), 1),
            "facets": len(t), "manifold": "yes" if (n == 2).all() else "no",
            "volume_cm3": round(abs(vol) / 1000, 2)}


def _3mf_info(path):
    """Size, volume, facets and parts read from the 3MF itself, without launching the slicer
    (Flash Studio --info crashes on multi-head projects)."""
    import zipfile, numpy as np
    import xml.etree.ElementTree as ET
    NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
    PNS = "{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}"
    z = zipfile.ZipFile(path)
    names = {n.lstrip("/"): n for n in z.namelist()}
    cache = {}

    def mat(t):
        m = np.eye(4)
        if t:
            v = [float(x) for x in t.split()]
            m[:3, :3] = np.array(v[:9]).reshape(3, 3)   # 3MF: row-vector convention
            m[3, :3] = v[9:12]
        return m

    def parse(fname):
        if fname in cache:
            return cache[fname]
        objs = {}
        with z.open(names[fname]) as fh:
            cur, verts, tris, comps = None, [], [], []
            for ev, el in ET.iterparse(fh, events=("start", "end")):
                tag = el.tag.split("}")[-1]
                if ev == "start" and tag == "object":
                    cur, verts, tris, comps = el.get("id"), [], [], []
                elif ev == "end" and tag == "vertex":
                    verts.append((float(el.get("x")), float(el.get("y")), float(el.get("z")))); el.clear()
                elif ev == "end" and tag == "triangle":
                    tris.append((int(el.get("v1")), int(el.get("v2")), int(el.get("v3")))); el.clear()
                elif ev == "end" and tag == "component":
                    comps.append((el.get(PNS + "path") or el.get("path") or "", el.get("objectid"), el.get("transform")))
                elif ev == "end" and tag == "object":
                    v = np.array(verts, dtype=np.float64) if verts else np.zeros((0, 3))
                    t = np.array(tris, dtype=np.int64) if tris else np.zeros((0, 3), dtype=np.int64)
                    objs[cur] = (v, t, comps)
                    el.clear()
        cache[fname] = objs
        return objs

    def meshes(fname, oid, m, depth=0):
        if depth > 8:
            return
        objs = parse(fname)
        if oid not in objs:
            return
        v, t, comps = objs[oid]
        if len(t):
            vh = np.c_[v, np.ones(len(v))] @ m
            yield vh[:, :3], t
        for cpath, coid, ct in comps:
            yield from meshes(cpath.lstrip("/") or fname, coid, mat(ct) @ m, depth + 1)

    root = "3D/3dmodel.model"
    if root not in names:
        raise ValueError("3MF without 3D/3dmodel.model")
    items = []
    with z.open(names[root]) as fh:
        for ev, el in ET.iterparse(fh, events=("end",)):
            if el.tag.split("}")[-1] == "item":
                items.append((el.get("objectid"), el.get("transform")))
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    vol, facets, parts = 0.0, 0, 0
    for oid, tr in items:
        parts += 1
        for v, t in meshes(root, oid, mat(tr)):
            if not len(v):
                continue
            lo, hi = np.minimum(lo, v.min(0)), np.maximum(hi, v.max(0))
            a, b, c = v[t[:, 0]], v[t[:, 1]], v[t[:, 2]]
            vol += float(np.einsum("ij,ij->i", a, np.cross(b, c)).sum() / 6)
            facets += len(t)
    if not facets:
        raise ValueError("no meshes found in the 3MF")
    return {"size_mm": [round(float(x), 1) for x in hi - lo], "volume_mm3": round(abs(vol), 1),
            "volume_cm3": round(abs(vol) / 1000, 2), "facets": facets, "parts": parts,
            "source": "read from the 3MF file (slicer not launched)"}


def model_info(path):
    if not os.path.isfile(path):
        raise ValueError(f"File not found: {path}")
    if path.lower().endswith(".stl"):
        return _stl_info(path)
    if path.lower().endswith(".3mf"):
        try:
            return _3mf_info(path)
        except Exception:
            pass  # unusual 3MF: fall back to the slicer
    r = _run(orca_exe() + ["--info", path], 300)
    if crash_note(r):
        raise RuntimeError(crash_note(r) + " while reading the model. Try an STL export of it.")
    d = dict(re.findall(r"^\s*([a-z_]+)\s*=\s*(.+?)\s*$", r.stdout, re.M))
    out = {}
    try:
        out["size_mm"] = [round(float(d[f"size_{a}"]), 1) for a in "xyz"]
    except Exception:
        pass
    for a, b in (("volume", "volume_mm3"), ("number_of_facets", "facets"),
                 ("manifold", "manifold"), ("number_of_parts", "parts")):
        if a in d:
            out[b] = d[a]
    if "volume_mm3" in out:
        out["volume_cm3"] = round(float(out["volume_mm3"]) / 1000, 2)
    return out or {"raw": r.stdout[-800:]}


# ------------------------------------------------------------------ geometry & advice
import struct

ORIENTATIONS = [  # (label, rotate_x, rotate_y)
    ("as is", 0, 0), ("x +90", 90, 0), ("x 180 (upside down)", 180, 0), ("x -90", 270, 0),
    ("y +90", 0, 90), ("y -90", 0, 270)]

# support threshold (degrees from horizontal) used when the process does not say
MATERIAL = {
    "PLA": {"overhang": 35, "notes": []},
    "PETG": {"overhang": 40, "notes": ["PETG sags more on overhangs and bridges than PLA: keep supports on steep overhangs.",
                                       "PETG sticks hard to supports: use a support/object Z gap of 0.2 mm or more."]},
    "ASA": {"overhang": 40, "notes": ["ASA warps: prefer the orientation with the largest flat contact on the bed, use a brim and an enclosed printer.",
                                      "Avoid tall thin orientations with ASA (layer splitting from drafts)."]},
    "ABS": {"overhang": 40, "notes": ["ABS warps: prefer the largest flat contact on the bed, use a brim and an enclosed printer."]},
    "TPU": {"overhang": 45, "notes": ["Flexible filament: supports are hard to remove, choose an orientation that avoids them."]},
}


def _material_of(name, gcode_type=""):
    t = (gcode_type or name or "").upper()
    for k in ("PETG", "ASA", "ABS", "TPU", "PLA"):
        if k in t:
            return k
    if "FLEX" in t:
        return "TPU"
    return gcode_type.upper() if gcode_type else "PLA"


def _read_stl(path):
    import numpy as np
    with open(path, "rb") as f:
        data = f.read()
    if len(data) >= 84:
        n = struct.unpack("<I", data[80:84])[0]
        if 84 + n * 50 == len(data):
            rec = np.frombuffer(data[84:84 + n * 50], dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]))
            return rec["v"].astype(float)
    txt = data.decode("utf-8", "ignore")
    v = [list(map(float, x)) for x in re.findall(r"vertex\s+(\S+)\s+(\S+)\s+(\S+)", txt)]
    if not v or len(v) % 3:
        raise ValueError("Orientation analysis needs an STL file.")
    return np.array(v, dtype=float).reshape(-1, 3, 3)


def _rot(rx, ry):
    import numpy as np
    a, b = np.radians(rx), np.radians(ry)
    Rx = np.array([[1, 0, 0], [0, np.cos(a), -np.sin(a)], [0, np.sin(a), np.cos(a)]])
    Ry = np.array([[np.cos(b), 0, np.sin(b)], [0, 1, 0], [-np.sin(b), 0, np.cos(b)]])
    return Ry @ Rx


def _regions(tri, mask):
    """Group the masked faces into connected regions (shared vertices). Returns list of index arrays."""
    import numpy as np
    idx = np.nonzero(mask)[0]
    if not len(idx):
        return []
    v = np.round(tri[idx].reshape(-1, 3), 3)
    _, vid = np.unique(v, axis=0, return_inverse=True)
    vid = vid.reshape(-1, 3)
    parent = list(range(vid.max() + 1))

    def root(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    for a, b, c in vid:
        ra, rb, rc = root(a), root(b), root(c)
        parent[rb] = ra
        parent[rc] = ra
    lab = np.array([root(a) for a in vid[:, 0]])
    return [idx[lab == u] for u in np.unique(lab)]


def analyze_orientations(path, threshold_deg=35.0, min_feature_mm=2.0):
    """Per orientation: overhang that really needs support (connected regions wider than
    min_feature_mm, sloped), flat ceilings (bridges), bed contact, height."""
    import numpy as np
    tri = _read_stl(path)
    total = None
    rows = []
    cos_t = np.cos(np.radians(threshold_deg))
    for label, rx, ry in ORIENTATIONS:
        t = tri @ _rot(rx, ry).T
        cr = np.cross(t[:, 1] - t[:, 0], t[:, 2] - t[:, 0])
        area2 = np.linalg.norm(cr, axis=1)
        ok = area2 > 1e-12
        nz = np.zeros(len(t))
        nz[ok] = cr[ok, 2] / area2[ok]
        area = area2 / 2
        if total is None:
            total = float(area.sum())
        zmin = t[:, :, 2].min()
        on_bed = t[:, :, 2].max(axis=1) < zmin + 0.3
        down = (nz < -cos_t) & ~on_bed
        sloped = 0.0
        flat = 0.0
        biggest = 0.0
        for reg in _regions(t, down):
            pts = t[reg].reshape(-1, 3)
            span = float(max(np.ptp(pts[:, 0]), np.ptp(pts[:, 1])))
            depth = float((area[reg] * -nz[reg]).sum()) / max(span, 1e-6)  # how far it sticks out
            if span < min_feature_mm or depth < min_feature_mm / 2:
                continue  # tiny or shallow lip (stone undersides, texture): prints fine
            a_reg = float(area[reg].sum())
            a_flat = float(area[reg][nz[reg] < -0.985].sum())
            flat += a_flat
            sloped += a_reg - a_flat
            biggest = max(biggest, span)
        contact = (nz < -0.985) & (t[:, :, 2].max(axis=1) < zmin + 0.05)
        ext = t.reshape(-1, 3).max(0) - t.reshape(-1, 3).min(0)
        rows.append({"orientation": label, "rotate_x": rx, "rotate_y": ry,
                     "overhang_mm2": round(sloped + flat, 1),
                     "sloped_overhang_mm2": round(sloped, 1),
                     "flat_ceiling_mm2": round(flat, 1),
                     "largest_overhang_mm": round(biggest, 1),
                     "bed_contact_mm2": round(float(area[contact].sum()), 1),
                     "height_mm": round(float(ext[2]), 1),
                     "footprint_mm": [round(float(ext[0]), 1), round(float(ext[1]), 1)]})
    best = min(rows, key=lambda r: (r["overhang_mm2"], -r["bed_contact_mm2"], r["height_mm"]))
    stable = max(rows, key=lambda r: (r["bed_contact_mm2"], -r["overhang_mm2"]))
    return {"threshold_deg": threshold_deg, "ignored_details_below_mm": min_feature_mm,
            "surface_mm2": round(total or 0, 1), "orientations": rows,
            "least_support": best["orientation"], "most_stable": stable["orientation"],
            "note": "flat_ceiling = horizontal undersides; short ones print as bridges without support."}


def _process_threshold(name):
    try:
        v = presets()["process"].get(name, {}).get("support_threshold_angle")
        return float(v) if v not in (None, "", "0") else None
    except Exception:
        return None


def _layer_of(name):
    m = re.match(r"\s*(\d+\.\d+)\s*mm", name or "")
    return float(m.group(1)) if m else None


def _profile_tip(printer, process, height, footprint):
    """Suggest another of the USER's own compatible processes when size and layer height clash."""
    allp = presets()
    md = allp["machine"].get(printer, {})
    mine = [n for n in allp["process"] if compatible(allp["process"][n], printer, md)]
    lh = _layer_of(process)
    size = max([height or 0] + list(footprint or []))
    if not lh or not size:
        return None
    if size < 40 and lh >= 0.2:
        finer = sorted((n for n in mine if (_layer_of(n) or 1) < lh), key=lambda n: -(_layer_of(n) or 0))
        pick = next((n for n in finer if re.search(r"fine|detail|smooth|organic|organico", n, re.I)), finer[0] if finer else None)
        if pick:
            return f"Small part ({size:.0f} mm) at {lh} mm layers: '{pick}' would show more detail (slower)."
    if size > 120 and lh <= 0.16:
        coarser = sorted((n for n in mine if (_layer_of(n) or 0) > lh), key=lambda n: _layer_of(n) or 0)
        if coarser:
            return f"Large part ({size:.0f} mm) at {lh} mm layers: '{coarser[0]}' would be much faster."
    return None


# ------------------------------------------------------------------ MCP server
GUIDE = """Slicing with the user's own slicer. Only ever offer the user's OWN presets (from list_printers /
list_profiles), never factory presets they don't have.

GUIDED mode (default when the user asks to slice and did not give the details):
ask one question at a time, with options, and mark the recommended/current one:
 1. Printer: options from list_printers (mark the active one). Skip if only one printer or already said.
 2. Filament/material (on multi-head printers the filament preset decides the head, by nozzle size;
    list_printers shows the nozzle of each head): options from list_profiles(printer=...) filaments (only compatible ones).
 3. Process: options from list_profiles(printer=...) processes (compatible only); recommend one by
    part size (small/detailed -> finer layer, big -> thicker layer).
 4. Orientation: run analyze_model first and offer: "as is", the least-support orientation,
    the most stable one (largest bed contact; prefer it for ASA/ABS), or "let OrcaSlicer orient".
 Then call slice_advice with the choices and present: grams, time, and the advice with the
 alternatives it measured (e.g. without supports, rotated), so the user can pick.
QUICK mode (user says "just slice it", batch jobs, or repeats a known setup): use the active
printer and its defaults, call slice (or slice_folder) directly, and give advice only if notable.
Remember the user's choices in the conversation; use set_printer when they switch printers.
Grams and hours are OrcaSlicer estimates. Paths are local paths on the user's computer.""".replace("OrcaSlicer", APP)

mcp = FastMCP("flashstudio" if flash() else "orca", instructions=GUIDE)


@mcp.tool()
def list_profiles(filter: str = "", printer: str = "") -> dict:
    """List the user's own slicer presets (printers, processes, filaments) and the defaults.
    filter: optional words, e.g. 'PETG'. printer: only processes/filaments compatible with it."""
    allp = presets()
    m = find("machine", printer, allp) if printer else None
    out = {}
    for k, label in (("machine", "printers"), ("process", "processes"), ("filament", "filaments")):
        names = sorted(allp[k])
        if filter:
            names = [n for n in names if all(w in n.lower() for w in filter.lower().split())]
        if m and k != "machine":
            names = [n for n in names if compatible(allp[k][n], m, allp["machine"][m])]
        out[label] = names
    try:
        cm, cp, cf = choose(m)
        out["default"] = {"printer": cm, "process": cp, "filament": cf}
    except Exception as e:
        out["default"] = str(e)
    return out


@mcp.tool()
def list_printers() -> dict:
    """The user's printers (user printer presets) with nozzle, base model, default presets,
    how many process/filament presets fit each one, and which one is active."""
    allp = presets()
    act, why = active_printer(allp)
    rows = []
    for n in sorted(allp["machine"]):
        md = allp["machine"][n]
        rows.append({
            "printer": n, "active": n == act, "nozzle_mm": "-".join(nozzles(n, md)) or None, "heads": max(1, len(nozzles(n, md))),
            "based_on": md.get("inherits", ""),
            "default_process": md.get("default_print_profile"),
            "default_filament": (md.get("default_filament_profile") or [None])[0],
            "processes": sum(compatible(allp["process"][p], n, md) for p in allp["process"]),
            "filaments": sum(compatible(allp["filament"][f], n, md) for f in allp["filament"]),
        })
    return {"active": act, "active_because": why, "printers": rows}


@mcp.tool()
def set_printer(printer: str) -> dict:
    """Choose the active printer (name or part of it, e.g. 'kobra' or 'AD5M 0.6').
    It is remembered for the next slices until changed. Use 'auto' to go back to the default."""
    if printer.strip().lower() in ("auto", "default", ""):
        st = _settings()
        st.pop("active_printer", None)
        _save_settings(st)
        return {"active": active_printer()[0], "note": "Back to the default printer."}
    allp = presets()
    m = find("machine", printer, allp)
    st = _settings()
    st["active_printer"] = m
    _save_settings(st)
    _, p, f = choose(m)
    return {"active": m, "default_process": p, "default_filament": f}


@mcp.tool()
def compare_printers(files: list[str], printers: list[str] | None = None, process: str = "",
                     filament: str = "", copies: int = 1) -> dict:
    """Slice the same model(s) on several printers to compare grams and time (where to print it).
    printers: names or parts of names (empty = all user printers). process/filament: optional
    fragments matched per printer (e.g. 'balanced', 'pla'); each printer otherwise uses its defaults."""
    allp = presets()
    targets = [find("machine", p, allp) for p in printers] if printers else sorted(allp["machine"])
    rows = []
    for m in dict.fromkeys(targets):
        try:
            r = slice_files(files, m, process or None, filament or None, copies=copies)
            rows.append({"printer": m, "grams": r["grams"], "hours": r["hours"], "time": r["time"],
                         "process": r["process"], "filament": r["filament"]})
        except Exception as e:
            rows.append({"printer": m, "error": str(e)[:300]})
    ok = [r for r in rows if "hours" in r]
    out = {"results": rows}
    if ok:
        out["fastest"] = min(ok, key=lambda r: r["hours"])["printer"]
        out["least_material"] = min(ok, key=lambda r: r["grams"])["printer"]
    return out


@mcp.tool()
def slicing_guide() -> str:
    """How to run a guided slicing session (questions to ask, in order). Read before slicing."""
    return GUIDE


@mcp.tool()
def analyze_model(file: str, material: str = "", process: str = "") -> dict:
    """Orientation analysis of an STL without slicing: for 6 orientations, overhang area that needs
    support, bed contact area and height. Material (PLA, PETG, ASA, ABS, TPU) or the process's own
    support threshold sets the overhang angle. Returns least_support and most_stable orientations
    (use their rotate_x / rotate_y with slice or slice_advice)."""
    mat = _material_of(material)
    thr = (_process_threshold(find("process", process, presets())) if process else None) or MATERIAL.get(mat, {}).get("overhang", 40)
    out = analyze_orientations(file, thr)
    out["material"] = mat
    out["material_notes"] = MATERIAL.get(mat, {}).get("notes", [])
    return out


@mcp.tool()
def slice_advice(files: list[str], printer: str = "", process: str = "", filament: str = "",
                 rotate_x: float = 0, rotate_y: float = 0, auto_orient: bool = False,
                 try_alternatives: bool = True) -> dict:
    """Slice with the chosen options AND measure alternatives worth considering, then advise:
    without supports (if the profile uses them), the least-support orientation (if different),
    a better-suited process among the user's own, and material tips. Returns the chosen result,
    the measured alternatives and a list of advice lines."""
    base = slice_files(files, printer or None, process or None, filament or None,
                       auto_orient=auto_orient, rotate_x=rotate_x, rotate_y=rotate_y)
    m, p, f = base["printer"], base["process"], base["filament"]
    mat = _material_of(f, base.get("material", ""))
    thr = _process_threshold(p) or MATERIAL.get(mat, {}).get("overhang", 40)
    advice, alts = [], []

    def delta(r):
        return {"grams_saved": round(base["grams"] - r["grams"], 1),
                "minutes_saved": round((base["hours"] - r["hours"]) * 60)}

    geo = None
    if len(files) == 1 and files[0].lower().endswith(".stl"):
        try:
            geo = analyze_orientations(files[0], thr)
        except Exception:
            geo = None
    cur = None
    if geo and not auto_orient:
        cur = next((o for o in geo["orientations"] if o["rotate_x"] == (rotate_x % 360) and o["rotate_y"] == (rotate_y % 360)), None)

    if try_alternatives and base.get("supports"):
        r = slice_files(files, m, p, f, auto_orient=auto_orient, rotate_x=rotate_x, rotate_y=rotate_y, supports="off")
        alt = {"option": "same, without supports", "grams": r["grams"], "time": r["time"], **delta(r)}
        if alt["grams_saved"] < 0.5 and alt["minutes_saved"] < 3:
            pass  # the profile has supports on but none are generated: nothing to say
        else:
            alts.append(alt)
            gain = f"{alt['grams_saved']} g and {alt['minutes_saved']} min"
            if cur is not None:
                alt["sloped_overhang_mm2"] = cur["sloped_overhang_mm2"]
                alt["flat_ceiling_mm2"] = cur["flat_ceiling_mm2"]
                alt["largest_overhang_mm"] = cur["largest_overhang_mm"]
                if cur["sloped_overhang_mm2"] < 25 and cur["largest_overhang_mm"] < 10:
                    advice.append(f"Supports look unnecessary: no real overhang steeper than {thr:g} deg "
                                  f"(flat undersides {cur['flat_ceiling_mm2']} mm2 print as short bridges). "
                                  f"Without supports you save {gain}.")
                elif cur["largest_overhang_mm"] < (10 if mat in ("PLA", "ASA", "ABS") else 6):
                    advice.append(f"Without supports you save {gain}. The overhangs are many small ones "
                                  f"({cur['sloped_overhang_mm2']} mm2 in total, none wider than {cur['largest_overhang_mm']} mm): "
                                  f"in {mat} these usually print acceptably without supports, with rougher undersides. "
                                  "Worth trying without supports, or with supports on the build plate only.")
                elif cur["sloped_overhang_mm2"] < 150:
                    advice.append(f"Without supports you save {gain}. There are {cur['sloped_overhang_mm2']} mm2 of "
                                  f"overhang beyond {thr:g} deg (largest {cur['largest_overhang_mm']} mm): usually "
                                  "acceptable on hidden or rough faces; try one print or use support painting/blockers.")
                else:
                    advice.append(f"Keep supports: {cur['sloped_overhang_mm2']} mm2 of overhang beyond {thr:g} deg "
                                  f"(largest {cur['largest_overhang_mm']} mm). Without them you would save {gain} "
                                  "but those faces would print in the air.")
            else:
                advice.append(f"Without supports: {gain} less (check the overhangs before printing).")

    if try_alternatives and geo and cur is not None:
        best = next(o for o in geo["orientations"] if o["orientation"] == geo["least_support"])
        if best is not cur and best["overhang_mm2"] < 0.7 * cur["overhang_mm2"]:
            r = slice_files(files, m, p, f, rotate_x=best["rotate_x"], rotate_y=best["rotate_y"])
            alt = {"option": f"rotated {best['orientation']} (rotate_x={best['rotate_x']}, rotate_y={best['rotate_y']})",
                   "grams": r["grams"], "time": r["time"], **delta(r),
                   "overhang_mm2": best["overhang_mm2"], "height_mm": best["height_mm"]}
            alts.append(alt)
            advice.append(f"Orientation {best['orientation']}: overhang {cur['overhang_mm2']} -> {best['overhang_mm2']} mm2, "
                          f"{alt['grams_saved']} g and {alt['minutes_saved']} min saved. Check that the visible faces still look good.")
        if mat in ("ASA", "ABS"):
            st = next(o for o in geo["orientations"] if o["orientation"] == geo["most_stable"])
            if st is not cur and st["bed_contact_mm2"] > 1.5 * max(cur["bed_contact_mm2"], 1):
                advice.append(f"{mat}: orientation {st['orientation']} has {st['bed_contact_mm2']} mm2 on the bed "
                              f"(now {cur['bed_contact_mm2']}): less warping.")

    if try_alternatives and not auto_orient:
        try:
            r = slice_files(files, m, p, f, auto_orient=True)
            d = delta(r)
            if d["grams_saved"] >= 1 or d["minutes_saved"] >= 5:
                alts.append({"option": f"let {APP} orient it (auto_orient=true)", "grams": r["grams"],
                             "time": r["time"], **d, "height_mm": r.get("height_mm")})
                advice.append(f"{APP}'s own orientation saves {d['grams_saved']} g and {d['minutes_saved']} min "
                              "(it ignores looks: check which faces end up on the bed or on supports).")
        except Exception:
            pass

    tip = _profile_tip(m, p, cur["height_mm"] if cur else base.get("height_mm"), cur["footprint_mm"] if cur else None)
    if tip:
        advice.append(tip)
    advice += MATERIAL.get(mat, {}).get("notes", [])
    if not advice:
        advice.append("The chosen setup looks right: no cheaper alternative found.")
    return {"result": base, "material": mat, "overhang_threshold_deg": thr,
            "alternatives": alts, "advice": advice}


@mcp.tool(name="model_info")
def model_info_tool(path: str) -> dict:
    """Size (mm), volume, facet count and whether the mesh is closed, without slicing."""
    return model_info(path)



@mcp.tool()
def slice(files: list[str], printer: str = "", process: str = "", filament: str = "",
          copies: int = 1, auto_orient: bool = False, rotate_x: float = 0, rotate_y: float = 0,
          rotate_z: float = 0, supports: str = "profile", save_to: str = "", name: str = "",
          head: int = 0) -> dict:
    """Slice one or more STL/3MF/STEP files together on one plate with the user's presets.
    Returns grams, hours, head and the presets used. Empty preset = printer default.
    copies: clone each model N times on the plate (per-copy grams/hours included).
    auto_orient: let the slicer orient the parts (default keeps the file orientation).
    rotate_x / rotate_y / rotate_z: degrees (e.g. from analyze_model).
    supports: 'profile' (as the process says), 'off' or 'on' (only for this slice; presets untouched).
    head: on multi-head printers, the head that prints (1 = first). 0 = chosen by the filament's nozzle.
    save_to: folder to save the .gcode and .gcode.3mf (empty = save nothing; never overwrites)."""
    return slice_files(files, printer or None, process or None, filament or None,
                       save_to or None, name or None, copies, auto_orient,
                       rotate_x, rotate_y, rotate_z, supports, head)


@mcp.tool()
def slice_folder(folder: str, pattern: str = "*.stl", recursive: bool = True, printer: str = "",
                 process: str = "", filament: str = "", max_files: int = 40,
                 write_csv: bool = True) -> dict:
    """Slice every matching file in a folder separately and return a table (grams, hours).
    write_csv: also write _orca_slicing.csv in the folder (never overwrites)."""
    found = []
    for root, _, files in os.walk(folder):
        found += [os.path.join(root, f) for f in files if fnmatch.fnmatch(f.lower(), pattern.lower())]
        if not recursive:
            break
    found.sort()
    if not found:
        return {"error": f"No {pattern} files in {folder}"}
    rows, errors, used = [], [], None
    for fp in found[:max_files]:
        try:
            r = slice_files(fp, printer or None, process or None, filament or None)
            rows.append({"file": os.path.relpath(fp, folder), "grams": r["grams"],
                         "hours": r["hours"], "time": r["time"]})
            used = (r["printer"], r["process"], r["filament"])
        except Exception as e:
            errors.append({"file": os.path.relpath(fp, folder), "error": str(e)[:300]})
    out = {"sliced": len(rows), "total_grams": round(sum(x["grams"] for x in rows), 1),
           "total_hours": round(sum(x["hours"] for x in rows), 2), "files": rows}
    if used:
        out["printer"], out["process"], out["filament"] = used
    if errors:
        out["errors"] = errors
    if len(found) > max_files:
        out["note"] = f"{len(found)} files found; only {max_files} sliced (raise max_files)."
    if write_csv and rows:
        dst = _no_clobber(os.path.join(folder, "_orca_slicing.csv"))
        with open(dst, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh, delimiter=";")
            w.writerow(["file", "grams", "hours", "printer", "process", "filament", "date"])
            for x in rows:
                w.writerow([x["file"], x["grams"], x["hours"], *used, _dt.date.today().isoformat()])
        out["csv"] = dst
    return out


@mcp.tool()
def check_setup(printer: str = "", process: str = "", filament: str = "") -> dict:
    """Check that everything works: finds the slicer, reads the presets and really slices a 10 mm
    test cube in a temporary folder (nothing is saved, nothing is sent to a printer)."""
    out = {"slicer": APP, "server_version": __version__}
    try:
        out["executable"] = orca_exe()[0]
        allp = presets()
        out["presets_folder"] = user_dir()
        out["presets"] = {k: len(allp[k]) for k in KINDS}
        v = [(0, 0, 0), (10, 0, 0), (10, 10, 0), (0, 10, 0), (0, 0, 10), (10, 0, 10), (10, 10, 10), (0, 10, 10)]
        # real normals: without bytes over 127 near the start, the slicer takes a binary STL for text
        f = [((0, 2, 1), (0, 0, -1)), ((0, 3, 2), (0, 0, -1)), ((4, 5, 6), (0, 0, 1)), ((4, 6, 7), (0, 0, 1)),
             ((0, 1, 5), (0, -1, 0)), ((0, 5, 4), (0, -1, 0)), ((1, 2, 6), (1, 0, 0)), ((1, 6, 5), (1, 0, 0)),
             ((2, 3, 7), (0, 1, 0)), ((2, 7, 6), (0, 1, 0)), ((3, 0, 4), (-1, 0, 0)), ((3, 4, 7), (-1, 0, 0))]
        tmp = tempfile.mkdtemp(prefix="slicermcp_")
        try:
            p = os.path.join(tmp, "cube.stl")
            with open(p, "wb") as fh:
                fh.write(b"\0" * 80 + struct.pack("<I", len(f)))
                for t, nrm in f:
                    fh.write(struct.pack("<12fH", *nrm, *[c for i in t for c in v[i]], 0))
            out["test_slice"] = slice_files([p], printer or None, process or None, filament or None)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        out["ok"] = True
    except Exception as e:
        out["ok"] = False
        out["error"] = str(e)
    return out


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ("--test", "--prueba"):
        print(json.dumps(list_profiles(), ensure_ascii=False, indent=1)[:1500])
        if len(sys.argv) > 2:
            print(json.dumps(model_info(sys.argv[2]), indent=1))
            print(json.dumps(slice([sys.argv[2]]), ensure_ascii=False, indent=1))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--version":
        print(__version__)
        return
    mcp.run()


if __name__ == "__main__":
    main()
