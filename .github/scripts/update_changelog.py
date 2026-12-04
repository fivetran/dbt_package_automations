#!/usr/bin/env python3
"""POC: render a single working YAML changelog entry into a Markdown block
and prepend it to CHANGELOG.md.

Convention:
- One YAML file per release, living in .changes/.
- The action stamps `date` onto that file the first time it runs -
  authors don't set it themselves.
- Only the past month of dated release files are retained; older ones
  are pruned automatically.
- Every run resyncs CHANGELOG.md from origin/main before appending, and
  skips a release whose version header is already present there. This
  keeps re-runs (relabel, retry, manual dispatch) idempotent instead of
  stacking duplicate entries on top of a stale branch copy.
- A release can span several PRs merged to main before it ships. If the
  newest .changes/*.yml is already the top release in main's CHANGELOG.md
  but its contents changed on this branch, that top entry is re-rendered
  in place rather than skipped. Older releases are never rewritten.

`update_changelog.py release-notes <path>` is used by auto-release.yml
instead: it writes the newest release's notes (its rendered entry minus the
version header) to <path> and prints "v{version}", changing nothing else.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import yaml

CHANGES_DIR = Path(".changes")
CHANGELOG_PATH = Path("CHANGELOG.md")
# Docs are published monthly; a 30-day window risked pruning a .changes/*.yml
# file before a busy release month's docs run ever picked it up.
RETENTION_DAYS = 45

# Standard section headings, in render order. Hardcoded here rather than
# per-repo configurable, so every package's changelog stays consistent.
SECTION_HEADINGS = {
    "schema_data_changes": "Schema/Data Change",
    "new_features": "Feature Update",
    "bug_fixes": "Bug Fix",
    "dependencies": "Dependency Updates",
    "under_the_hood": "Under the Hood",
    "contributors": "Contributors",
}

VERSION_HEADER_RE = re.compile(r"^#+\s.*\bv\d+(\.\d+)*\b")

# e.g. "1.3.0", "1.3.0-a1" (pre-release), "1.3.0-b2" (beta)
VERSION_FILENAME_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([ab])(\d+))?$")

# Pre-releases of a version sort before that version's final release:
# 1.3.0-a1 < 1.3.0-a2 < 1.3.0-b1 < 1.3.0-b2 < 1.3.0
_PRERELEASE_RANK = {"a": 0, "b": 1, None: 2}


def _version_sort_key(path: Path) -> tuple:
    """Sort key from a filename like "1.10.1.yml" -> (1, 10, 1, 2, 0), or
    "1.3.0-b2.yml" -> (1, 3, 0, 1, 2).

    Plain sorted() is lexical, so "1.10.1.yml" would sort before "1.9.0.yml".
    An unrecognized filename sorts after every valid version rather than
    raising.
    """
    match = VERSION_FILENAME_RE.match(path.stem)
    if not match:
        return (float("inf"),)

    major, minor, patch, prerelease_type, prerelease_num = match.groups()
    return (
        int(major),
        int(minor),
        int(patch),
        _PRERELEASE_RANK[prerelease_type],
        int(prerelease_num) if prerelease_num else 0,
    )


def release_yaml_files() -> list[Path]:
    return sorted(CHANGES_DIR.glob("*.yml"), key=_version_sort_key)


def repo_info() -> tuple[str, str]:
    """Return (package, repo_url) derived from GITHUB_REPOSITORY."""
    repo_env = os.environ.get("GITHUB_REPOSITORY", "fivetran/dbt_package_automations")
    return repo_env.split("/")[-1], f"https://github.com/{repo_env}"


def render_bullets(items: list) -> list[str]:
    """Render a list of changelog items as bullets, with optional nested sub-bullets.

    Each item is either a plain string, or an object with:
      description (required): the bullet text
      title (optional): bolded lead-in, e.g. "- **Title**: description"
      details (optional): a list of strings rendered as indented sub-bullets
    """
    lines = []
    for item in items:
        if isinstance(item, str):
            item = {"description": item}
        title = item.get("title")
        description = item.get("description", "")
        lines.append(f"- **{title}**: {description}" if title else f"- {description}")
        for detail in item.get("details") or []:
            lines.append(f"  - {detail}")
    return lines


def fetch_main_changelog() -> str:
    try:
        result = subprocess.run(
            ["git", "show", "origin/main:CHANGELOG.md"],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
    except subprocess.CalledProcessError:
        return CHANGELOG_PATH.read_text() if CHANGELOG_PATH.exists() else "# Changelog\n"


def _version_already_released(version: str, changelog_text: str) -> bool:
    """Whether "v{version}" appears on a version header line of changelog_text
    as a complete version, not as a prefix of a longer one. A plain substring
    check would treat "v1.3.0" as already released just because "v1.3.0-a1"
    is present.

    Only header lines are checked: body text often mentions other packages'
    versions (e.g. "shipped in dbt_klaviyo v1.5.0"), which must not count as
    this package's release.
    """
    pattern = re.compile(re.escape(f"v{version}") + r"(?![\w.-])")
    return any(
        pattern.search(line)
        for line in changelog_text.splitlines()
        if VERSION_HEADER_RE.match(line)
    )


def discover_pending_yaml(changelog_text: str) -> Path | None:
    for path in release_yaml_files():
        entry = yaml.safe_load(path.read_text()) or {}
        version = entry.get("version")
        if not version:
            continue
        if not _version_already_released(version, changelog_text):
            return path
    return None


def normalize_dependency(item) -> dict:
    """A dependency is either a plain string, or a structured bump record:
    {package, old_version, new_version, description, is_breaking, hide_from_docs}.
    Structured records render as "Bumps `package` from X to Y — description".
    """
    if isinstance(item, str):
        return {"description": item}

    package = item.get("package")
    old_version = item.get("old_version")
    new_version = item.get("new_version")
    description = item.get("description", "")

    if package and old_version and new_version:
        text = f"Bumps `{package}` from {old_version} to {new_version}"
        if description:
            text += f" — {description}"
    else:
        text = description

    return {"description": text, "details": item.get("details")}


def render_contributor_bullets(contributors: list, pr_number, repo_url: str) -> list[str]:
    """A contributor is either a bare GitHub handle, or a structured record:
    {name, github_handle, contribution, pr_number, hide_from_docs}.

    A contributor's own `pr_number` (e.g. they contributed via a different PR
    than the one driving this release) overrides the release-level pr_number.
    """
    lines = []
    for contributor in contributors:
        if isinstance(contributor, str):
            contributor = {"github_handle": contributor}

        handle = (contributor.get("github_handle") or "").lstrip("@")
        line = f"- [@{handle}](https://github.com/{handle})" if handle else "-"

        contributor_pr = contributor.get("pr_number") or pr_number
        if contributor_pr:
            line += f" ([PR #{contributor_pr}]({repo_url}/pull/{contributor_pr}))"

        suffix = ": ".join(part for part in [contributor.get("name"), contributor.get("contribution")] if part)
        if suffix:
            line += f" — {suffix}"

        lines.append(line)
    return lines


def pr_numbers(value) -> list:
    """`pr_number` is either a single PR number or a list of them (a release
    combining several PRs). Returns a list, empty when unset."""
    if value is None or value == "":
        return []
    if isinstance(value, (list, tuple)):
        return [v for v in value if v not in (None, "")]
    return [value]


def render_pr_line(numbers: list, repo_url: str) -> str:
    links = [f"[PR #{n}]({repo_url}/pull/{n})" for n in numbers]
    if len(links) == 1:
        joined, verb = links[0], "includes"
    elif len(links) == 2:
        joined, verb = f"{links[0]} and {links[1]}", "include"
    else:
        joined, verb = ", ".join(links[:-1]) + f", and {links[-1]}", "include"
    return f"{joined} {verb} the following updates:"


def render_markdown(entry: dict) -> str:
    version = entry.get("version", "0.0.0")
    numbers = pr_numbers(entry.get("pr_number"))
    # Contributors without their own pr_number default to the first listed PR.
    pr_number = numbers[0] if numbers else None
    headings = SECTION_HEADINGS
    package, repo_url = repo_info()

    lines = [f"# {package} v{version}", ""]
    if numbers:
        lines.append(render_pr_line(numbers, repo_url))
        lines.append("")

    schema_entries = (entry.get("schema_data_changes") or {}).get("entries") or []
    if schema_entries:
        header = f"## {headings['schema_data_changes']}"
        if entry.get("is_breaking"):
            header += " (--full-refresh required after upgrading)"
        lines.append(header)

        breaking_count = sum(1 for item in schema_entries if item.get("is_breaking"))
        change_word = "change" if len(schema_entries) == 1 else "changes"
        breaking_word = "change" if breaking_count == 1 else "changes"
        lines.append(f"**{len(schema_entries)} total {change_word} • {breaking_count} possible breaking {breaking_word}**")
        lines.append("")
        lines.append("| Data Model(s) | Change type | Old | New | Notes |")
        lines.append("| ------------- | ----------- | --- | --- | ----- |")

        # Breaking changes must be listed first.
        for item in sorted(schema_entries, key=lambda e: not e.get("is_breaking")):
            models = "<br>".join(item.get("models") or [])
            if item.get("is_breaking"):
                models = f"{models}<br>(Breaking)" if models else "(Breaking)"
            lines.append(
                f"| {models} | {item.get('change_type', '')} | {item.get('old') or ''} "
                f"| {item.get('new') or ''} | {item.get('notes') or ''} |"
            )
        lines.append("")

    new_features = entry.get("new_features") or []
    if new_features:
        lines.append(f"## {headings['new_features']}")
        lines.extend(render_bullets(new_features))
        lines.append("")

    bug_fixes = entry.get("bug_fixes") or []
    if bug_fixes:
        lines.append(f"## {headings['bug_fixes']}")
        lines.extend(render_bullets(bug_fixes))
        lines.append("")

    dependencies = entry.get("dependencies") or []
    if dependencies:
        lines.append(f"## {headings['dependencies']}")
        lines.extend(render_bullets([normalize_dependency(item) for item in dependencies]))
        lines.append("")

    under_the_hood = entry.get("under_the_hood") or []
    if under_the_hood:
        lines.append(f"## {headings['under_the_hood']}")
        lines.extend(render_bullets(under_the_hood))
        lines.append("")

    contributors = entry.get("contributors") or []
    if contributors:
        lines.append(f"## {headings['contributors']}")
        lines.extend(render_contributor_bullets(contributors, pr_number, repo_url))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def fetch_main_yaml(path: Path) -> dict | None:
    """The given .changes file as it is on origin/main, or None if it isn't there."""
    try:
        result = subprocess.run(
            ["git", "show", f"origin/main:{path.as_posix()}"],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        return None
    return yaml.safe_load(result.stdout) or {}


def _without_date(entry: dict) -> dict:
    # `date` is stamped by this script, so it isn't an author change.
    return {key: value for key, value in entry.items() if key != "date"}


def _top_release_header(changelog_text: str) -> str | None:
    return next(
        (line for line in changelog_text.splitlines() if VERSION_HEADER_RE.match(line)),
        None,
    )


def find_updated_current_yaml(changelog_text: str) -> Path | None:
    """The newest .changes/*.yml, when its version is already the top release
    in main's CHANGELOG.md but its contents differ from main's copy of the file.

    This covers a release that spans several PRs: the first PR to merge renders
    the entry, and a later PR adds to the same .changes file. Only the topmost
    release is ever re-rendered. A version with no .changes file on main (a
    hand-written entry from before this convention) is left alone.
    """
    files = release_yaml_files()
    if not files:
        return None

    path = files[-1]
    entry = yaml.safe_load(path.read_text()) or {}
    version = entry.get("version")
    if not version:
        return None

    top_header = _top_release_header(changelog_text)
    if top_header is None or not _version_already_released(version, top_header):
        return None

    main_entry = fetch_main_yaml(path)
    if main_entry is None:
        return None

    if _without_date(main_entry) == _without_date(entry):
        return None
    return path


def replace_top_release(rendered: str) -> None:
    """Swap the topmost release block of CHANGELOG.md for `rendered`. The block
    runs from the first release header up to the next top-level release header."""
    lines = CHANGELOG_PATH.read_text().splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if VERSION_HEADER_RE.match(line)]
    if not headers:
        prepend_to_changelog(rendered)
        return

    start = headers[0]
    # Only a top-level "# " header ends the block, so a sub-heading that
    # happens to mention a version doesn't cut it short.
    later = [i for i in headers[1:] if lines[i].startswith("# ")]
    end = later[0] if later else len(lines)

    CHANGELOG_PATH.write_text("".join(lines[:start] + [rendered, "\n"] + lines[end:]))


