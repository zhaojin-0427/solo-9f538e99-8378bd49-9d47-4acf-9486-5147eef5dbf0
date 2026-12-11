"""Persistent storage for the device tree service.

Layout under the data directory::

    meta.json          board registry, PIDs, blob reference counts
    blobs/<sha256>     content addressed canonical DTB bytes
    tmp/               regenerable materialization results and atomic writes

Only base-board blobs and small patch records occupy persistent space.
Derived boards are stored as patches and materialized on demand, so 48
derivations of a large base board cost almost no volume.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import struct
import tempfile
import threading

from . import dtb

NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
MAX_UPLOAD = 32 * 1024 * 1024


class StoreError(Exception):
    def __init__(self, status: int, reason: str, detail: str = ""):
        super().__init__(reason + (": " + detail if detail else ""))
        self.status = status
        self.reason = reason
        self.detail = detail


def validate_name(name: str) -> None:
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise StoreError(422, "bad_name",
                         "name must be 1-64 chars [A-Za-z0-9_.-], got %r" % name)


class Store:
    def __init__(self, data_dir: str):
        self.data_dir = os.path.abspath(data_dir)
        self.blobs_dir = os.path.join(self.data_dir, "blobs")
        self.tmp_dir = os.path.join(self.data_dir, "tmp")
        os.makedirs(self.blobs_dir, exist_ok=True)
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.meta_path = os.path.join(self.data_dir, "meta.json")
        self.lock = threading.RLock()
        self._load()

    # ------------------------------------------------------------------ meta

    def _load(self):
        if os.path.exists(self.meta_path):
            with open(self.meta_path, "r", encoding="utf-8") as fh:
                self.meta = json.load(fh)
        else:
            self.meta = {"next_pid": 1, "boards": {}, "blob_refs": {}}
        self.meta.setdefault("next_pid", 1)
        self.meta.setdefault("boards", {})
        self.meta.setdefault("blob_refs", {})

    def _save_locked(self):
        """Atomically persist metadata (caller holds the lock)."""
        fd, path = tempfile.mkstemp(prefix="meta.", dir=self.tmp_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self.meta, fh, separators=(",", ":"), sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(path, self.meta_path)
        finally:
            if os.path.exists(path):
                os.unlink(path)

    # ----------------------------------------------------------------- blobs

    def _put_blob_locked(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        path = os.path.join(self.blobs_dir, digest)
        if not os.path.exists(path):
            fd, tmp = tempfile.mkstemp(prefix="blob.", dir=self.tmp_dir)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        self.meta["blob_refs"][digest] = self.meta["blob_refs"].get(digest, 0) + 1
        return digest

    def _drop_blob_locked(self, digest: str):
        refs = self.meta["blob_refs"].get(digest, 0) - 1
        if refs <= 0:
            self.meta["blob_refs"].pop(digest, None)
            path = os.path.join(self.blobs_dir, digest)
            if os.path.exists(path):
                os.unlink(path)
        else:
            self.meta["blob_refs"][digest] = refs

    def _open_blob(self, digest: str):
        # Open while holding the lock so a concurrent delete cannot unlink the
        # path before open(); the returned fd keeps the bytes alive on Linux
        # even if GC unlinks the directory entry (snapshot semantics).
        return open(os.path.join(self.blobs_dir, digest), "rb")

    # -------------------------------------------------------------- registry

    def list_boards(self):
        with self.lock:
            return [self._public_locked(name) for name in sorted(self.meta["boards"])]

    def get_board(self, name: str):
        with self.lock:
            rec = self.meta["boards"].get(name)
            if rec is None:
                raise StoreError(404, "board_not_found", name)
            return self._public_locked(name)

    def _public_locked(self, name: str):
        rec = self.meta["boards"][name]
        out = {"name": name, "pid": rec["pid"], "kind": rec["kind"],
               "created_at": rec.get("created_at"),
               "updated_at": rec.get("updated_at")}
        if rec["kind"] == "derived":
            out["parent"] = rec["parent"]
            out["base_path"] = rec.get("base_path", "/")
        out["base_digest"] = rec.get("base_digest")
        out["canonical_size"] = rec.get("canonical_size")
        return out

    def register_base(self, name: str, raw: bytes):
        """Validate + canonicalize an uploaded DTB and register/update it."""
        validate_name(name)
        if not isinstance(raw, (bytes, bytearray)):
            raise StoreError(422, "bad_parameter", "body must be raw DTB bytes")
        if len(raw) == 0:
            raise StoreError(422, "empty_body", "no DTB bytes received")
        if len(raw) > MAX_UPLOAD:
            raise StoreError(413, "payload_too_large",
                             "upload exceeds %d bytes" % MAX_UPLOAD)
        try:
            canonical = dtb.canonicalize(bytes(raw))
        except dtb.DtbError as exc:
            # Bad stream rejected before any state change: PIDs and stored
            # boards are untouched.
            raise StoreError(422, exc.reason, exc.detail)
        with self.lock:
            now = _now()
            digest = self._put_blob_locked(canonical)
            existing = self.meta["boards"].get(name)
            if existing is None:
                pid = self.meta["next_pid"]
                self.meta["next_pid"] += 1
                rec = {"pid": pid, "kind": "base", "created_at": now,
                       "base_digest": digest, "chain": [],
                       "canonical_size": len(canonical)}
            else:
                if existing["kind"] != "base":
                    raise StoreError(409, "name_conflict",
                                     "%r already exists as a derived board" % name)
                self._drop_blob_locked(existing["base_digest"])
                rec = dict(existing)
                rec["base_digest"] = digest
                rec["canonical_size"] = len(canonical)
            rec["updated_at"] = now
            self.meta["boards"][name] = rec
            self._save_locked()
            return self._public_locked(name)

    def delete_board(self, name: str):
        validate_name(name)
        with self.lock:
            rec = self.meta["boards"].get(name)
            if rec is None:
                raise StoreError(404, "board_not_found", name)
            # every board holds a reference to the immutable base blob it was
            # materialized from; dropping the board releases that reference so
            # derived boards survive deletion of their original parent.
            self._drop_blob_locked(rec["base_digest"])
            del self.meta["boards"][name]
            self._save_locked()
            return {"deleted": name, "pid": rec["pid"]}

    def derive(self, name: str, parent_name: str, patch: dict):
        validate_name(name)
        validate_name(parent_name)
        if not isinstance(patch, dict):
            raise StoreError(422, "bad_parameter", "patch must be a JSON object")
        with self.lock:
            parent = self.meta["boards"].get(parent_name)
            if parent is None:
                raise StoreError(404, "board_not_found", parent_name)
            existing = self.meta["boards"].get(name)
            if existing is not None and existing["kind"] != "derived":
                raise StoreError(409, "name_conflict",
                                 "%r already exists as a base board" % name)
            # Materialize the parent chain, apply the patch, validate fully.
            parent_blob = self._materialize_bytes_locked(parent_name)
            tree = dtb.parse_dtb(parent_blob)
            try:
                new_tree = dtb.apply_patch(tree, patch)
                canonical = dtb.emit_dtb(new_tree)
                # re-parse the emitted blob to guarantee round-trip validity
                dtb.parse_dtb(canonical)
            except dtb.DtbError as exc:
                status = 409 if exc.reason in (
                    "phandle_collision", "dangling_reference") else 422
                raise StoreError(status, exc.reason, exc.detail)

            # Freeze the full derivation chain plus the immutable base blob
            # digest.  The derived board is then self contained: later updates
            # or deletion of any ancestor (including the named parent) cannot
            # change or break it.
            parent_chain = list(parent.get("chain", []))
            base_digest = parent["base_digest"]
            chain = parent_chain + [{
                "patch": json.loads(json.dumps(patch)),  # deep copy
                "base_path": patch.get("base_path", "/"),
            }]
            # hold a reference so the base blob is garbage collected only once
            # every board derived from it is gone.
            self.meta["blob_refs"][base_digest] = \
                self.meta["blob_refs"].get(base_digest, 0) + 1

            now = _now()
            if existing is None:
                pid = self.meta["next_pid"]
                self.meta["next_pid"] += 1
                rec = {"pid": pid, "kind": "derived", "created_at": now}
            else:
                # re-derivation: release the old base reference first
                self._drop_blob_locked(existing["base_digest"])
                rec = dict(existing)
            rec.update({
                "parent": parent_name,
                "chain": chain,
                "base_digest": base_digest,
                "base_path": patch.get("base_path", "/"),
                "canonical_size": len(canonical),
                "updated_at": now,
            })
            self.meta["boards"][name] = rec
            self._save_locked()
            return self._public_locked(name)

    # ---------------------------------------------------------- materialize

    def _read_blob_locked(self, digest: str) -> bytes:
        with self._open_blob(digest) as fh:
            return fh.read()

    def _materialize_bytes_locked(self, name: str) -> bytes:
        """Materialize a board to canonical DTB bytes.

        Derived boards replay their frozen patch chain on top of the immutable
        base blob captured at creation time, so the result never changes even
        if the parent board is later updated or removed.
        """
        rec = self.meta["boards"][name]
        data = self._read_blob_locked(rec["base_digest"])
        for step in rec.get("chain", []):
            tree = dtb.parse_dtb(data)
            data = dtb.emit_dtb(dtb.apply_patch(tree, step["patch"]))
        return data

    def _materialize_locked(self, name: str):
        """Materialize a board to an open, unlinked temporary file.

        Returns an open binary file object positioned at 0.  For base boards
        the blob directory file is opened directly (content is immutable).
        """
        rec = self.meta["boards"][name]
        if rec["kind"] == "base":
            return self._open_blob(rec["base_digest"])

        data = self._materialize_bytes_locked(name)
        out_fd, out_path = tempfile.mkstemp(prefix="mat.", dir=self.tmp_dir)
        with os.fdopen(out_fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        f = open(out_path, "rb")
        os.unlink(out_path)   # unlinked: stays alive while open, auto reclaimed
        return f

    def open_dtb(self, name: str):
        """Return an open file-like object streaming canonical DTB bytes."""
        with self.lock:
            if name not in self.meta["boards"]:
                raise StoreError(404, "board_not_found", name)
            return self._materialize_locked(name)

    # ------------------------------------------------------------- queries

    def node_by_path(self, name: str, path: str):
        with self.lock:
            if name not in self.meta["boards"]:
                raise StoreError(404, "board_not_found", name)
            tree = dtb.parse_dtb(self._materialize_bytes_locked(name))
            idx = tree.find_path(path)
            if idx is None:
                raise StoreError(404, "node_not_found", path)
            return self._node_payload(tree, idx)

    def node_by_phandle(self, name: str, phandle: int):
        if isinstance(phandle, bool) or not isinstance(phandle, int):
            raise StoreError(422, "bad_parameter", "phandle must be an integer")
        if not 0 <= phandle <= 0xFFFFFFFF:
            raise StoreError(422, "bad_parameter", "phandle outside u32 range")
        with self.lock:
            if name not in self.meta["boards"]:
                raise StoreError(404, "board_not_found", name)
            tree = dtb.parse_dtb(self._materialize_bytes_locked(name))
            idx = tree.find_phandle(phandle)
            if idx is None:
                raise StoreError(404, "node_not_found", "phandle 0x%x" % phandle)
            return self._node_payload(tree, idx)

    def _node_payload(self, tree: dtb.Tree, idx: int):
        node = tree.nodes[idx]
        props = []
        for pname, pval in node.props:
            entry = {"name": pname.decode("utf-8", "replace"),
                     "size": len(pval), "hex": pval.hex()}
            if len(pval) % 4 == 0 and len(pval) > 0:
                entry["u32"] = list(struct.unpack(
                    ">%dI" % (len(pval) // 4), pval))
            if pval.endswith(b"\x00") and b"\x00" not in pval[:-1]:
                entry["string"] = pval[:-1].decode("utf-8", "replace")
            props.append(entry)
        return {
            "path": tree.node_path(idx),
            "name": node.name.decode("utf-8", "replace"),
            "phandle": tree.get_phandle(idx),
            "properties": props,
            "children": [tree.node_path(c) for c in node.children],
        }

    def pids(self):
        with self.lock:
            return {"next_pid": self.meta["next_pid"],
                    "boards": {n: r["pid"]
                               for n, r in sorted(self.meta["boards"].items())}}

    def volume(self):
        with self.lock:
            total = 0
            files = 0
            for root, _dirs, names in os.walk(self.data_dir):
                for nm in names:
                    try:
                        total += os.path.getsize(os.path.join(root, nm))
                    except OSError:
                        pass
                    files += 1
            blob_bytes = 0
            for digest, refs in self.meta["blob_refs"].items():
                p = os.path.join(self.blobs_dir, digest)
                if os.path.exists(p):
                    blob_bytes += os.path.getsize(p)
            return {
                "data_dir": self.data_dir,
                "used_bytes": total,
                "file_count": files,
                "blob_bytes": blob_bytes,
                "board_count": len(self.meta["boards"]),
                "derived_count": sum(1 for r in self.meta["boards"].values()
                                     if r["kind"] == "derived"),
                "next_pid": self.meta["next_pid"],
            }


def _now() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
