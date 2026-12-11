# Device Tree (DTB v17) Management Service

A self-contained HTTP service for managing flattened device tree blobs
(magic `0xd00dfeed`, structure version **17**).  It lets multiple board
definitions be derived from one shared base board without naively deleting
nodes (which breaks `phandle` references) and without storing a full copy of
the tree per board (which fills small volumes).

* Pure Python 3.11 standard library — no runtime dependencies.
* Strict, fail-closed DTB validation with explicit machine-readable reasons.
* Content-addressed blob storage + patch-only derivations for tiny volume.
* Immutable, snapshot-safe streaming downloads.
* Runs via **Docker Compose**.

## Layout

```
app/dtb.py      strict parser, canonical emitter, patch engine
app/store.py    registry, PID allocation, content-addressed blobs, GC
app/server.py   HTTP API (ThreadingHTTPServer), streaming, error mapping
tests/make_corpus.py         good blob + 24 malformed blobs + 20k-node base
tests/make_derivation_set.py 48 derivation patches for the 20k-node base
tests/test_e2e.py            end-to-end HTTP verification
scripts/verify.sh            one-command reproducible verification
Dockerfile, docker-compose.yml
```

## Running

### Docker Compose

```bash
docker compose up --build
# service on http://localhost:8080, data persisted in the dts-data volume
```

The compose file sets an 80 MiB memory ceiling and mounts a persistent
volume at `/data`.

### Local (no container)

```bash
DTS_DATA_DIR=./data DTS_PORT=8080 python3 -m app.server
```

## API

All request/response bodies other than DTB downloads are JSON.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET`  | `/health` | liveness |
| `GET`  | `/boards` | list registered boards |
| `PUT`  | `/boards/{name}` | register or update a **base** board (raw DTB body) |
| `DELETE` | `/boards/{name}` | delete a board (missing → `404`) |
| `PUT`/`POST` | `/boards/{name}/derive?parent={parent}` | create/update a **derived** board (JSON patch) |
| `GET`  | `/boards/{name}/dtb` | stream canonical DTB |
| `GET`  | `/boards/{name}/nodes?path=/a/b` | inspect a node by path |
| `GET`  | `/boards/{name}/nodes?phandle=0x200` | inspect a node by phandle |
| `GET`  | `/pids` | PID table and next PID |
| `GET`  | `/volume` | on-disk usage |
| `GET`  | `/stats` | process RSS |

### Status codes

* `200` success
* `404` unknown board (`board_not_found`), missing node (`node_not_found`),
  deleting a board that does not exist
* `409` reference integrity failure: `phandle_collision` or
  `dangling_reference`; also `name_conflict`
* `422` any malformed input — every error returns
  `{"error":true,"status":422,"reason":"<snake_case>","detail":"..."}`
* `413` upload over the size limit
* `500` only for unexpected internal faults

Rejected requests never mutate state: PID counters and stored boards are
identical before and after a bad upload or an invalid derivation.

### Strict validation (rejected with 422)

The parser rejects: bad parameters, references that are not a positive
multiple of 4 bytes, wrong magic/version, truncated or trailing bytes,
out-of-bounds / overlapping / misaligned regions, missing zero terminator,
bad tokens, properties appearing after child nodes, open/close mismatch,
depth over 32, duplicate sibling names or properties, zero/`0xffffffff`/
duplicate phandles, bad string offsets and non-zero padding.  One corpus
file per reason lives under `tests/corpus/bad/`.

### Patch format

```json
{
  "base_path": "/buses",
  "prune_disabled": true,
  "ref_properties": ["custom-refs"],
  "ops": [
    {"op": "set", "path": "/", "property": "x", "value": [1, 2]},
    {"op": "add_node", "path": "/buses/new@1",
     "properties": {"phandle": [14680064], "interrupt-parent": [1]}},
    {"op": "remove_property", "path": "/buses/x", "property": "old"},
    {"op": "prune", "path": "/buses/unused"}
  ]
}
```

Property values are: a string (NUL-terminated), an `0x..` hex byte string,
or a list of big-endian `u32`.  Reference properties (`*-phandle`,
`*-phandles`, `interrupt-parent`, plus `ref_properties`) have every 4-byte
big-endian value checked against the surviving tree; a collision or a
dangling reference returns `409`.  `add_node` and property `set` are
idempotent/deduplicating, and `prune_disabled` removes whole subtrees whose
`status` is the NUL-terminated string `disabled`.

### Decoupling and snapshots

* A derived board stores only its **frozen patch chain** plus the digest of
  the immutable base blob captured at creation time.  Updating or deleting
  the parent (or any ancestor) never changes or breaks an existing
  derivation; the base blob is reference counted and garbage collected only
  when its last board is removed.
* Downloads are materialized to an open file snapshot taken under the store
  lock.  A board modified or deleted while a download is in flight does not
  disturb the response; a bad stream arriving concurrently is rejected while
  the original version still streams to completion.
* Canonical downloads contain **no NOP tokens and no unreferenced strings**;
  the same tree always serializes to identical bytes (an empty library
  downloads nothing — `404`).

## Verification

```bash
./scripts/verify.sh [output_dir] [port]
```

This regenerates the corpus, starts an isolated service instance, runs the
full end-to-end suite and writes `summary.json`.  The suite covers every
rejection reason, registry/update/delete semantics, 48 derivations of the
20k-node base (with disabled-subtree pruning and reference checks),
parent-update/delete decoupling, concurrent snapshot downloads, restart
persistence and the resource limits below.

### Measured resource behavior (20k-node base + 48 derivations)

| Constraint | Limit | Observed |
| --- | --- | --- |
| Volume while suspended updates are active | 16 MiB | ~1.7 MiB |
| Peak RSS | 80 MiB | ~66–69 MiB |
| Volume after derivations deleted and streams closed | 5 MiB | < 50 bytes (empty registry) |

Derived boards add only JSON patch records to disk; the single ~1.6 MiB
canonical base blob is shared via content addressing and reclaimed on the
last delete.
