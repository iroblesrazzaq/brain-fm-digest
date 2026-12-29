#!/usr/bin/env python3
"""Generate iroblesrazzaq/awesome-brain-fm's README from the digest and push it.

Unlike awesome-eeg-fm (hand-curated, append-only), this list is fully
generated: every accepted ``new_model`` paper in docs/digest, one section per
recording modality, papers spanning 2+ modalities under "Multimodal". The
README is rendered deterministically (no timestamps), so a sync commits only
when the list actually changes. Curate with configs/awesome_brain_fm.json
(``exclude`` and ``modality_overrides``).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_to_awesome import (  # noqa: E402
    GIT_AUTHOR_EMAIL,
    GIT_AUTHOR_NAME,
    NEW_MODEL_TYPE,
    PushRejectedError,
    SyncError,
    _is_non_fast_forward_rejection,
    configure_github_https_auth,
    format_authors,
    get_default_branch,
    list_digest_months,
    load_excluded_ids,
    normalize_whitespace,
    require_gh_auth,
    run_command,
)

AWESOME_REPO = "iroblesrazzaq/awesome-brain-fm"
AWESOME_EEG_REPO_URL = "https://github.com/iroblesrazzaq/awesome-eeg-fm"
CLONE_DIR = Path("/tmp/awesome-brain-fm")
DIGEST_URL = "https://iroblesrazzaq.github.io/brain-fm-digest/"
DEFAULT_CONFIG_FILE = Path(__file__).resolve().parents[1] / "configs" / "awesome_brain_fm.json"
PUSH_MAX_ATTEMPTS = 3
MULTIMODAL = "multimodal"

# (section key, heading, short tag). Keys match triage ``modalities`` codes.
SECTIONS: list[tuple[str, str, str]] = [
    ("eeg", "EEG", "EEG"),
    ("meg", "MEG", "MEG"),
    ("ieeg", "iEEG / ECoG / sEEG", "iEEG"),
    ("spikes", "Spiking & Calcium Imaging", "Spikes"),
    ("fmri", "fMRI", "fMRI"),
    ("fnirs", "fNIRS", "fNIRS"),
    (MULTIMODAL, "Multimodal (2+ brain modalities)", ""),
]
MODALITY_TAGS = {key: tag for key, _, tag in SECTIONS if key != MULTIMODAL}
SECTION_BLURBS = {
    "eeg": f"The EEG list is also kept, hand-curated with venues, at [awesome-eeg-fm]({AWESOME_EEG_REPO_URL}).",
    MULTIMODAL: "Models pretrained across two or more brain-recording modalities.",
}


@dataclass(frozen=True)
class BrainEntry:
    arxiv_id: str
    title: str
    one_liner: str
    published: str  # YYYY-MM-DD
    authors: tuple[str, ...]
    code_url: str | None
    modalities: tuple[str, ...]

    @property
    def year(self) -> str:
        return self.published[:4]

    @property
    def section(self) -> str:
        return MULTIMODAL if len(self.modalities) > 1 else self.modalities[0]


def load_modality_overrides(path: Path) -> dict[str, tuple[str, ...]]:
    """Optional ``modality_overrides`` {arxiv_id: [codes]} from the brain config."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SyncError(f"Unreadable config {path}: {exc}") from exc
    overrides = raw.get("modality_overrides", {}) if isinstance(raw, dict) else None
    if not isinstance(overrides, dict):
        raise SyncError(f"Invalid config {path}: 'modality_overrides' must be an object")
    out: dict[str, tuple[str, ...]] = {}
    for arxiv_id, codes in overrides.items():
        if not isinstance(codes, list) or not codes or any(code not in MODALITY_TAGS for code in codes):
            raise SyncError(f"Invalid modality override for {arxiv_id} in {path}: {codes!r}")
        out[str(arxiv_id).strip()] = tuple(dict.fromkeys(codes))
    return out


def _row_modalities(row: dict) -> tuple[str, ...]:
    raw = row.get("modalities")
    if raw is None and isinstance(row.get("triage"), dict):
        raw = row["triage"].get("modalities")
    if raw is None:
        raw = ["eeg"]  # rows from before the Brain-FM scope were EEG-only
    if not isinstance(raw, list):
        raw = [raw]
    codes = [str(item).strip().lower() for item in raw]
    return tuple(dict.fromkeys(code for code in codes if code in MODALITY_TAGS))


