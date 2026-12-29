"""Exported architecture diagrams (docs/data/architectures.json + data/arch/*.json).

The Model Gallery export writes a graph file per model and patches the
published papers.json, but the pipeline rebuilds papers.json from SQLite,
which never held the export.  A month re-render (e.g. the Brain-FM backfill)
therefore dropped every gallery diagram from its month card.  The export
artifacts are the source of truth for these papers, so every month write
overlays them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

CATALOG_REL_PATH = Path("data") / "architectures.json"


def exported_architecture_map(docs_dir: Path) -> dict[str, dict[str, Any]]:
    """arxiv_id_base -> site ``architecture`` payload for every exported diagram."""
    catalog_path = Path(docs_dir) / CATALOG_REL_PATH
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    models = catalog.get("models", []) if isinstance(catalog, dict) else catalog
    out: dict[str, dict[str, Any]] = {}
    for entry in models if isinstance(models, list) else []:
        if not isinstance(entry, dict):
            continue
        arxiv_id = str(entry.get("arxiv_id_base") or "").strip()
        graph_path = str(entry.get("graph_path") or "").strip()
        if not arxiv_id or not graph_path:
            continue
        try:
            graph = json.loads((Path(docs_dir) / graph_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue  # catalog row without its graph file: nothing to render
        out[arxiv_id] = {
            "status": "ok",
            "hf_repo": graph.get("hf_repo") or entry.get("hf_repo"),
            "graph_path": graph_path,
            "fact_sheet": graph.get("fact_sheet"),
            "skip_reason": None,
        }
    return out


def apply_exported_architectures(papers: list[dict[str, Any]], docs_dir: Path) -> int:
    """Overlay exported diagrams onto month paper rows in place; returns count applied."""
    exported = exported_architecture_map(docs_dir)
    applied = 0
    for row in papers:
        if not isinstance(row, dict):
            continue
        architecture = exported.get(str(row.get("arxiv_id_base") or "").strip())
        if architecture is not None:
            row["architecture"] = dict(architecture)
            applied += 1
    return applied
