"""Replay first-parent Git revisions as full deliveries without executing the repository."""
import argparse
import hashlib
import io
from pathlib import Path
import re
import time
from uuid import uuid4

from super_agent.runtime import delivery_storage as storage
from super_agent.runtime.workspace_binding import WorkspaceBinding
from super_agent.runtime.workspace_snapshot import WorkspaceSnapshotStore, safe_relative_posix_path
from tests.capacity_drill import percentiles, require, result_file
from tests.mixed_capacity import git
from tests.p1_test_paths import git_temporary_directory


def read_tree(repo, revision, cache):
    """Only ordinary tracked blobs. Bound batch output before reading any contents."""
    paths = {}
    blobs = {}
    size = 0
    for entry in git(repo, "ls-tree", "-rlz", revision).split(b"\0")[:-1]:
        fields, raw = entry.split(b"\t", 1)
        mode, kind, oid, length = fields.split()
        name = raw.decode("utf-8")
        path = safe_relative_posix_path(name)
        require(mode in (b"100644", b"100755") and kind == b"blob" and path and path.as_posix() == name
                and re.fullmatch(rb"[a-f0-9]{40,64}", oid) and name not in paths, "unsupported tree")
        size += int(length)
        require(size <= WorkspaceSnapshotStore.MAX_SNAPSHOT_BYTES and len(paths) < 10000, "oversized revision")
        blobs[oid] = int(length)
        paths[name] = oid
    require(paths, "empty Git revision")
    for key in cache.keys() - blobs.keys():
        del cache[key]
    missing = sorted(blobs.keys() - cache.keys())
    if missing:
        stream = io.BytesIO(git(repo, "cat-file", "--batch", stdin=b"\n".join(missing) + b"\n"))
        for key in missing:
            header = stream.readline().split()
            require(header == [key, b"blob", str(blobs[key]).encode()], "invalid blob header")
            data = stream.read(blobs[key])
            require(len(data) == blobs[key] and stream.read(1) == b"\n", "truncated Git response")
            cache[key] = data
        require(not stream.read(1), "unexpected Git output")
    return {name: cache[key] for name, key in paths.items()}


def replay(repo, root, versions, emit):
    require((repo / ".git").is_dir() and 1 <= versions <= 500, "need a trusted local checkout and 1..500 versions")
    commits = git(repo, "rev-list", "--first-parent", f"--max-count={versions}", "HEAD").decode().splitlines()[::-1]
    require(len(commits) == versions, "shorter history than requested")
    project = uuid4().hex
    limit = 512 * 2**20
    store = WorkspaceSnapshotStore(root, policies={project: {"quota_bytes": limit}}, floor_mb=512)
    folder = storage.vault(root, project)
    cache, seen, tracked, records = {}, set(), set(), []
    before = logical = unique = 0
    for i, commit in enumerate(commits, 1):
        files = read_tree(repo, commit, cache)
        hashes = {path: hashlib.sha256(data).hexdigest() for path, data in files.items()}
        for path, digest in hashes.items():
            logical += len(files[path])
            if digest not in seen:
                unique += len(files[path])
                seen.add(digest)
        ticket, assignment = uuid4().hex, uuid4().hex
        binding = WorkspaceBinding(project, 1, commit, str(repo), "")
        begin = time.perf_counter()
        snapshot = store.capture_bundle(files, tracked, commit, ticket=ticket, assignment=assignment,
                                        attempt=1, binding=binding)
        elapsed = (time.perf_counter() - begin) * 1000
        expected = dict(expected_project_id=project, expected_binding_version=1, expected_ticket_id=ticket,
                        expected_base_commit=commit, expected_request_id=f"{ticket}:{assignment}",
                        expected_digest=snapshot["sha256"])
        records.append((snapshot["snapshot_id"], expected, hashes, sorted(tracked - files.keys())))
        tracked = set(files)
        items = storage.inventory(folder, sampling=True)
        used = sum(items.values())
        manifests = sum(n for k, n in items.items() if k.endswith(".json"))
        require(sum(k.endswith(".json") for k in items) == i and before < used <= limit
                and unique + manifests <= used, "non-monotonic archive or missing content")
        emit(dict(scenario="version", version=i, files=len(files), cumulative_source_bytes=logical,
                  cumulative_unique_bytes=unique, manifest_bytes=manifests, archive_bytes=used,
                  delta_bytes=used-before, write_ms=round(elapsed, 2)))
        before = used

    items = storage.inventory(folder)
    packed = storage.packed(folder)
    loose = {k for k in items if len(k) == 64}
    require(not loose & packed.keys() and seen == loose | packed.keys(), "unreferenced or duplicated data")
    # Read every version after the last write using a fresh, policy-free reader.
    reader = WorkspaceSnapshotStore(root)
    times = []
    for i, (sid, expected, hashes, deleted) in enumerate(records):
        begin = time.perf_counter()
        manifest = reader.manifest(sid, **expected)
        times.append((time.perf_counter() - begin) * 1000)
        require(manifest["file_sha256"] == hashes and manifest["deleted"] == deleted, "historical content drift")
        if i in (0, len(records)//2, len(records)-1):
            target = root / f"restore-{i}"
            target.mkdir()
            reader.restore(sid, target, expected_head=manifest["head_sha"], **expected)
            restored = {f.relative_to(target).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest()
                        for f in target.rglob("*") if f.is_file()}
            require(restored == hashes, "incorrect checkout restoration")
    emit(dict(scenario="passed", versions=len(times), materialized=min(3, len(times)),
              read_ms=percentiles(times), unique_files=len(seen), archive_bytes=before))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history", type=Path, required=True)
    parser.add_argument("--versions", type=int, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source = args.history.resolve(strict=True)
    if args.output.resolve().is_relative_to(source):
        parser.error("choose a new result file outside the source checkout")
    with result_file(args.output) as emit, git_temporary_directory() as folder:
        replay(source, Path(folder), args.versions, emit)


if __name__ == "__main__":
    main()
