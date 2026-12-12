#!/usr/bin/env python3

from __future__ import annotations

import json
import pathlib
from typing import Any


CHECKPOINT_PREFIX = "ROLL_OUT_CHECKPOINT\n"


def infer_source_kind(path: pathlib.Path) -> str:
    parts = path.resolve().parts
    joined = str(path.resolve())
    if "/.codex/sessions/" in joined:
        return "live"
    if "compacted" in parts:
        return "compacted"
    if "original" in parts:
        return "snapshot"
    return "file"


def extract_checkpoint_provenance(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                obj = json.loads(line)
                if obj.get("type") != "compacted":
                    continue
                payload = obj.get("payload", {})
                message = payload.get("message")
                if not isinstance(message, str) or not message.startswith(CHECKPOINT_PREFIX):
                    continue
                checkpoint = json.loads(message.split("\n", 1)[1])
                provenance = checkpoint.get("provenance")
                if isinstance(provenance, dict):
                    return provenance
    except Exception:
        return None
    return None


def lineage_chain(path: pathlib.Path, max_depth: int = 8) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    current = path.resolve()
    depth = 0
    seen: set[str] = set()
    while depth < max_depth:
        provenance = extract_checkpoint_provenance(current)
        if not provenance:
            break
        source_path = provenance.get("source_path")
        node = {
            "path": str(current),
            "profile": provenance.get("profile"),
            "generated_at": provenance.get("generated_at"),
            "source_path": source_path,
            "source_sha256": provenance.get("source_sha256"),
        }
        chain.append(node)
        if not isinstance(source_path, str) or not source_path.strip():
            break
        source_resolved = str(pathlib.Path(source_path).expanduser().resolve())
        if source_resolved in seen:
            break
        seen.add(source_resolved)
        current = pathlib.Path(source_resolved)
        depth += 1
    return chain


def describe_lineage(path: pathlib.Path, max_depth: int = 8) -> dict[str, Any]:
    resolved = path.expanduser().resolve()
    provenance = extract_checkpoint_provenance(resolved)
    chain = lineage_chain(resolved, max_depth=max_depth)
    return {
        "path": str(resolved),
        "kind": infer_source_kind(resolved),
        "has_checkpoint_provenance": provenance is not None,
        "checkpoint_provenance": provenance,
        "ancestor_depth": len(chain),
        "chain": chain,
    }
