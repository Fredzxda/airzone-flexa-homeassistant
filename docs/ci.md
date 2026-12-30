# CI cost and qualification

All development starts from the most recent qualified base **including** the CI
configuration changes. On 2026-12-30, the published 0.2.0-dev.6 branch did not
contain the earlier Python/cache optimization d186415. Do not lose that policy
when selecting future bases.

## Dependency and runner policy

- One production-compatible Python version in `.python-version`, currently 3.14.
- Keep CI pins in `.github/requirements/modbus.txt` and `homeassistant.txt`.
  The latter includes the former. Keep production Home Assistant qualification
  and supported backend versions aligned when upgrading.
- Every setup-python job uses the pip download cache keyed on the relevant
  requirements files. This is not a cache of installed virtual environments;
  installations still run cleanly and are authenticated by the normal package
  manager rather than using a cross-branch environment.
- Keep unit, basic integration, storage, lifecycle and system tests, Hassfest,
  HACS and the release version check. They remain independent jobs.
- Group local work and documentation into coherent commits; avoid unnecessary
  pushes while iterating. A documentation-only push still runs full checks,
  because the publisher requires green checks for the exact target SHA.

## Avoid redundant CI without weakening the release gate

Every push runs all three qualification workflows. A newer push on the same
dev branch can cancel superseded runs; the publisher already requires that
the development SHA be the current branch head. Main pushes and manually
requested qualifications have independent concurrency groups. Superseded PR
runs may also be cancelled.

A same-repository PR may reuse the latest successful push run of the
**same workflow, head SHA and head branch** only if the checked-out synthetic
merge commit has exactly the same Git tree as the head commit. A lightweight
qualification job verifies those facts via git and the Actions API. Each
successful run records its reuse decision in the job log. A different tree,
fork, missing/in-progress/failed/cancelled push, or uncertain evidence always
runs the full original suite. If the qualification job itself fails (for
example its checkout action fails), the workflow fails closed rather than
reporting success. Manual dispatch always runs the original suite as well.
Reuse never applies to push runs. The release workflow and required
exact-SHA push checks are unchanged.

## Measure

Compare total runner seconds across all jobs, not just wall-clock elapsed time.
A cold cache still downloads; a warm cache still installs. Compare equivalent
test scope on the same SHA, including any PR reuse jobs, before reporting savings.
Avoid introducing a paid runner, larger cache allowance or artifact storage.
