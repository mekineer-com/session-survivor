from __future__ import annotations

import fcntl
import json
import pathlib
import shutil
import tempfile


OUTPUTS = pathlib.Path(__file__).resolve().parent / "outputs"


def validate_jsonl_bytes(data: bytes) -> dict[str, int]:
    line_count = 0
    for line_count, line in enumerate(data.splitlines(), 1):
        json.loads(line)
    return {"line_count": line_count}


def publish_candidate(report: dict, output_root: pathlib.Path, original: bytes, candidate: bytes,
                      generated_at: str | None) -> None:
    """Publish the candidate and its recovery manifest from the same validated report."""
    manifest = {
        "version": 1,
        "tool": "session-survivor",
        "kind": "compaction_manifest",
        "generated_at": generated_at,
        "profile": report["policy"]["profile"],
        "source": {"path": report["source"], "sha256": report["original_sha256"],
                   "line_count": report["original_lines"]},
        "artifacts": {"original_copy": report["original_copy"], "compacted_copy": report["compacted_copy"],
                      "report": report["report_path"]},
        "policy": report["policy"],
        "result": {"compacted_sha256": report["compacted_sha256"], "compacted_line_count": report["compacted_lines"],
                   "bytes_saved": report["bytes_saved"]},
    }
    manifest_path = pathlib.Path(report["manifest_path"])
    publish_artifacts(pathlib.Path(report["source"]), original, output_root, [
        (pathlib.Path(report["original_copy"]), original),
        (pathlib.Path(report["compacted_copy"]), candidate),
        (pathlib.Path(report["report_path"]), (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode()),
        (manifest_path, (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode()),
    ], manifest_path)


def publish_artifacts(
    source: pathlib.Path,
    original_bytes: bytes,
    output_root: pathlib.Path,
    artifacts: list[tuple[pathlib.Path, bytes]],
    manifest_path: pathlib.Path,
) -> None:
    if not artifacts or artifacts[-1][0].resolve() != manifest_path.resolve():
        raise ValueError("Manifest must be the final published artifact.")
    if source.resolve() in {path.resolve() for path, _ in artifacts}:
        raise ValueError("Source and output paths collide; refusing to overwrite the source.")

    output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (output_root / ".session-survivor-publish.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another candidate publication is running.") from exc
        if any(path.exists() or path.is_symlink() for path, _ in artifacts):
            raise FileExistsError("Destination artifacts already exist; use a fresh output root.")
        staging = pathlib.Path(tempfile.mkdtemp(prefix=".building-", dir=output_root))
        try:
            staged: dict[pathlib.Path, pathlib.Path] = {}
            for final, data in artifacts:
                path = staging / final.resolve().relative_to(output_root.resolve())
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                path.chmod(0o600)
                staged[final] = path
            if source.read_bytes() != original_bytes:
                raise RuntimeError("Source changed during candidate generation; outputs were not published.")
            for final, _ in artifacts:
                final.parent.mkdir(parents=True, exist_ok=True)
                staged[final].replace(final)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