def prepend_to_changelog(rendered: str) -> None:
    existing = CHANGELOG_PATH.read_text() if CHANGELOG_PATH.exists() else ""
    lines = existing.splitlines(keepends=True)

    # Skip past a genuine document title (a leading '#' line with no version
    # number, e.g. "# Package Changelog") and any blank lines after it, but
    # stop immediately at the first line that looks like a release header
    # (e.g. "# dbt_amazon_ads v1.3.1" or "## v1.0.2 [date]") so the new entry
    # lands above it rather than inside it.
    insert_at = 0
    while insert_at < len(lines) and lines[insert_at].startswith("#") and not VERSION_HEADER_RE.match(lines[insert_at]):
        insert_at += 1
    while insert_at < len(lines) and lines[insert_at].strip() == "":
        insert_at += 1

    new_lines = lines[:insert_at] + [rendered, "\n"] + lines[insert_at:]
    CHANGELOG_PATH.write_text("".join(new_lines))


def enforce_retention(days: int = RETENTION_DAYS) -> None:
    cutoff = date.today() - timedelta(days=days)
    for path in release_yaml_files():
        entry = yaml.safe_load(path.read_text()) or {}
        entry_date = entry.get("date")
        if not entry_date:
            continue
        try:
            parsed_date = date.fromisoformat(entry_date)
        except ValueError:
            continue
        if parsed_date < cutoff:
            path.unlink()


