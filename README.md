# dbt Package Automations

Tooling used to support the development and maintenance of Fivetran dbt packages.

## Contents

This repository includes:

- **GitHub Actions workflows** (`/.github/workflows/`)
  - `auto-release.yml` – Automates GitHub release creation. Takes the version and release notes from the newest `.changes/*.yml` (rendered the same way as the `CHANGELOG.md` entry). Skips release creation when the repo has no `.changes/*.yml` or the version is unchanged
  - `check-docs-current.yml` – Checks two things on every PR push: docs regenerated since the last relevant change (which also covers `CHANGELOG.md`, since both are rebuilt in the same job), and a `.changes/*.yml` entry present in the PR. Reports a single `docs/generated` commit status naming specifically what's missing, and removes the `docs:ready` label if anything is stale or missing. A label applied after the check started is left in place, since it already started a docs run for that commit
  - `generate-docs.yml` – When the `docs:ready` label is applied, generates dbt documentation **and** runs the changelog update (see below) in one job, committing both to the PR branch in a single push. Reports a `docs/generated` failure status and removes the `docs:ready` label if either step fails
  - `stale-bot.yml` – Labels issues and pull requests with no activity for `days-before-stale` days (default 180) as `status:stale` with a warning comment, then closes them `days-before-close` days later (default 7) if nobody responds. Any update (a comment, a label change) removes the stale label. Items labeled `status:in_progress` or `status:in_review` are exempt, and draft PRs are skipped. Days, labels and messages can be overridden by the calling repo via `with:`. See the header of the workflow for an example caller

## Changelog generation

Adding the `docs:ready` label to a PR also renders a pending `.changes/*.yml` file into that
package's `CHANGELOG.md` (via `.github/scripts/update_changelog.py`), instead of `CHANGELOG.md`
being hand-written. One YAML file per release lives in a package repo's `.changes/` directory;
the file is picked up automatically once its `version` isn't yet reflected in `CHANGELOG.md`, so
authors don't need to name it anything special or flag which one is "pending."

The script resyncs `CHANGELOG.md` from `origin/main` before writing, so re-running it (relabel,
retry, manual dispatch) is idempotent rather than stacking duplicate entries. `.changes/*.yml`
files are kept for 45 days after being rendered.

A release can span several PRs merged to `main` before it ships. When a later PR edits the
`.changes/*.yml` file for a version that is already the top entry in `main`'s `CHANGELOG.md`,
that top entry is re-rendered from the updated file instead of being skipped. The comparison
ignores the stamped `date`. Only the topmost release is rewritten, and only when `main` also has
a copy of its `.changes` file, so older and hand-written entries are never touched. There's no separate scheduled cleanup — pruning
happens as part of the next invocation of this action, for any release in the package repo.

### `.changes/*.yml` field reference

| Field | Type | Required | Notes |
|-------|------|----------|-------|
| `version` | string | Yes | e.g. `1.3.2`. Determines the filename convention (`.changes/1.3.2.yml`) and is used to detect whether this release is already in `CHANGELOG.md`. Pre-releases use `-a1`, `-a2`, ... and betas use `-b1`, `-b2`, ... (e.g. `1.3.0-a1`, `1.3.0-b2`); these sort before that version's final release, in that order. |
| `pr_number` | integer or list | No | Renders the `[PR #N](url) includes the following updates:` line, and is the default PR link for every contributor unless they set their own. For a release that combines several PRs, use a list (e.g. `[36, 37]`) to render `[PR #36](url) and [PR #37](url) include the following updates:`. Contributors default to the first PR listed. |
| `is_breaking` | boolean | No | Appends `(--full-refresh required after upgrading)` to the Schema/Data Change heading. |
| `date` | string | No — set automatically | Stamped onto the file by the pipeline the first time it runs. Don't set this yourself. |
| `schema_data_changes.entries` | list | No | Each entry: `models` (list of model name strings), `change_type`, `old`, `new`, `notes`, `is_breaking` (per-entry — controls whether that row is sorted first and tagged `(Breaking)`). Renders as a summary table. |
| `new_features`, `bug_fixes`, `under_the_hood` | list | No | Each item is either a plain string, or an object with `description` (required), `title` (optional, bolded lead-in), and `details` (optional list, rendered as indented sub-bullets). |
| `dependencies` | list | No | Each item is either a plain string, or `{package, old_version, new_version, description}` — renders as `Bumps \`package\` from X to Y — description`. |
| `contributors` | list | No | Each item is either a bare GitHub handle string, or `{name, github_handle, contribution, pr_number}`. `pr_number` here overrides the release-level one, for a contributor credited via a different PR. |

**Fields accepted but not used by changelog rendering:** `hide_from_docs` (on any item in
`new_features`, `bug_fixes`, `dependencies`, `under_the_hood`, `schema_data_changes.entries`, or
`contributors`) and `is_breaking` on an individual `dependencies` item. These are intentionally
inert here — they're reserved for a future docs-generation consumer of this same YAML, not for
`CHANGELOG.md` rendering.

### Example `.changes/1.3.0.yml`

```yaml
version: 1.3.0            # Required. Pre-releases: -a1, -a2, ... Betas: -b1, -b2, ...
pr_number: 143             # Optional. Default PR link for this release and every contributor below.
is_breaking: true          # Optional. Adds "(--full-refresh required after upgrading)" to the schema table heading.

schema_data_changes:
  entries:
    - models:
        - stripe__subscription_item_mrr_report   # One or more model names this row applies to
      change_type: Changed data                  # Or "New field/model", "Removed field/model", "Materialization"
      old: Discount sourced from the `discount` table       # Omit for additions
      new: Discount sourced from the `subscription_discount` table  # Omit for removals
      is_breaking: false   # Sorts this row first and tags it (Breaking) in the table
      notes: Affects discount-based MRR calculations for subscriptions with active coupons.
      hide_from_docs: false   # Accepted but unused for CHANGELOG.md - reserved for the docs side
    - models:
        - stg_stripe__subscription_discount
      change_type: New Staging Model
      is_breaking: true
      notes: Enabled by default; disable via variable configurability.

new_features:
  - title: Subscription discount source toggle   # Optional bolded lead-in
    description: Adds the `stripe__using_subscription_discount` variable to disable the new staging model.  # Required

bug_fixes:
  - description: Removes `convert_values` from the `amount` calculation to prevent double conversion.
    details:                                       # Optional sub-bullets
      - The prior logic applied currency conversion twice when `convert_values` was enabled upstream.

dependencies:
  - package: fivetran/stripe_source
    old_version: ">=0.13.0,<0.14.0"
    new_version: ">=0.14.0,<0.15.0"
    description: Required for the new `subscription_discount` source definition.   # Optional

under_the_hood:
  - description: Adds integration test seed files for subscription discount data.
    hide_from_docs: true   # Accepted but unused for CHANGELOG.md - reserved for the docs side

contributors:
  - name: Jane Doe
    github_handle: janedoe
    contribution: Reported the double-conversion bug.
    # pr_number: 141        # Optional - overrides the release-level pr_number above for this person
```

Only `version` is required — omit any section with nothing to report for this release. A blank,
copy-paste-ready starting point lives at
[`templates/changes-template.yml`](templates/changes-template.yml).