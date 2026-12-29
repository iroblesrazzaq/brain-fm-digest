import json
from pathlib import Path

from eegfm_digest.arch_catalog import apply_exported_architectures, exported_architecture_map
from eegfm_digest.site import write_month_site


def _write_export(docs: Path, arxiv_id: str, *, hf_repo: str = "org/model") -> None:
    graph_path = f"data/arch/{arxiv_id}.json"
    (docs / "data" / "arch").mkdir(parents=True, exist_ok=True)
    (docs / graph_path).write_text(
        json.dumps({"arxiv_id_base": arxiv_id, "hf_repo": hf_repo, "graph_path": graph_path, "fact_sheet": {"num_layers": 22}}),
        encoding="utf-8",
    )
    catalog = docs / "data" / "architectures.json"
    models = json.loads(catalog.read_text())["models"] if catalog.exists() else []
    models.append({"arxiv_id_base": arxiv_id, "graph_path": graph_path, "hf_repo": hf_repo})
    catalog.write_text(json.dumps({"models": models}), encoding="utf-8")


def test_map_skips_catalog_rows_without_graph_file(tmp_path):
    _write_export(tmp_path, "2510.21585", hf_repo="brain-bzh/reve-base")
    catalog = tmp_path / "data" / "architectures.json"
    data = json.loads(catalog.read_text())
    data["models"].append({"arxiv_id_base": "2501.00009", "graph_path": "data/arch/missing.json"})
    catalog.write_text(json.dumps(data))
    exported = exported_architecture_map(tmp_path)
    assert set(exported) == {"2510.21585"}
    assert exported["2510.21585"] == {
        "status": "ok",
        "hf_repo": "brain-bzh/reve-base",
        "graph_path": "data/arch/2510.21585.json",
        "fact_sheet": {"num_layers": 22},
        "skip_reason": None,
    }
    assert exported_architecture_map(tmp_path / "nowhere") == {}


def test_apply_overrides_summary_derived_architecture(tmp_path):
    _write_export(tmp_path, "2510.21585", hf_repo="brain-bzh/reve-base")
    rows = [
        {"arxiv_id_base": "2510.21585", "architecture": {"status": "skipped", "hf_repo": "reve-model/reve", "skip_reason": "gated"}},
        {"arxiv_id_base": "2510.00001"},
    ]
    assert apply_exported_architectures(rows, tmp_path) == 1
    assert rows[0]["architecture"]["graph_path"] == "data/arch/2510.21585.json"
    assert "architecture" not in rows[1]


def test_month_rerender_keeps_exported_diagram(tmp_path):
    """A re-render from SQLite (no graph_path in meta) must not drop gallery diagrams."""
    _write_export(tmp_path, "2510.21585", hf_repo="brain-bzh/reve-base")
    backend_rows = [
        {
            "arxiv_id_base": "2510.21585",
            "title": "REVE",
            "published": "2025-10-24",
            "triage": {"decision": "accept", "confidence": 0.9, "reasons": ["a", "b"]},
            "paper_summary": None,
            "architecture": {"status": "skipped", "hf_repo": "reve-model/reve", "skip_reason": "gated"},
        }
    ]
    write_month_site(tmp_path, "2025-10", [], {}, {"stats": {}}, backend_rows=backend_rows)
    papers = json.loads((tmp_path / "digest" / "2025-10" / "papers.json").read_text())["papers"]
    assert papers[0]["architecture"]["status"] == "ok"
    assert papers[0]["architecture"]["graph_path"] == "data/arch/2510.21585.json"


def test_committed_gallery_papers_carry_their_diagrams():
    docs = Path("docs")
    exported = exported_architecture_map(docs)
    assert exported, "gallery catalog unexpectedly empty"
    seen = {}
    for path in (docs / "digest").glob("*/papers.json"):
        for row in json.loads(path.read_text(encoding="utf-8")).get("papers", []):
            if row.get("arxiv_id_base") in exported:
                seen[row["arxiv_id_base"]] = (row.get("architecture") or {}).get("graph_path")
    assert seen == {aid: arch["graph_path"] for aid, arch in exported.items()}
