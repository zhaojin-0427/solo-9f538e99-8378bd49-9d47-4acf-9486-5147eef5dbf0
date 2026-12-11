"""Flattened Device Tree (DTB) v17 strict parser, canonical emitter and patcher.

This module is self contained (Python standard library only) and works on
``bytes`` blobs.  Every validation failure raises :class:`DtbError` carrying a
stable machine readable ``reason`` which the HTTP layer maps to status 422.

The in-memory tree is a flat array of node records rather than nested Python
dicts so that a 20k-node tree stays well inside a small RSS budget.
"""

from __future__ import annotations

import struct

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

FDT_MAGIC = 0xD00DFEED
FDT_VERSION = 17
FDT_LAST_COMP_VERSION = 16
FDT_HEADER_SIZE = 40

FDT_BEGIN_NODE = 0x00000001
FDT_END_NODE = 0x00000002
FDT_PROP = 0x00000003
FDT_NOP = 0x00000004
FDT_END = 0x00000009

MAX_DEPTH = 32
PHANDLE_INVALID_ZERO = 0x00000000
PHANDLE_INVALID_ALL_ONE = 0xFFFFFFFF

# Property names that carry phandle references by convention.  Anything ending
# in "-phandle"/"-phandles", the well known "interrupt-parent" and caller
# supplied names are treated as references.
DEFAULT_REF_PROPERTIES = ("interrupt-parent",)


