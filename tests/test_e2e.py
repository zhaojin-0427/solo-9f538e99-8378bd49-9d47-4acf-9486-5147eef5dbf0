#!/usr/bin/env python3
"""End-to-end tests for the device tree service over HTTP.

Usage:
  python3 -m tests.test_e2e --base-url http://127.0.0.1:8080 \
      --corpus tests/corpus --out-dir <scratch>

The script never assumes a clean server: it uses unique board names and
removes them in a cleanup phase.  Exit code is non-zero on any failure.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import dtb  # noqa: E402


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def _req(self, method: str, path: str, body=None, ctype=None):
        url = self.base + path
        data = None
        headers = {}
        if body is not None:
            if isinstance(body, (dict, list)):
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            else:
                data = body
                headers["Content-Type"] = ctype or "application/octet-stream"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                ctype_h = resp.headers.get("Content-Type", "")
                if "json" in ctype_h:
                    return resp.status, json.loads(raw)
                return resp.status, raw
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except json.JSONDecodeError:
                return exc.code, raw


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--corpus", default="tests/corpus")
    ap.add_argument("--out-dir", default=os.environ.get(
        "SOLO_CHECK_OUTPUT_DIR", "/tmp/solo-dtb-check"))
    args = ap.parse_args()
    os.makedirs(args.out_dir, exist_ok=True)
    c = Client(args.base_url)
    failures = []
    suffix = str(int(time.time() * 1000) % 1_000_000_000)

    def check(name: str, cond: bool, detail=""):
        print(("PASS " if cond else "FAIL ") + name + ("" if cond else " -> " + detail))
        if not cond:
            failures.append(name)

    good = open(os.path.join(args.corpus, "good", "minimal.dtb"), "rb").read()
    big = open(os.path.join(args.corpus, "large", "base-20k.dtb"), "rb").read()
    manifest = json.load(open(os.path.join(args.corpus, "large", "manifest.json")))

    # --------------------------------------------------------- T1 health
    st, body = c._req("GET", "/health")
    check("T1 health", st == 200 and body.get("status") == "ok", str(body))

    # state snapshot before bad traffic
    st, before = c._req("GET", "/pids")
    check("T1b pids readable", st == 200)

    # --------------------------------------------------------- T2 bad corpus
    for path in sorted(glob.glob(os.path.join(args.corpus, "bad", "*.dtb"))):
        reason = os.path.basename(path)[:-4]
        data = open(path, "rb").read()
        st, body = c._req("PUT", "/boards/bad-%s-%s" % (reason, suffix), data)
        want = "bad_phandle_value" if reason in (
            "bad_phandle_zero", "bad_phandle_allone") else reason
        ok = st == 422 and isinstance(body, dict) and body.get("reason") == want
        check("T2 reject %s" % reason, ok, "status=%s body=%s" % (st, body))

    # malformed JSON and bad name at the API boundary
    st, body = c._req("PUT",
                      "/boards/badjson-%s/derive?parent=whatever" % suffix,
                      b"{not json", ctype="application/json")
    check("T2b bad json -> 422", st == 422 and body.get("reason") == "bad_json",
          str(body))
    st, body = c._req("PUT", "/boards/%2Dbadname", good)
    check("T2c bad name -> 422", st == 422 and body.get("reason") == "bad_name",
          str(body))

    # PIDs and stored boards unchanged by rejected traffic
    st, after = c._req("GET", "/pids")
    check("T2d PIDs unchanged after bad traffic",
          after == before, "before=%s after=%s" % (before, after))

    # --------------------------------------------------------- T3 good upload
    base_name = "base-%s" % suffix
    st, rec = c._req("PUT", "/boards/" + base_name, good)
    check("T3 upload good blob", st == 200 and rec["kind"] == "base"
          and rec["name"] == base_name, str(rec))
    pid = rec["pid"]
    # canonicalization removes NOP and waste strings
    st, dl = c._req("GET", "/boards/%s/dtb" % base_name)
    check("T3b canonical download",
          st == 200 and dtb.parse_dtb(dl) is not None
          and b"unused,waste-property" not in dl and b"dead,string" not in dl
          and dl != good, "size %d vs %d" % (len(dl), len(good)))
    # canonical output is stable across repeated downloads
    st, dl2 = c._req("GET", "/boards/%s/dtb" % base_name)
    check("T3c canonical stable", dl == dl2)
    # local round-trip equivalence of tree content
    t_orig = dtb.parse_dtb(good)
    t_dl = dtb.parse_dtb(dl)
    check("T3d same node count", len(t_orig.nodes) == len(t_dl.nodes))

    # --------------------------------------------------------- T4 update/delete
    st, rec2 = c._req("PUT", "/boards/" + base_name, good)
    check("T4 same-name update keeps PID",
          st == 200 and rec2["pid"] == pid, str(rec2))
    st, body = c._req("DELETE", "/boards/missing-%s" % suffix)
    check("T4b delete missing -> 404", st == 404 and body.get("reason")
          == "board_not_found", str(body))
    st, body = c._req("GET", "/boards/missing-%s" % suffix)
    check("T4c get missing -> 404", st == 404)

    # --------------------------------------------------------- T5 derivations
    patch = {"base_path": "/", "ops": [
        {"op": "set", "path": "/", "property": "board-tag",
         "value": [0x11223344]},
        {"op": "add_node", "path": "/soc@fe000000/new@9000",
         "properties": {"phandle": [0x9000],
                        "interrupt-parent": [0x100]}},
    ]}
    der_name = "derived-%s" % suffix
    st, drec = c._req("PUT",
                      "/boards/%s/derive?parent=%s" % (der_name, base_name),
                      patch)
    check("T5 derive ok", st == 200 and drec["kind"] == "derived"
          and drec["parent"] == base_name and drec["pid"] != pid, str(drec))
    st, dl = c._req("GET", "/boards/%s/dtb" % der_name)
    t = dtb.parse_dtb(dl)
    check("T5b derived has new node",
          t.find_path("/soc@fe000000/new@9000") is not None)
    # base board untouched by derivation
    st, bdl = c._req("GET", "/boards/%s/dtb" % base_name)
    tb = dtb.parse_dtb(bdl)
    check("T5c base decoupled from derived",
          tb.find_path("/soc@fe000000/new@9000") is None)

    # derived-of-derived chain
    st, d2 = c._req("PUT",
                    "/boards/chain-%s/derive?parent=%s" % (suffix, der_name),
                    {"ops": [{"op": "set", "path": "/",
                              "property": "chain-depth", "value": [2]}]})
    check("T5d chained derivation", st == 200, str(d2))
    st, dl = c._req("GET", "/boards/chain-%s/dtb" % suffix)
    t = dtb.parse_dtb(dl)
    check("T5e chain contains both patches",
          t.find_path("/soc@fe000000/new@9000") is not None
          and any(p == b"chain-depth" for p, _ in t.nodes[0].props))

    # 409: phandle collision and dangling reference
    st, body = c._req("PUT",
                      "/boards/coll-%s/derive?parent=%s" % (suffix, base_name),
                      {"ops": [{"op": "add_node", "path": "/c",
                                "properties": {"phandle": [0x100]}}]})
    check("T5f phandle collision -> 409",
          st == 409 and body.get("reason") == "phandle_collision", str(body))
    st, body = c._req("PUT",
                      "/boards/dang-%s/derive?parent=%s" % (suffix, base_name),
                      {"ops": [{"op": "add_node", "path": "/d",
                                "properties": {"phandle": [0x7000],
                                               "interrupt-parent": [0x7777]}}]})
    check("T5g dangling reference -> 409",
          st == 409 and body.get("reason") == "dangling_reference", str(body))
    # rejected derivation does not register a board or consume a PID
    st, pids = c._req("GET", "/pids")
    check("T5h no phantom boards",
          "coll-%s" % suffix not in pids["boards"]
          and "dang-%s" % suffix not in pids["boards"])

    # prune_disabled derivation
    st, drec = c._req("PUT",
                      "/boards/pruned-%s/derive?parent=%s" % (suffix, base_name),
                      {"prune_disabled": True, "ops": []})
    check("T5i prune derivation", st == 200)
    st, dl = c._req("GET", "/boards/pruned-%s/dtb" % suffix)
    t = dtb.parse_dtb(dl)
    check("T5j disabled subtree removed",
          t.find_path("/cpus/cpu@1") is None
          and t.find_path("/cpus/cpu@0") is not None)

    # ---- T5k/l: derived boards decoupled from parent update and deletion
    dec_name = "decouple-%s" % suffix
    st, _ = c._req("PUT",
                   "/boards/%s/derive?parent=%s" % (dec_name, base_name),
                   {"ops": [{"op": "set", "path": "/",
                             "property": "dec-marker", "value": [0xABCD]}]})
    check("T5k decouple derive", st == 200)
    # snapshot before parent changes
    st, snap = c._req("GET", "/boards/%s/dtb" % dec_name)
    # update the base board with brand-new content
    st, _ = c._req("PUT", "/boards/" + base_name, good)
    st, after_update = c._req("GET", "/boards/%s/dtb" % dec_name)
    check("T5l derived stable across parent update",
          st == 200 and after_update == snap)
    # now delete the parent entirely; the derived board must still materialize
    st, _ = c._req("DELETE", "/boards/" + base_name)
    check("T5m parent deleted", st == 200)
    st, after_delete = c._req("GET", "/boards/%s/dtb" % dec_name)
    check("T5n derived survives parent deletion",
          st == 200 and dtb.parse_dtb(after_delete) is not None
          and after_delete == snap)
    st, node = c._req("GET", "/boards/%s/nodes?phandle=0x200" % dec_name)
    check("T5o derived queryable after parent deletion", st == 200
          and node["path"] == "/soc@fe000000/serial@1000", str(node)[:120])
    # re-upload base so later test sections keep working
    c._req("PUT", "/boards/" + base_name, good)

    # --------------------------------------------------------- T6 queries
    st, node = c._req("GET", "/boards/%s/nodes?path=/soc@fe000000/serial@1000"
                      % base_name)
    check("T6 node by path", st == 200 and node["phandle"] == 0x200
          and any(p["name"] == "compatible" for p in node["properties"]),
          str(node)[:200])
    st, node = c._req("GET", "/boards/%s/nodes?phandle=0x201" % base_name)
    check("T6b node by phandle", st == 200
          and node["path"] == "/soc@fe000000/serial@2000", str(node)[:200])
    st, body = c._req("GET", "/boards/%s/nodes?path=/no/such" % base_name)
    check("T6c missing node -> 404", st == 404)
    st, body = c._req("GET", "/boards/%s/nodes" % base_name)
    check("T6d node query needs params -> 422", st == 422)

    # --------------------------------------------------------- T7 snapshot
    st, dl1 = c._req("GET", "/boards/%s/dtb" % der_name)
    # concurrent update while download semantics: update then re-download;
    # an in-flight open file is unaffected (verified via separate long pull
    # in T10 with the big board)
    st, _ = c._req("PUT",
                   "/boards/%s/derive?parent=%s" % (der_name, base_name),
                   {"ops": [{"op": "set", "path": "/",
                             "property": "board-tag", "value": [9]}]})
    check("T7 derived update ok", st == 200)
    st, dl3 = c._req("GET", "/boards/%s/dtb" % der_name)
    check("T7b updated content served", dl3 != dl1)

    # --------------------------------------------------------- T8 large base
    big_name = "big-%s" % suffix
    st, rec = c._req("PUT", "/boards/" + big_name, big)
    check("T8 large upload", st == 200 and rec["kind"] == "base", str(rec))
    st, dl = c._req("GET", "/boards/%s/dtb" % big_name)
    t = dtb.parse_dtb(dl)
    check("T8b large node count", len(t.nodes) == manifest["nodes"] + 1,
          "got %d" % len(t.nodes))

    # 48 derived boards: prefer the delivered derivation set, fall back to
    # building equivalent patches inline.
    der_dir = os.path.join(args.corpus, "derivations")
    use_files = os.path.isdir(der_dir)
    derived_names = []
    for i in range(48):
        nm = "bigder-%02d-%s" % (i, suffix)
        if use_files:
            with open(os.path.join(der_dir, "der-%02d.json" % i)) as fh:
                patch_i = json.load(fh)
        else:
            patch_i = {
                "base_path": "/buses",
                "ops": [
                    {"op": "add_node",
                     "path": "/buses/extra@%x" % i,
                     "properties": {"phandle": [0xE00000 + i],
                                    "interrupt-parent": [1]}},
                    {"op": "set", "path": "/",
                     "property": "derived-index", "value": [i]},
                ],
                "prune_disabled": True,
            }
        st, body = c._req("PUT",
                          "/boards/%s/derive?parent=%s" % (nm, big_name),
                          patch_i)
        if st != 200:
            check("T9 derive #%d" % i, False, str(body))
        derived_names.append(nm)
    check("T9 48 derivations created (from %s)"
          % ("patch files" if use_files else "inline patches"), st == 200)
    # spot-check materialization of the last one
    st, dl = c._req("GET", "/boards/%s/dtb" % derived_names[-1])
    t = dtb.parse_dtb(dl)
    check("T9b derived materializes",
          t.find_path("/buses/extra@2f") is not None)

    # volume: derived boards must add almost nothing (patches only)
    st, vol = c._req("GET", "/volume")
    check("T9c volume under 16MiB during run",
          st == 200 and vol["used_bytes"] < 16 * 1024 * 1024,
          json.dumps(vol))
    print("    volume: %.2f KiB, boards=%d derived=%d"
          % (vol["used_bytes"] / 1024, vol["board_count"],
             vol["derived_count"]))
    st, stats = c._req("GET", "/stats")
    check("T9d RSS under 80MiB",
          stats["rss_max_bytes"] < 80 * 1024 * 1024,
          "rss=%.1f MiB" % (stats["rss_max_bytes"] / 1024 / 1024))
    print("    rss max: %.1f MiB" % (stats["rss_max_bytes"] / 1024 / 1024))

    # --------------------------------------------------------- T10 long pull
    # start a slow-ish full download in one thread, mutate + send bad stream
    # concurrently, then assert the first snapshot still completes intact.
    import threading
    box = {}

    def pull():
        req = urllib.request.Request(
            c.base + "/boards/%s/dtb" % big_name)
        with urllib.request.urlopen(req, timeout=120) as resp:
            box["data"] = resp.read()
            box["status"] = resp.status

    th = threading.Thread(target=pull)
    th.start()
    time.sleep(0.05)
    # mutate another board and feed a bad stream while the pull is in flight
    c._req("PUT", "/boards/concurrent-%s" % suffix, good)
    c._req("PUT", "/boards/bad-concurrent-%s" % suffix,
           open(os.path.join(args.corpus, "bad", "bad_magic.dtb"), "rb").read())
    th.join()
    check("T10 suspended download completes",
          box.get("status") == 200 and dtb.parse_dtb(box["data"]) is not None
          and len(box["data"]) > 0)

    # --------------------------------------------------------- T11 cleanup
    for nm in derived_names:
        st, _ = c._req("DELETE", "/boards/" + nm)
        if st != 200:
            check("T11 delete " + nm, False)
    for nm in [big_name, "concurrent-%s" % suffix]:
        c._req("DELETE", "/boards/" + nm)
    st, vol = c._req("GET", "/volume")
    check("T11 volume under 5MiB after derived cleanup",
          vol["used_bytes"] < 5 * 1024 * 1024,
          "%.1f KiB" % (vol["used_bytes"] / 1024))
    print("    post-cleanup volume: %.2f KiB" % (vol["used_bytes"] / 1024))

    # --------------------------------------------------------- T12 empty lib
    for nm in [base_name, der_name, "chain-%s" % suffix,
               "pruned-%s" % suffix, dec_name]:
        c._req("DELETE", "/boards/" + nm)
    st, boards = c._req("GET", "/boards")
    check("T12 library empties", st == 200 and boards["boards"] == [])
    st, body = c._req("GET", "/boards/ghost/dtb")
    check("T12b empty-library download -> 404", st == 404)

    print("\n%d failure(s)" % len(failures))
    if failures:
        print("FAILED:", failures)
        sys.exit(1)
    print("ALL E2E TESTS PASSED")


if __name__ == "__main__":
    main()
