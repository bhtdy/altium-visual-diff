"""Convert an Altium library (CFB) to a tree of text files and back, losslessly."""
from __future__ import annotations

import hashlib
import re
import zlib

from . import cfb, textfmt
from .textfmt import qname, unqname

FORMAT = "altium-text 1"
MANIFEST = "_cfb.txt"
LAYOUT = "_layout.txt"
ROOT_FILE = "_root.txt"

_BAD = set('<>:"/\\|?*%')
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


class StoreError(Exception):
    pass


def fname(name: str) -> str:
    """Filesystem safe, injective, case preserving file name component."""
    out = []
    for ch in name:
        if ch in _BAD or ord(ch) < 32 or ord(ch) == 0x7F:
            out.extend("%%%02X" % b for b in ch.encode("utf-8", "surrogatepass"))
        else:
            out.append(ch)
    s = "".join(out) or "%00"
    if s.startswith("_"):
        s = "%5F" + s[1:]
    if s[-1] in ". ":
        s = s[:-1] + "%%%02X" % ord(s[-1])
    if s.split(".")[0].upper() in _RESERVED:
        s = "%%%02X" % ord(s[0]) + s[1:]
    return s


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


_zlib_level = textfmt.zlib_level


def _stream_file(path: str) -> str:
    top = path.split("/", 1)
    return ROOT_FILE if len(top) == 1 else fname(top[0]) + ".txt"


def _blob_file(path: str, raw: bytes) -> str:
    ext = ".step" if raw[:12] == b"ISO-10303-21" else ".bin"
    return "_blobs/" + "/".join(fname(c) for c in path.split("/")) + ext


def _ref(v: int) -> str:
    return {cfb.NOSTREAM: "-", cfb.ENDOFCHAIN: "E", cfb.FATSECT: "FAT", cfb.DIFSECT: "DIF"}.get(v, str(v))


def _unref(s: str) -> int:
    return {"-": cfb.NOSTREAM, "E": cfb.ENDOFCHAIN, "FAT": cfb.FATSECT, "DIF": cfb.DIFSECT, "F": cfb.FREESECT}.get(s) if not s.isdigit() else int(s)


# ----------------------------------------------------------------------------- layout text


def _array_tokens(arr: list[int]) -> list[str]:
    out = []
    i, n = 0, len(arr)
    while i < n:
        v = arr[i]
        if v > cfb.MAXREG:
            j = i
            while j + 1 < n and arr[j + 1] == v:
                j += 1
            out.append("%d..%d=%s" % (i, j, "F" if v == cfb.FREESECT else _ref(v)))
        else:
            j = i
            while j + 1 < n and arr[j] == j + 1:
                j += 1
            x = arr[j]
            out.append("%d..%d>%s" % (i, j, "F" if x == cfb.FREESECT else _ref(x)))
        i = j + 1
    return out


def _tokens_array(tokens: list[str]) -> list[int]:
    arr: list[int] = []
    for t in tokens:
        m = re.fullmatch(r"(\d+)\.\.(\d+)([=>])(\w+|-)", t)
        if not m:
            raise StoreError("bad layout token %r" % t)
        a, b, op, v = int(m[1]), int(m[2]), m[3], _unref(m[4])
        if a != len(arr):
            raise StoreError("layout tokens are not contiguous at %r" % t)
        if op == "=":
            arr.extend([v] * (b - a + 1))
        else:
            arr.extend(range(a + 1, b + 1))
            arr.append(v)
    return arr


def _list_tokens(vals: list[int]) -> str:
    out, i = [], 0
    while i < len(vals):
        j = i
        while j + 1 < len(vals) and vals[j + 1] == vals[j] + 1:
            j += 1
        out.append(str(vals[i]) if i == j else "%d-%d" % (vals[i], vals[j]))
        i = j + 1
    return " ".join(out)


def _tokens_list(s: str) -> list[int]:
    out: list[int] = []
    for t in s.split():
        if "-" in t:
            a, b = t.split("-")
            out.extend(range(int(a), int(b) + 1))
        else:
            out.append(int(t))
    return out