def main() -> None:
    # Resync from main first so a re-run always starts from the canonical
    # CHANGELOG.md, not whatever this branch happened to accumulate before.
    changelog_text = fetch_main_changelog()
    CHANGELOG_PATH.write_text(changelog_text)

    yaml_path = discover_pending_yaml(changelog_text)
    if yaml_path is None:
        updated_path = find_updated_current_yaml(changelog_text)
        if updated_path is None:
            print("Nothing to add — every .changes/*.yml version is already in CHANGELOG.md.")
            enforce_retention()
            return

        entry = yaml.safe_load(updated_path.read_text()) or {}
        replace_top_release(render_markdown(entry))
        print(f"Re-rendered v{entry['version']}: {updated_path} changed since origin/main.")
        enforce_retention()
        return

    entry = yaml.safe_load(yaml_path.read_text()) or {}
    entry.setdefault("date", date.today().isoformat())
    yaml_path.write_text(yaml.safe_dump(entry, sort_keys=False))

    rendered = render_markdown(entry)
    prepend_to_changelog(rendered)

    enforce_retention()


def write_release_notes(notes_path: str) -> None:
    """Write the newest release's notes (its CHANGELOG entry minus the
    version header) to notes_path and print "v{version}". Prints nothing
    if there's no usable .changes/*.yml, so the caller can fall back.
    """
    # Only real version filenames; anything else (e.g. a copied template) would sort last.
    files = [p for p in release_yaml_files() if VERSION_FILENAME_RE.match(p.stem)]
    if not files:
        return

    entry = yaml.safe_load(files[-1].read_text()) or {}
    version = entry.get("version")
    if not version:
        return

    body = render_markdown(entry).split("\n", 1)[1].lstrip("\n")
    Path(notes_path).write_text(body)
    print(f"v{version}")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "release-notes":
        write_release_notes(sys.argv[2])
    else:
        main()