def entry_from_row(row: dict, overrides: dict[str, tuple[str, ...]] | None = None) -> BrainEntry | None:
    """Entry for an accepted new_model row; None if it isn't one.

    An accepted model whose modalities are empty gets ``modalities=()``; the
    caller reports it instead of silently dropping it.
    """
    triage = row.get("triage")
    if isinstance(triage, dict) and str(triage.get("decision", "accept")).strip() not in {"", "accept"}:
        return None
    summary = row.get("summary")
    if not isinstance(summary, dict):
        return None
    if str(summary.get("paper_type") or row.get("paper_type") or "").strip() != NEW_MODEL_TYPE:
        return None
    one_liner = normalize_whitespace(str(summary.get("one_liner") or ""))
    arxiv_id = str(row.get("arxiv_id_base") or "").strip()
    title = normalize_whitespace(str(row.get("title") or ""))
    published = str(summary.get("published_date") or row.get("published_date") or "").strip()[:10]
    modalities = (overrides or {}).get(arxiv_id) or _row_modalities(row)
    if not (one_liner and arxiv_id and title and len(published) >= 4 and published[:4].isdigit()):
        return None
    if one_liner.startswith("Summary unavailable"):
        return None
    authors = tuple(a.strip() for a in row.get("authors", []) if isinstance(a, str) and a.strip())
    open_source = summary.get("open_source")
    code_url = None
    if isinstance(open_source, dict) and isinstance(open_source.get("code_url"), str):
        code_url = open_source["code_url"].strip() or None
    return BrainEntry(arxiv_id, title, one_liner, published, authors, code_url, modalities)


def collect_entries(
    docs_dir: Path,
    excluded: set[str],
    overrides: dict[str, tuple[str, ...]] | None = None,
) -> tuple[list[BrainEntry], list[BrainEntry]]:
    """(publishable entries, accepted models with no modality to section them by).

    A missing or empty digest folder, or a malformed payload, is an error: it
    must never render as an empty list and overwrite the published README.
    """
    months = list_digest_months(docs_dir)
    if not months:
        raise SyncError(f"No digest months under {docs_dir / 'digest'}; refusing to generate an empty list")
    entries: dict[str, BrainEntry] = {}
    unclassified: dict[str, BrainEntry] = {}
    for month in months:
        path = docs_dir / "digest" / month / "papers.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SyncError(f"Invalid JSON in {path}: {exc}") from exc
        rows = payload.get("papers") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise SyncError(f"Unexpected papers payload in {path}")
        for row in rows:
            if not isinstance(row, dict):
                continue
            entry = entry_from_row(row, overrides)
            if entry is None or entry.arxiv_id in excluded or entry.arxiv_id in entries:
                continue
            if entry.modalities:
                entries[entry.arxiv_id] = entry
            else:
                unclassified[entry.arxiv_id] = entry
    return list(entries.values()), list(unclassified.values())