def layout_to_lines(lay: cfb.Layout) -> list[str]:
    L = ["altium-text-layout 1"]
    L.append("sectors %d dir-start %s mfat-start %s n-mfat %d difat-start %s n-difat %d" % (
        lay.sector_count, _ref(lay.dir_start), _ref(lay.mfat_start), lay.n_mfat, _ref(lay.difat_start), lay.n_difat))
    L.append("fat-sectors " + _list_tokens(lay.fat_sectors))
    L.append("difat-sectors " + _list_tokens(lay.difat_sectors))
    L.append("fat")
    L.extend(_array_tokens(lay.fat))
    L.append("mfat")
    L.extend(_array_tokens(lay.mfat))
    L.append("entries")
    for s in lay.slots:
        if s.path is None:
            L.append("unused %d %s" % (s.index, s.raw.hex()))
        else:
            line = "%d %s c=%d l=%s r=%s d=%s s=%s" % (s.index, qname(s.path), s.color, _ref(s.left), _ref(s.right), _ref(s.child), _ref(s.start))
            if s.size:
                line += " z=%d" % s.size
            L.append(line)
    L.append("patches")
    for off, data in lay.patches:
        L.append("%d %s" % (off, data.hex()))
    return L


def layout_from_lines(lines: list[str]) -> cfb.Layout:
    if not lines or lines[0] != "altium-text-layout 1":
        raise StoreError("unsupported layout file")
    kv = lines[1].split()
    g = dict(zip(kv[0::2], kv[1::2]))
    fat_sectors = _tokens_list(lines[2].split(" ", 1)[1] if " " in lines[2] else "")
    difat_sectors = _tokens_list(lines[3].split(" ", 1)[1] if " " in lines[3] else "")
    sect, cur = {"fat": [], "mfat": [], "entries": [], "patches": []}, None
    for ln in lines[4:]:
        if ln in sect:
            cur = ln
        else:
            sect[cur].append(ln)
    slots = []
    for ln in sect["entries"]:
        if ln.startswith("unused "):
            _, idx, hx = ln.split()
            slots.append(cfb.Slot(int(idx), None, raw=bytes.fromhex(hx)))
            continue
        m = re.fullmatch(r'(\d+) ("(?:[^"]*)") c=(\d+) l=(\S+) r=(\S+) d=(\S+) s=(\S+)(?: z=(\d+))?', ln)
        if not m:
            raise StoreError("bad layout entry %r" % ln)
        slots.append(cfb.Slot(int(m[1]), unqname(m[2]), color=int(m[3]), left=_unref(m[4]), right=_unref(m[5]),
                              child=_unref(m[6]), start=_unref(m[7]), size=int(m[8] or 0)))
    patches = []
    for ln in sect["patches"]:
        off, hx = ln.split()
        patches.append((int(off), bytes.fromhex(hx)))
    return cfb.Layout(int(g["sectors"]), _unref(g["dir-start"]), _unref(g["mfat-start"]), int(g["n-mfat"]),
                      _unref(g["difat-start"]), int(g["n-difat"]), fat_sectors, difat_sectors,
                      _tokens_array(sect["fat"]), _tokens_array(sect["mfat"]), slots, patches)


# ----------------------------------------------------------------------------- dump


def _kv(**kw) -> str:
    return " ".join("%s=%s" % (k, v) for k, v in kw.items())


def _common(n: cfb.Node) -> str:
    """Entry metadata, omitting values that are zero."""
    parts = []
    if n.clsid != b"\0" * 16:
        parts.append("clsid=" + n.clsid.hex())
    for k, v in (("state", n.state_bits), ("created", n.created), ("modified", n.modified)):
        if v:
            parts.append("%s=%d" % (k, v))
    return " ".join(parts)


def _looks_like_zlib(data: bytes) -> bool:
    """Cheap test for the compressed model blobs a full dump keeps out of the item text (it re-compresses to find the level)."""
    if len(data) < 2 or data[0] != 0x78 or ((data[0] << 8) | data[1]) % 31:
        return False
    try:
        zlib.decompressobj().decompress(data, 1)
        return True
    except zlib.error:
        return False


