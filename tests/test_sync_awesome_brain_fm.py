from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load():
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("sync_awesome_brain_fm", SCRIPTS / "sync_awesome_brain_fm.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _row(arxiv_id, title, modalities, *, paper_type="new_model", published="2026-07-02", decision="accept"):
    row = {
        "arxiv_id_base": arxiv_id,
        "title": title,
        "authors": ["Ada Lovelace", "Alan Turing"],
        "published_date": published,
        "triage": {"decision": decision},
        "summary": {
            "paper_type": paper_type,
            "one_liner": f"{title} one-liner.",
            "published_date": published,
            "open_source": {"code_url": "https://code.example" if arxiv_id.endswith("1") else None},
        },
    }
    if modalities is not None:
        row["modalities"] = modalities
    return row


def _docs(tmp_path, months):
    for month, rows in months.items():
        path = tmp_path / "digest" / month / "papers.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"papers": rows}), encoding="utf-8")
    return tmp_path


def test_collect_keeps_new_models_of_any_modality_and_applies_excludes(tmp_path):
    module = _load()
    docs = _docs(
        tmp_path,
        {
            "2026-06": [
                _row("2606.00001", "Legacy EEG FM", None, published="2026-06-03"),
                _row("2606.00002", "fMRI FM", ["fmri"]),
                _row("2606.00003", "A Benchmark", ["eeg"], paper_type="benchmark"),
                _row("2606.00004", "Rejected", ["meg"], decision="reject"),
                _row("2606.00005", "Excluded FM", ["spikes"]),
            ],
            "2026-07": [_row("2607.00001", "EEG+MEG FM", ["meg", "eeg"])],
        },
    )
    entries, unclassified = module.collect_entries(docs, excluded={"2606.00005"})
    assert unclassified == []
    by_id = {e.arxiv_id: e for e in entries}
    assert set(by_id) == {"2606.00001", "2606.00002", "2607.00001"}
    assert by_id["2606.00001"].section == "eeg"  # no modalities key -> EEG
    assert by_id["2606.00002"].section == "fmri"
    assert by_id["2607.00001"].section == "multimodal"


def test_render_readme_sections_toc_order_and_tags(tmp_path):
    module = _load()
    docs = _docs(
        tmp_path,
        {
            "2026-07": [
                _row("2607.00002", "Older EEG FM", ["eeg"], published="2026-07-01"),
                _row("2607.00003", "Newer EEG FM", ["eeg"], published="2026-07-20"),
                _row("2501.00004", "Old Year EEG FM", ["eeg"], published="2025-01-05"),
                _row("2607.00001", "EEG+MEG FM", ["meg", "eeg"]),
                _row("2607.00005", "Calcium FM", ["spikes"]),
            ]
        },
    )
    readme = module.render_readme(module.collect_entries(docs, excluded=set())[0])
    assert "**5 models.**" in readme
    assert "- [EEG](#eeg) (3)" in readme
    assert "- [Spiking & Calcium Imaging](#spiking--calcium-imaging) (1)" in readme
    assert "- [Multimodal (2+ brain modalities)](#multimodal-2-brain-modalities) (1)" in readme
    assert "MEG](#meg)" not in readme  # empty sections are omitted
    eeg = readme.split("## EEG", 1)[1].split("\n## ", 1)[0]
    assert eeg.index("### 2026") < eeg.index("### 2025")
    assert eeg.index("Newer EEG FM") < eeg.index("Older EEG FM")
    assert "**EEG+MEG FM `EEG` `MEG`**" in readme  # tags in section order, not triage order
    assert "[code](https://code.example)" in readme
    assert "https://iroblesrazzaq.github.io/brain-fm-digest/spikes/" in readme
    assert not readme.rstrip().endswith("---")
    # Deterministic: same input renders byte-identical output (no timestamps).
    assert readme == module.render_readme(module.collect_entries(docs, excluded=set())[0])


def test_repo_config_is_valid():
    module = _load()
    ids = module.load_excluded_ids(module.DEFAULT_CONFIG_FILE)
    assert {"2206.08496", "2311.16081", "2602.17868", "2505.01571"} <= ids
    assert module.load_modality_overrides(module.DEFAULT_CONFIG_FILE)["2611.09082"] == ("eeg", "ieeg")


def test_brain_sync_runs_as_its_own_job_with_its_own_token():
    """A missing App install on awesome-brain-fm must not break the EEG sync."""
    workflow = yaml.safe_load(Path(".github/workflows/awesome-sync.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    eeg_repos = [
        s["with"]["repositories"] for s in jobs["sync"]["steps"] if "create-github-app-token" in str(s.get("uses", ""))
    ]
    assert all("awesome-brain-fm" not in r for r in eeg_repos)
    brain = jobs["sync-brain-fm"]
    brain_repos = [
        s["with"]["repositories"] for s in brain["steps"] if "create-github-app-token" in str(s.get("uses", ""))
    ]
    assert brain_repos and all(r == "awesome-brain-fm" for r in brain_repos)
    assert any("sync_awesome_brain_fm.py" in str(s.get("run", "")) for s in brain["steps"])


def test_empty_modalities_are_reported_and_overrides_assign_a_section(tmp_path):
    module = _load()
    docs = _docs(tmp_path, {"2026-11": [_row("2611.09082", "BrainCoT", []), _row("2611.00002", "fMRI FM", ["fmri"])]})
    entries, unclassified = module.collect_entries(docs, excluded=set())
    assert [e.arxiv_id for e in entries] == ["2611.00002"]
    assert [e.arxiv_id for e in unclassified] == ["2611.09082"]
    entries, unclassified = module.collect_entries(docs, excluded=set(), overrides={"2611.09082": ("eeg", "ieeg")})
    assert unclassified == []
    assert {e.arxiv_id: e.section for e in entries} == {"2611.09082": "multimodal", "2611.00002": "fmri"}


def test_main_warns_about_unclassified_models(tmp_path, capsys):
    module = _load()
    docs = _docs(tmp_path / "docs", {"2026-11": [_row("2611.09082", "BrainCoT", []), _row("2611.00002", "fMRI FM", ["fmri"])]})
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"exclude": {}}), encoding="utf-8")
    out_path = tmp_path / "README.md"
    assert module.main(["--docs-dir", str(docs), "--config", str(config), "--output", str(out_path)]) == 0
    assert "::warning title=awesome-brain-fm::2611.09082" in capsys.readouterr().out
    assert "BrainCoT" not in out_path.read_text()