def _anchor(heading: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation, spaces to dashes."""
    kept = "".join(ch for ch in heading.lower() if ch.isalnum() or ch in " -")
    return kept.replace(" ", "-")


def format_entry(entry: BrainEntry) -> str:
    title = entry.title
    if entry.section == MULTIMODAL:
        ordered = [code for code in MODALITY_TAGS if code in entry.modalities]
        title += " " + " ".join(f"`{MODALITY_TAGS[code]}`" for code in ordered)
    meta = f"[paper](https://arxiv.org/abs/{entry.arxiv_id}) · *{format_authors(entry.authors)}* · arXiv {entry.year}"
    if entry.code_url:
        meta += f" · [code]({entry.code_url})"
    return f"- **{title}**  \n  {meta}  \n  {entry.one_liner}\n"


def render_readme(entries: list[BrainEntry]) -> str:
    by_section: dict[str, list[BrainEntry]] = defaultdict(list)
    for entry in entries:
        by_section[entry.section].append(entry)
    lines = [
        "# Awesome Brain Foundation Models",
        "",
        "Foundation models pretrained on recordings of brain activity: EEG, MEG, iEEG/ECoG, "
        "spiking and calcium imaging, fMRI, and fNIRS. "
        f"Generated from the [Brain FM Digest]({DIGEST_URL}), which tracks every brain-FM paper on arXiv "
        "(benchmarks, surveys and post-training work too). This list keeps only papers that introduce a new model.",
        "",
        f"**{len(entries)} models.** Newest first within each year. Updated automatically from the digest; "
        "to add or remove a paper, open an issue.",
        "",
        "## Contents",
        "",
    ]
    for key, heading, _ in SECTIONS:
        count = len(by_section.get(key, []))
        if count:
            lines.append(f"- [{heading}](#{_anchor(heading)}) ({count})")
    lines.append("")
    for key, heading, _ in SECTIONS:
        section_entries = by_section.get(key, [])
        if not section_entries:
            continue
        lines += [f"## {heading}", ""]
        view = DIGEST_URL if key == MULTIMODAL else f"{DIGEST_URL}{key}/"
        blurb = SECTION_BLURBS.get(key, "")
        lines += [f"{blurb + ' ' if blurb else ''}[Browse all {heading} papers in the digest]({view}).", ""]
        by_year: dict[str, list[BrainEntry]] = defaultdict(list)
        for entry in section_entries:
            by_year[entry.year].append(entry)
        for year in sorted(by_year, reverse=True):
            lines += [f"### {year}", ""]
            for entry in sorted(by_year[year], key=lambda e: (e.published, e.title.casefold()), reverse=True):
                lines.append(format_entry(entry))
        lines += ["---", ""]
    if lines[-2:] == ["---", ""]:
        lines = lines[:-2]
    return "\n".join(lines).rstrip("\n") + "\n"


def ensure_repo_checkout() -> Path:
    if CLONE_DIR.exists():
        if not (CLONE_DIR / ".git").exists():
            raise SyncError(f"Clone path exists but is not a git repo: {CLONE_DIR}")
        configure_github_https_auth(CLONE_DIR)
        run_command(["git", "fetch", "origin"], cwd=CLONE_DIR)
        return CLONE_DIR
    run_command(["gh", "repo", "clone", AWESOME_REPO, str(CLONE_DIR)])
    configure_github_https_auth(CLONE_DIR)
    return CLONE_DIR


def push_readme(readme: str, count: int) -> str | None:
    """Write README on the default branch and push; None when nothing changed."""
    repo_dir = ensure_repo_checkout()
    branch = get_default_branch(repo_dir)
    for attempt in range(1, PUSH_MAX_ATTEMPTS + 1):
        run_command(["git", "fetch", "origin"], cwd=repo_dir)
        run_command(["git", "checkout", "-B", branch, f"origin/{branch}"], cwd=repo_dir)
        readme_path = repo_dir / "README.md"
        if readme_path.exists() and readme_path.read_text(encoding="utf-8") == readme:
            return None
        readme_path.write_text(readme, encoding="utf-8")
        run_command(["git", "config", "user.name", GIT_AUTHOR_NAME], cwd=repo_dir)
        run_command(["git", "config", "user.email", GIT_AUTHOR_EMAIL], cwd=repo_dir)
        run_command(["git", "add", "README.md"], cwd=repo_dir)
        run_command(["git", "commit", "-m", f"Update from Brain FM Digest ({count} models)"], cwd=repo_dir)
        try:
            run_command(["git", "push", "origin", f"HEAD:{branch}"], cwd=repo_dir)
        except SyncError as exc:
            if not _is_non_fast_forward_rejection(exc) or attempt == PUSH_MAX_ATTEMPTS:
                raise
            print(f"Push rejected as non-fast-forward (attempt {attempt}); regenerating on the new tip.")
            continue
        sha = run_command(["git", "rev-parse", "HEAD"], cwd=repo_dir).stdout.strip()
        return f"https://github.com/{AWESOME_REPO}/commit/{sha}"
    raise PushRejectedError("unreachable")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs-dir", default="docs")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_FILE), help="exclude + modality_overrides JSON")
    parser.add_argument("--output", help="Write the README here instead of pushing.")
    parser.add_argument("--dry-run", action="store_true", help="Print section counts; push nothing.")
    args = parser.parse_args(argv)
    try:
        config = Path(args.config)
        entries, unclassified = collect_entries(
            Path(args.docs_dir), load_excluded_ids(config), load_modality_overrides(config)
        )
        for entry in unclassified:
            # GitHub annotation: shows on the run summary so it gets fixed.
            print(
                f"::warning title=awesome-brain-fm::{entry.arxiv_id} ({entry.title}) is an accepted model with no "
                f"modalities; add it to modality_overrides in {config.name} to list it."
            )
        if not entries:
            raise SyncError("No models to publish; refusing to overwrite the list with an empty one")
        readme = render_readme(entries)
        counts = defaultdict(int)
        for entry in entries:
            counts[entry.section] += 1
        print(f"{len(entries)} models: " + ", ".join(f"{key}={counts[key]}" for key, _, _ in SECTIONS))
        if args.output:
            Path(args.output).write_text(readme, encoding="utf-8")
            print(f"Wrote {args.output}")
            return 0
        if args.dry_run:
            return 0
        require_gh_auth()
        url = push_readme(readme, len(entries))
        print(f"Updated {AWESOME_REPO}: {url}" if url else f"{AWESOME_REPO} README already up to date.")
        return 0
    except SyncError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