def index_by_file(c: cfb.Cfb) -> dict[str, list[cfb.Node]]:
    """{relative text file: top level entries it holds}: a component is one storage, the library level streams share the root file."""
    index: dict[str, list[cfb.Node]] = {}
    for child in c.root.children:
        f = ROOT_FILE if child.type == cfb.TYPE_STREAM else fname(child.name) + ".txt"
        index.setdefault(f, []).append(child)
    return index


def dump_nodes(nodes: list[cfb.Node]) -> str:
    """Item text of the streams under the given top level entries (without the manifest, layout and blobs of a full dump).

    Comparing some components of a library with tens of megabytes of streams must not encode all of them."""
    lines: list[str] = []
    for top in nodes:
        for n in cfb.walk(top):
            if n.type in (cfb.TYPE_ROOT, cfb.TYPE_STORAGE) or _looks_like_zlib(n.data):
                continue
            lines.append("@@ " + qname(n.path))
            lines.extend(textfmt.encode_stream(n.path, n.data))
    return "\n".join(lines) + "\n" if lines else ""

def dump(buf: bytes, source_name: str, verify: bool = True, tag: str = "", expand_models: bool = True) -> dict[str, bytes]:
    """Library bytes -> {relative path: file bytes}."""
    c = cfb.read(buf)
    h = c.header
    sections: dict[str, list[str]] = {}
    blobs: dict[str, bytes] = {}
    M = [(FORMAT + " " + tag).strip(), "source " + qname(source_name) + " " + _kv(size=len(buf), sha256=_sha(buf))]
    M.append("header " + _kv(minor=h.minor, major=h.major, byte_order=h.byte_order, mini_cutoff=h.mini_cutoff,
                              clsid=h.clsid.hex(), reserved=h.reserved.hex(), transaction=h.transaction_sig,
                              num_dir_sectors=h.num_dir_sectors))
    for n in cfb.walk(c.root):
        common = _common(n)
        if n.type == cfb.TYPE_ROOT:
            M.append(("root " + common).rstrip())
        elif n.type == cfb.TYPE_STORAGE:
            M.append(("storage %s %s" % (qname(n.path), common)).rstrip())
        else:
            data = n.data
            z = _zlib_level(data)
            if z and expand_models:
                level, raw = z
                f = _blob_file(n.path, raw)
                blobs[f] = raw
                codec = "zlib%d" % level
            elif z:
                f = "_blobs/" + "/".join(fname(c) for c in n.path.split("/")) + ".zlib"
                blobs[f] = data
                codec = "blob"
            else:
                f = _stream_file(n.path)
                codec = "items"
                sec = sections.setdefault(f, [])
                sec.append("@@ " + qname(n.path))
                sec.extend(textfmt.encode_stream(n.path, data))
            M.append(("stream %s %s" % (qname(n.path), _kv(size=len(data), sha256=_sha(data)[:16], codec=codec, file=qname(f))
                                        + " " + common)).rstrip())
    files: dict[str, bytes] = {}
    for f, lines in sections.items():
        files[f] = ("\n".join(lines) + "\n").encode("utf-8")
    files.update(blobs)

    # physical layout: whatever the logical content does not reproduce becomes a patch
    lay = c.layout
    built = cfb.assemble(h, c.root, lay)
    lay.patches = cfb.diff_patches(built, buf)
    files[MANIFEST] = ("\n".join(M) + "\n").encode("utf-8")
    files[LAYOUT] = ("\n".join(layout_to_lines(lay)) + "\n").encode("utf-8")
    if verify:
        back = pack(files)
        if back != buf:
            raise StoreError("internal error: text form of %s does not rebuild the original bytes" % source_name)
    return files


# ----------------------------------------------------------------------------- pack

_KV = re.compile(r'(\w+)=("(?:[^"]*)"|\S+)')