@pytest.mark.parametrize("payload", [None, {"papers": {"not": "a list"}}, "missing-dir", {"papers": []}])
def test_bad_or_empty_inputs_never_reach_push(tmp_path, monkeypatch, payload):
    module = _load()
    docs = tmp_path / "docs"
    if payload == "missing-dir":
        docs = tmp_path / "typo"
    elif payload is None:
        (docs / "digest").mkdir(parents=True)  # no months at all
    else:
        path = docs / "digest" / "2026-11" / "papers.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(payload), encoding="utf-8")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"exclude": {}}), encoding="utf-8")
    pushed = []
    monkeypatch.setattr(module, "push_readme", lambda readme, count: pushed.append(count))
    monkeypatch.setattr(module, "require_gh_auth", lambda: None)
    assert module.main(["--docs-dir", str(docs), "--config", str(config)]) == 1
    assert pushed == []


@pytest.mark.parametrize("overrides", [{"x": "eeg"}, {"x": []}, {"x": ["ecg"]}, ["x"]])
def test_malformed_modality_overrides_are_errors(tmp_path, overrides):
    module = _load()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"exclude": {}, "modality_overrides": overrides}), encoding="utf-8")
    with pytest.raises(module.SyncError):
        module.load_modality_overrides(config)


def test_awesome_sync_runs_are_serialized():
    workflow = yaml.safe_load(Path(".github/workflows/awesome-sync.yml").read_text(encoding="utf-8"))
    assert workflow["concurrency"] == {"group": "awesome-sync", "cancel-in-progress": False}
