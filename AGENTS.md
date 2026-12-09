# AGENTS.md: toggl-insights

Toggl time tracking dashboard and trend alerts. User-facing docs: `README.md`.

## Layout

```
src/toggl_insights/main.py     # FastAPI dashboard + background sync; console script toggl-insights (the image's default command)
src/toggl_insights/alerts.py   # scheduled Apprise reports; console script toggl-alerts --digest|--monthly|--year-ago|--session-gap
src/toggl_insights/cleanup.py  # spurious-entry cleanup; console script toggl-cleanup
src/toggl_insights/toggl.py    # Reports API client and the SQLite archive
src/toggl_insights/templates/  # the dashboard page (package data)
tests/                         # pytest; keep I/O out of the logic so it tests without mocks
scripts/demo.py                # the dashboard on generated data, no Toggl account needed
scripts/fetch_chartjs.py       # pins Chart.js (npm, integrity-checked) and puts it in the package
Dockerfile                     # two stages: uv sync --locked into /opt/venv, then a pip-less runtime
```

## Conventions

- Conventional Commits, header at most 72 characters. The commit subjects
  that reach main are the release notes: `feat`/`fix`/`perf`/`revert` release, `refactor`,
  `test`, `docs`, `ci`, `chore` don't (a dependency update to runtime files
  ships in the weekly maintenance release). CI lints every commit with
  [commitlint-config-mbologna](https://github.com/mbologna/commitlint-config)
  and rejects `fixup!` commits; pull requests merge with a merge commit.
- Coverage may not drop below `fail_under` in `pyproject.toml`; raise it
  when tests are added, through the template answer so the two stay equal:
  `uvx copier update --defaults --vcs-ref=:current: -d coverage_fail_under=N`.
- Dependencies: `uv add <pkg>`; uv.lock is committed and the image installs
  it with `--locked`. `exclude-newer` keeps releases younger than 7 days out.
- The pre-commit hooks run ruff, mypy and bandit in the project's
  environment (`uv run`): type stubs (`types-requests` and the like) go in
  the `dev` group, `uv add --dev <stubs>`.
- Notifications go through `alerts._send_alert()` (the apprise library) with
  the `APPRISE_URL` environment variable: one URL or several space-separated
  ones, each its own priority group, tried in order and retried once before
  the next. It returns False rather than raising; check it when sending
  matters.
- The image: non-root (uid 1000), no pip, nothing written outside `/tmp`
  or a mounted volume.
- One program in the image is its `ENTRYPOINT`, and flags go in the
  container's arguments. With several programs the image has a default
  `CMD`, or none, and a deployment's command picks one: this image's `CMD`
  is `toggl-insights`, and each CronJob's `command:` names `toggl-alerts`
  or `toggl-cleanup`.

## Archive and Toggl access

- The archive never deletes an entry: one gone from Toggl gets `deleted_at`,
  and every statistic reads the `live_entries` view, which leaves it out.
  Query `time_entries` directly only to include deleted entries.
- Only main.py's sync thread reads from Toggl and only cleanup.py writes to
  it; alerts read the archive alone. A change to what the archive stores
  bumps `TogglArchive.SCHEMA_VERSION`, which triggers one full history
  re-fetch to fill the new fields in.

## Versioning

Plain SemVer: `vX.Y.Z` tags, each building and pushing the image as
`X.Y.Z`, `X.Y` and `latest`, per the
[versioning standard](https://github.com/mbologna/.github/blob/main/VERSIONING.md).

- Never create, move or delete tags, and never edit a version number to cut
  a release: auto-release tags from the commit types (`feat` minor; `fix`,
  `perf`, `revert` patch; `!` or a `BREAKING CHANGE:` footer major).
- Write Conventional Commit subjects; they decide the next version.
- `version` in `pyproject.toml` is a placeholder and stays `0.0.0`; the
  image's `org.opencontainers.image.version` label comes from the tag.

## Template

The skeleton comes from https://github.com/mbologna/python-app-template
(`.copier-answers.yml`). Renovate's copier manager opens a pull request
for each template release; resolve conflicts in favour of this project's
code. By hand: `uvx copier update`, then `uv lock` if dependencies changed.
To change an answer: `uvx copier update -d <question>=<value>`.

`README.md` and this file are the project's after the first copy, but keep
the template's skeleton: README's badges, then Development, Why not an
existing tool, Versioning and Licence; here Layout, Conventions, then the
project's own sections, Versioning and Template. The Versioning, Licence
and Template text matches what the template renders for these answers.
The template's `scripts/check-project-docs.py` compares them.