def _lines(b: bytes) -> list[str]:
    t = b.decode("utf-8")
    ls = t.split("\n")
    if ls and ls[-1] == "":
        ls.pop()
    return [ln[:-1] if ln.endswith("\r") else ln for ln in ls]


def _split_sections(b: bytes) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur = None
    for ln in _lines(b):
        if ln.startswith("@@ "):
            cur = unqname(ln[3:])
            out[cur] = []
        elif cur is not None:
            out[cur].append(ln)
        elif ln:
            raise StoreError("text before the first section")
    return out


def pack(files: dict[str, bytes], note=None) -> bytes:
    """{relative path: file bytes} -> library bytes. `note` receives informational messages."""
    note = note or (lambda m: None)
    if MANIFEST not in files:
        raise StoreError("missing " + MANIFEST)
    mlines = _lines(files[MANIFEST])
    if not mlines or not mlines[0].startswith(FORMAT):
        raise StoreError("unsupported manifest version %r" % (mlines[:1],))
    header = None
    root = None
    nodes: dict[str, cfb.Node] = {}
    streams: list[tuple[cfb.Node, dict[str, str]]] = []
    section_cache: dict[str, dict[str, list[str]]] = {}
    for ln in mlines[1:]:
        kind, _, rest = ln.partition(" ")
        if kind == "source":
            continue
        if kind == "header":
            g = {k: v for k, v in _KV.findall(rest)}
            header = cfb.Header(int(g["minor"]), int(g["major"]), int(g["byte_order"]), 9, 6, bytes.fromhex(g["reserved"]),
                                int(g["mini_cutoff"]), bytes.fromhex(g["clsid"]), int(g["transaction"]), int(g["num_dir_sectors"]))
            continue
        name_tok = None
        if kind in ("storage", "stream"):
            m = re.match(r'("(?:[^"]*)") ?(.*)', rest)
            name_tok, rest = m[1], m[2]
        g = {k: v for k, v in _KV.findall(rest)}
        common = dict(clsid=bytes.fromhex(g.get("clsid", "00" * 16)), state_bits=int(g.get("state", 0)),
                      created=int(g.get("created", 0)), modified=int(g.get("modified", 0)))
        if kind == "root":
            root = cfb.Node("", "Root Entry", cfb.TYPE_ROOT, **common)
            nodes[""] = root
            continue
        path = unqname(name_tok)
        parent, _, name = path.rpartition("/")
        node = cfb.Node(path, name, cfb.TYPE_STORAGE if kind == "storage" else cfb.TYPE_STREAM, **common)
        if parent not in nodes:
            raise StoreError("entry %r has no parent" % path)
        nodes[parent].children.append(node)
        nodes[path] = node
        if kind == "stream":
            streams.append((node, g))
    if header is None or root is None:
        raise StoreError("manifest lacks header/root")

    pristine = True
    for node, g in streams:
        f = unqname(g["file"])
        if f not in files:
            raise StoreError("missing file " + f)
        codec = g["codec"]
        if codec == "items":
            secs = section_cache.get(f)
            if secs is None:
                secs = section_cache[f] = _split_sections(files[f])
            if node.path not in secs:
                raise StoreError("%s has no section for %r" % (f, node.path))
            node.data = textfmt.decode_stream(secs[node.path])
        elif codec.startswith("zlib"):
            node.data = zlib.compress(files[f], int(codec[4:]))
        elif codec == "blob":
            node.data = files[f]
        else:
            raise StoreError("unknown codec " + codec)
        if len(node.data) != int(g["size"]) or _sha(node.data)[:16] != g["sha256"]:
            pristine = False
    layout = None
    if pristine and LAYOUT in files:
        layout = layout_from_lines(_lines(files[LAYOUT]))
        if not cfb.layout_matches(root, layout, header.mini_cutoff):
            layout = None
    if layout is None:
        note("content was edited or layout is missing: writing a canonical layout (not byte identical to the original)")
        layout = cfb.canonical_layout(header, root)
    return cfb.assemble(header, root, layout)