class DtbError(ValueError):
    """A validation error. ``reason`` is a stable snake_case identifier."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason + (": " + detail if detail else ""))
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------------------
# In-memory tree representation
# ---------------------------------------------------------------------------


class Node:
    """A tree node with a fixed attribute set (compact, no per-instance dict)."""

    __slots__ = ("name", "parent", "props", "children", "child_started")

    def __init__(self, name: bytes, parent):
        self.name = name
        self.parent = parent
        self.props = []          # list[(name:bytes, value:bytes)]
        self.children = []       # child node indices, tree order
        self.child_started = False


class Tree:
    """A validated device tree stored in parallel arrays.

    Each entry of ``nodes`` is a compact :class:`Node` so that a 20k-node tree
    stays well inside a small RSS budget.  Paths and phandles are indexed
    lazily because many requests never need them.
    """

    def __init__(self, nodes, memreserve):
        self.nodes = nodes
        self.memreserve = memreserve          # list of (address, size)
        self._path_index = None
        self._phandle_index = None
        self._index_to_path = None

    # -- indexing -----------------------------------------------------------

    def build_indexes(self):
        """Populate path and phandle lookup tables."""
        if self._path_index is not None:
            return
        path_index = {}
        phandle_index = {}
        # iterative walk from root so pruned holes do not break ordering
        stack = [(0, b"/")]
        while stack:
            idx, path = stack.pop()
            node = self.nodes[idx]
            path_index[path] = idx
            for pname, pval in node.props:
                if pname in (b"phandle", b"linux,phandle") and len(pval) == 4:
                    phandle_index[struct.unpack(">I", pval)[0]] = idx
            for c in reversed(node.children):
                cpath = (path if path.endswith(b"/") else path + b"/") \
                    + self.nodes[c].name
                stack.append((c, cpath))
        self._path_index = path_index
        self._phandle_index = phandle_index
        # reverse index so node_path() is O(1)
        self._index_to_path = {idx: path for path, idx in path_index.items()}

    @property
    def paths(self):
        self.build_indexes()
        return self._path_index

    @property
    def phandles(self):
        self.build_indexes()
        return self._phandle_index

    def find_path(self, path: str):
        return self.paths.get(path.encode("utf-8"))

    def find_phandle(self, ph: int):
        return self.phandles.get(ph)

    def node_path(self, idx: int) -> str:
        self.build_indexes()
        path = self._index_to_path.get(idx)
        if path is None:
            raise DtbError("internal_error", "node %d missing from path index" % idx)
        return path.decode("utf-8", "replace")

    def get_phandle(self, idx: int):
        for pname, pval in self.nodes[idx].props:
            if pname in (b"phandle", b"linux,phandle") and len(pval) == 4:
                return struct.unpack(">I", pval)[0]
        return None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def _u32(blob: bytes, off: int) -> int:
    return struct.unpack(">I", blob[off:off + 4])[0]


def _cstring(blob: bytes, off: int, limit: int, reason: str) -> bytes:
    end = blob.find(b"\x00", off, limit)
    if end < 0:
        raise DtbError(reason, "no NUL terminator at offset %d" % off)
    return blob[off:end]


def parse_dtb(blob: bytes) -> Tree:
    """Strictly validate and parse a DTB v17 blob."""
    if not isinstance(blob, (bytes, bytearray, memoryview)):
        raise DtbError("bad_parameter", "blob must be bytes")
    blob = bytes(blob)
    size = len(blob)
    if size < FDT_HEADER_SIZE:
        raise DtbError("truncated_blob", "shorter than %d byte header" % FDT_HEADER_SIZE)

    magic, totalsize, off_dt_struct, off_dt_strings, off_mem_rsv, \
        version, last_comp, boot_cpuid, size_dt_strings, size_dt_struct = \
        struct.unpack(">10I", blob[:FDT_HEADER_SIZE])

    if magic != FDT_MAGIC:
        raise DtbError("bad_magic", "0x%08x" % magic)
    if version != FDT_VERSION:
        raise DtbError("bad_version", "version=%d expected 17" % version)
    if totalsize != size:
        if totalsize > size:
            raise DtbError("truncated_blob",
                           "header totalsize %d > actual %d" % (totalsize, size))
        raise DtbError("trailing_bytes",
                       "header totalsize %d < actual %d" % (totalsize, size))

    # memreserve region: starts at off_mem_rsv, ends at off_dt_struct
    for off in (off_mem_rsv, off_dt_struct, off_dt_strings):
        if off < FDT_HEADER_SIZE or off >= size:
            raise DtbError("bad_header_offsets", "offset %d out of bounds" % off)
    if off_dt_struct % 4:
        raise DtbError("misaligned_region", "struct offset not 4-byte aligned")
    if off_dt_strings % 4:
        raise DtbError("misaligned_region", "strings offset not 4-byte aligned")
    if off_mem_rsv % 8:
        raise DtbError("misaligned_region", "memrsv offset not 8-byte aligned")
    if size_dt_struct % 4:
        raise DtbError("misaligned_region", "struct size must be a multiple of 4")
    if off_dt_struct + size_dt_struct > size or off_dt_strings + size_dt_strings > size:
        raise DtbError("region_out_of_bounds", "a region extends past totalsize")
    # regions must not overlap (memreserve, struct, strings)
    rsv_end = off_dt_struct
    struct_end = off_dt_struct + size_dt_struct
    strings_end = off_dt_strings + size_dt_strings
    regions = sorted([
        (off_mem_rsv, rsv_end, "memreserve"),
        (off_dt_struct, struct_end, "struct"),
        (off_dt_strings, strings_end, "strings"),
    ])
    for (a, b, an), (c, d, bn) in zip(regions, regions[1:]):
        if c < b:
            raise DtbError("region_overlap", "%s and %s overlap" % (an, bn))

    # ---- memory reservation block -----------------------------------------
    memreserve = []
    p = off_mem_rsv
    if p < rsv_end:
        while True:
            if p + 16 > rsv_end:
                raise DtbError("truncated_memrsv", "entry runs past struct region")
            addr, rsize = struct.unpack(">QQ", blob[p:p + 16])
            p += 16
            if addr == 0 and rsize == 0:
                break
            memreserve.append((addr, rsize))
    # every byte between the terminator and off_dt_struct must be zero padding
    if any(blob[p:rsv_end]):
        raise DtbError("bad_memrsv_padding", "non-zero memrsv padding")

    # ---- strings block -----------------------------------------------------
    strings_start = off_dt_strings
    strings_end = off_dt_strings + size_dt_strings
    if size_dt_strings and blob[strings_end - 1] != 0:
        raise DtbError("strings_not_terminated", "strings block lacks zero terminator")

    # ---- structure block ---------------------------------------------------
    nodes = []
    stack = []                     # node indices currently open
    depth = 0
    p = off_dt_struct
    limit = struct_end

    def new_node(name: bytes, parent):
        idx = len(nodes)
        nodes.append(Node(name, parent))
        return idx

    first = True
    while p < limit:
        token = _u32(blob, p)
        p += 4
        if token == FDT_NOP:
            continue
        if token == FDT_BEGIN_NODE:
            if first and depth == 0:
                name = _cstring(blob, p, limit, "node_name_unterminated")
            else:
                name = _cstring(blob, p, limit, "node_name_unterminated")
            nlen = len(name) + 1
            p += nlen
            pad = (4 - (nlen % 4)) % 4
            if p + pad > limit:
                raise DtbError("truncated_struct", "node name padding past region")
            if any(blob[p:p + pad]):
                raise DtbError("bad_struct_padding", "non-zero node name padding")
            p += pad
            if first:
                if depth != 0 or name != b"":
                    raise DtbError("bad_root_node", "first node must be root ''")
                idx = new_node(b"", None)
                first = False
            else:
                if depth == 0:
                    raise DtbError("unexpected_node", "second root-level node")
                if b"/" in name:
                    raise DtbError("bad_node_name", "node name contains '/'")
                parent = stack[-1]
                idx = new_node(name, parent)
                nodes[parent].children.append(idx)
                nodes[parent].child_started = True
            stack.append(idx)
            depth += 1
            if depth > MAX_DEPTH:
                raise DtbError("depth_exceeded", "more than %d nesting levels" % MAX_DEPTH)
        elif token == FDT_END_NODE:
            if not stack:
                raise DtbError("unmatched_end_node", "END_NODE without BEGIN_NODE")
            stack.pop()
            depth -= 1
        elif token == FDT_PROP:
            if not stack:
                raise DtbError("property_outside_node", "PROP with no open node")
            if p + 8 > limit:
                raise DtbError("truncated_struct", "property header past region")
            plen, poff = struct.unpack(">II", blob[p:p + 8])
            p += 8
            if poff >= size_dt_strings:
                raise DtbError("bad_string_offset", "property name offset %d" % poff)
            pname = _cstring(blob, strings_start + poff, strings_end,
                             "property_name_unterminated")
            if p + plen > limit:
                raise DtbError("truncated_struct", "property value past region")
            pval = blob[p:p + plen]
            p += plen
            pad = (4 - (plen % 4)) % 4
            if p + pad > limit:
                raise DtbError("truncated_struct", "property padding past region")
            if any(blob[p:p + pad]):
                raise DtbError("bad_struct_padding", "non-zero property padding")
            p += pad
            cur = nodes[stack[-1]]
            if cur.child_started:
                raise DtbError("property_after_child",
                               "property %r appears after child node" % pname)
            if any(pn == pname for pn, _ in cur.props):
                raise DtbError("duplicate_property",
                               "duplicate property %r" % pname)
            cur.props.append((pname, pval))
        elif token == FDT_END:
            if stack or depth != 0:
                raise DtbError("unclosed_node", "FDT_END with unclosed nodes")
            # remaining bytes must all be NOP
            while p < limit:
                if _u32(blob, p) != FDT_NOP:
                    raise DtbError("bad_token", "token after FDT_END")
                p += 4
            break
        else:
            raise DtbError("bad_token", "unknown token 0x%08x at %d" % (token, p - 4))
    else:
        raise DtbError("missing_end", "structure block lacks FDT_END")

    if first:
        raise DtbError("empty_tree", "no root node")

    # duplicate sibling node names
    for idx, node in enumerate(nodes):
        seen = set()
        for c in node.children:
            nm = nodes[c].name
            if nm in seen:
                raise DtbError("duplicate_node",
                               "duplicate sibling %r under node %d" % (nm, idx))
            seen.add(nm)

    tree = Tree(nodes, memreserve)

    # phandle well-formedness and uniqueness
    seen_ph = set()
    for idx, node in enumerate(nodes):
        for pname, pval in node.props:
            if pname in (b"phandle", b"linux,phandle"):
                if len(pval) != 4:
                    raise DtbError("bad_phandle_width",
                                   "phandle in node %d is not 4 bytes" % idx)
                ph = struct.unpack(">I", pval)[0]
                if ph == PHANDLE_INVALID_ZERO:
                    raise DtbError("bad_phandle_value", "phandle 0 in node %d" % idx)
                if ph == PHANDLE_INVALID_ALL_ONE:
                    raise DtbError("bad_phandle_value",
                                   "phandle 0xffffffff in node %d" % idx)
                if ph in seen_ph:
                    raise DtbError("duplicate_phandle",
                                   "phandle 0x%x used more than once" % ph)
                seen_ph.add(ph)
    return tree


# ---------------------------------------------------------------------------
# Canonical emission
# ---------------------------------------------------------------------------


def _pad4(buf: bytearray) -> None:
    while len(buf) % 4:
        buf.append(0)


def _pad8(buf: bytearray) -> None:
    while len(buf) % 8:
        buf.append(0)


def emit_dtb(tree: Tree) -> bytes:
    """Serialize a tree into a canonical DTB.

    Canonical means: no NOP tokens, no unreferenced strings (the string block
    contains exactly the property names used), deterministic order, proper
    zero padding and a regenerated header.
    """
    # Build string table from referenced property names only.
    string_offsets = {}
    strings = bytearray()

    def intern(name: bytes) -> int:
        off = string_offsets.get(name)
        if off is not None:
            return off
        off = len(strings)
        string_offsets[name] = off
        strings.extend(name)
        strings.append(0)
        return off

    # Emit structure block first so we know its size.
    sbuf = bytearray()
    # iterative pre-order walk
    stack = [(0, False)]
    while stack:
        idx, closed = stack.pop()
        node = tree.nodes[idx]
        if closed:
            sbuf.extend(struct.pack(">I", FDT_END_NODE))
            continue
        sbuf.extend(struct.pack(">I", FDT_BEGIN_NODE))
        sbuf.extend(node.name)
        sbuf.append(0)
        _pad4(sbuf)
        for pname, pval in node.props:
            off = intern(pname)
            sbuf.extend(struct.pack(">III", FDT_PROP, len(pval), off))
            sbuf.extend(pval)
            _pad4(sbuf)
        # push in reverse so children are visited in original order; each
        # child's open frame must sit above its own close frame.
        for c in reversed(node.children):
            stack.append((c, True))
            stack.append((c, False))
    sbuf.extend(struct.pack(">I", FDT_END_NODE))   # close root
    sbuf.extend(struct.pack(">I", FDT_END))
    _pad4(sbuf)

    # memrsv block
    rsv = bytearray()
    for addr, rsize in tree.memreserve:
        rsv.extend(struct.pack(">QQ", addr, rsize))
    rsv.extend(struct.pack(">QQ", 0, 0))
    _pad8(rsv)

    off_mem_rsv = FDT_HEADER_SIZE
    off_dt_struct = off_mem_rsv + len(rsv)
    off_dt_strings = off_dt_struct + len(sbuf)
    total = off_dt_strings + len(strings)

    header = struct.pack(
        ">10I",
        FDT_MAGIC,
        total,
        off_dt_struct,
        off_dt_strings,
        off_mem_rsv,
        FDT_VERSION,
        FDT_LAST_COMP_VERSION,
        0,                      # boot_cpuid_phys
        len(strings),
        len(sbuf),
    )
    return bytes(header) + bytes(rsv) + bytes(sbuf) + bytes(strings)


def canonicalize(blob: bytes) -> bytes:
    """Validate then re-emit a blob in canonical form."""
    return emit_dtb(parse_dtb(blob))


# ---------------------------------------------------------------------------
# Patching / derivation
# ---------------------------------------------------------------------------


def _is_ref_property(name: bytes, extra_refs) -> bool:
    if name.decode("utf-8", "replace") in extra_refs:
        return True
    if name == b"interrupt-parent":
        return True
    return name.endswith(b"-phandle") or name.endswith(b"-phandles")


def _encode_value(spec, where: str) -> bytes:
    """Convert a JSON property description into raw DTB bytes."""
    if isinstance(spec, str):
        if spec.startswith("0x") or spec.startswith("0X"):
            hexpart = spec[2:]
            if len(hexpart) % 2 or any(c not in "0123456789abcdefABCDEF"
                                       for c in hexpart):
                raise DtbError("bad_parameter",
                               "%s: malformed hex byte string" % where)
            try:
                return bytes.fromhex(hexpart)
            except ValueError as exc:
                raise DtbError("bad_parameter", "%s: %s" % (where, exc))
        return spec.encode("utf-8") + b"\x00"
    if isinstance(spec, list):
        if not spec:
            raise DtbError("bad_parameter", "%s: u32 list must be non-empty" % where)
        out = bytearray()
        for j, v in enumerate(spec):
            if isinstance(v, bool) or not isinstance(v, int):
                raise DtbError("bad_parameter",
                               "%s[%d]: u32 entries must be integers" % (where, j))
            if not 0 <= v <= 0xFFFFFFFF:
                raise DtbError("bad_parameter",
                               "%s[%d]: value 0x%x outside u32" % (where, j, v))
            out.extend(struct.pack(">I", v))
        return bytes(out)
    raise DtbError("bad_parameter",
                   "%s: value must be string, hex string or u32 list" % where)


def _split_path(path: str):
    if not isinstance(path, str) or not path.startswith("/"):
        raise DtbError("bad_parameter", "path must be an absolute string: %r" % path)
    if path == "/":
        return []
    parts = path.split("/")[1:]
    if any(part == "" for part in parts):
        raise DtbError("bad_parameter", "path has empty component: %r" % path)
    return parts


def apply_patch(tree: Tree, patch: dict) -> Tree:
    """Apply a derivation patch to a parsed tree, returning a new Tree.

    The input tree is not modified; nodes are copied on demand.
    """
    if not isinstance(patch, dict):
        raise DtbError("bad_parameter", "patch must be an object")

    base_path = patch.get("base_path", "/")
    base_parts = _split_path(base_path)
    extra_refs = set(patch.get("ref_properties", []))
    if not all(isinstance(r, str) for r in extra_refs):
        raise DtbError("bad_parameter", "ref_properties must be strings")

    ops = patch.get("ops", [])
    if not isinstance(ops, list):
        raise DtbError("bad_parameter", "ops must be a list")

    # Deep copy the flat node table; entries are compact and this keeps the
    # original tree untouched (derived boards are decoupled from base boards).
    nodes = []
    for n in tree.nodes:
        copy = Node(n.name, n.parent)
        copy.props = list(n.props)
        copy.children = list(n.children)
        copy.child_started = n.child_started
        nodes.append(copy)
    new_tree = Tree(nodes, list(tree.memreserve))

    # locate base node
    base_idx = 0
    cur = 0
    for part in base_parts:
        nxt = None
        for c in nodes[cur].children:
            if nodes[c].name.decode("utf-8", "replace") == part:
                nxt = c
                break
        if nxt is None:
            raise DtbError("base_path_not_found", "/".join([""] + base_parts))
        cur = nxt
    base_idx = cur

    def find_or_create(parent_idx: int, name: str) -> int:
        for c in nodes[parent_idx].children:
            if nodes[c].name.decode("utf-8", "replace") == name:
                return c
        idx = len(nodes)
        new = Node(name.encode("utf-8"), parent_idx)
        new.child_started = bool(nodes[parent_idx].children)
        nodes.append(new)
        nodes[parent_idx].children.append(idx)
        nodes[parent_idx].child_started = True
        return idx

    def resolve(path: str, create: bool, where: str):
        parts = _split_path(path)
        idx = 0
        for part in parts:
            nxt = None
            for c in nodes[idx].children:
                if nodes[c].name.decode("utf-8", "replace") == part:
                    nxt = c
                    break
            if nxt is None:
                if create:
                    nxt = find_or_create(idx, part)
                else:
                    raise DtbError("path_not_found", "%s: %r" % (where, path))
            idx = nxt
        return idx

    for opno, op in enumerate(ops):
        if not isinstance(op, dict) or "op" not in op:
            raise DtbError("bad_parameter", "ops[%d] must be object with 'op'" % opno)
        kind = op["op"]
        where = "ops[%d]" % opno
        if kind == "set":
            path = op.get("path")
            prop = op.get("property")
            if not isinstance(path, str) or not isinstance(prop, str) or not prop:
                raise DtbError("bad_parameter", where + " needs path/property strings")
            idx = resolve(path, create=False, where=where)
            value = _encode_value(op.get("value"), where + ".value")
            pname = prop.encode("utf-8")
            # replace if exists, otherwise append (dedup keeps a single prop)
            replaced = False
            for j, (pn, _pv) in enumerate(nodes[idx].props):
                if pn == pname:
                    nodes[idx].props[j] = (pname, value)
                    replaced = True
                    break
            if not replaced:
                nodes[idx].props.append((pname, value))
        elif kind == "add_node":
            path = op.get("path")
            if not isinstance(path, str) or not path.startswith("/") or path == "/":
                raise DtbError("bad_parameter", where + " needs non-root node path")
            idx = resolve(path, create=True, where=where)  # dedup: existing node kept
            for prop, spec in (op.get("properties") or {}).items():
                if not isinstance(prop, str) or not prop:
                    raise DtbError("bad_parameter", where + " bad property name")
                pname = prop.encode("utf-8")
                value = _encode_value(spec, where + ".properties." + prop)
                if any(pn == pname for pn, _ in nodes[idx].props):
                    # dedup: existing property is retained
                    continue
                nodes[idx].props.append((pname, value))
        elif kind == "remove_property":
            path = op.get("path")
            prop = op.get("property")
            if not isinstance(path, str) or not isinstance(prop, str) or not prop:
                raise DtbError("bad_parameter", where + " needs path/property strings")
            idx = resolve(path, create=False, where=where)
            pname = prop.encode("utf-8")
            before = len(nodes[idx].props)
            nodes[idx].props = [(pn, pv) for pn, pv in nodes[idx].props
                                   if pn != pname]
            if len(nodes[idx].props) == before:
                raise DtbError("path_not_found",
                               "%s: property %r not found" % (where, prop))
        elif kind == "prune":
            if op.get("path") is not None:
                idx = resolve(op["path"], create=False, where=where)
            else:
                idx = base_idx
            # collect subtree via iterative walk and unlink it
            parent = nodes[idx].parent
            if parent is None:
                raise DtbError("bad_parameter", where + " cannot prune root")
            nodes[parent].children = [c for c in nodes[parent].children
                                         if c != idx]
        else:
            raise DtbError("bad_parameter", where + " unknown op %r" % kind)

    # ---- status=disabled subtree pruning (scoped to the base path) --------
    if patch.get("prune_disabled", False):
        # collect every node reachable inside the base subtree so pruning is
        # anchored to base_path rather than applied globally
        base_scope = set()
        walk = [base_idx]
        while walk:
            cur = walk.pop()
            base_scope.add(cur)
            walk.extend(nodes[cur].children)
        disabled = []
        for idx in base_scope:
            if idx == base_idx:
                # keep the base node itself even if it carries status
                continue
            node = nodes[idx]
            for pname, pval in node.props:
                if pname == b"status":
                    if pval.rstrip(b"\x00") == b"disabled":
                        disabled.append(idx)
                    break
        for idx in disabled:
            parent = nodes[idx].parent
            if parent is None:
                continue
            # node may already have been removed as part of a larger subtree
            if idx in nodes[parent].children:
                nodes[parent].children = [c for c in nodes[parent].children
                                             if c != idx]

    # ---- phandle uniqueness and reference integrity -----------------------
    new_tree.build_indexes()
    # only reachable nodes count: pruned subtrees stay in the flat array but
    # must not participate in uniqueness or dangling-reference checks.
    reachable = set(new_tree._index_to_path.keys())
    seen_ph = set()
    for idx in reachable:
        node = nodes[idx]
        for pname, pval in node.props:
            if pname in (b"phandle", b"linux,phandle"):
                if len(pval) != 4:
                    raise DtbError("bad_phandle_width",
                                   "phandle in node %d not 4 bytes" % idx)
                ph = struct.unpack(">I", pval)[0]
                if ph == PHANDLE_INVALID_ZERO or ph == PHANDLE_INVALID_ALL_ONE:
                    raise DtbError("bad_phandle_value",
                                   "phandle 0x%x in node %d" % (ph, idx))
                if ph in seen_ph:
                    raise DtbError("phandle_collision",
                                   "phandle 0x%x duplicated" % ph)
                seen_ph.add(ph)

    for idx in reachable:
        node = nodes[idx]
        for pname, pval in node.props:
            if not _is_ref_property(pname, extra_refs):
                continue
            if len(pval) == 0 or len(pval) % 4 != 0:
                raise DtbError("ref_bad_width",
                               "reference property %r must be a positive "
                               "multiple of 4 bytes" % pname)
            for k in range(0, len(pval), 4):
                ph = struct.unpack(">I", pval[k:k + 4])[0]
                if ph not in new_tree.phandles:
                    raise DtbError("dangling_reference",
                                   "property %r references missing phandle 0x%x"
                                   % (pname, ph))
    # rebuild indexes after all mutations
    new_tree._path_index = None
    new_tree._phandle_index = None
    new_tree._index_to_path = None
    new_tree.build_indexes()
    return new_tree
