# Versions and Marketplace releases

The manifest is the single source of version identity:
`custom_components/airzone_flexa/manifest.json`. GitHub release tags must
match it exactly (no v prefix). A release is immutable: never reuse or move a
tag, even when the code was only changed slightly.

| Channel | Branch | Example | GitHub release |
| --- | --- | --- | --- |
| Stable | main | 0.1.7 | Published, latest, not pre-release |
| Development | dev/* | 0.2.0-dev | Published pre-release, not latest |
| Next development snapshot | dev/* | 0.2.0-dev.1 | Published pre-release, not latest |

Increment the development counter before publishing another snapshot of the
same base version. This keeps the -dev marker and ensures version identity
and ordering without moving tags. CI rejects stable numbers on dev/* and
development numbers on main. Infrastructure branches ci/* can be tested
but cannot be published. When preparing stable code, use release/* to remove
the development suffix before merging into main and run CI on the final SHA.

## Publication

After all three CI workflows (Unit tests, Integration tests, Validate
integration) pass on the target SHA, open Actions > Publish Marketplace
release > Run workflow, on main. Enter the exact manifest version, source
branch, full qualified SHA and release notes. The workflow refuses mismatched
versions, unauthorized branches, failed/incomplete/missing CI and existing
tags. No runtime code is executed with release permissions. The workflow
creates a tag and a published GitHub release pointing to the tested commit,
with pre-release/latest flags derived from the version.

Nothing is published on an ordinary push. Do not publish a stable release
until hardware qualification is accepted. Do not delete an existing tag
to retry a failed publication: inspect GitHub first.

## Marketplace

This repository uses the existing integration layout and source files in
GitHub; no custom ZIP asset is necessary. A published stable release makes
Marketplace track version tags instead of commit hashes. Enable pre-releases
(beta) for Airzone Flexa to select the experimental releases. The default
stable channel remains 0.1.7 until a later stable release is approved.
Use a specific stable release to return from a development build. Never
remove the config entry or its recovery journals to downgrade.

Bootstrap after this workflow is merged into main:
- stable 0.1.7: main, 4c94e23595446d65cd650131a3b71409f23799c6
- pre-release 0.2.0-dev: dev/modbus-backends, use its exact qualified head.

Refresh repository information in Marketplace after publication; verify
version selection and actual installed manifest. The first update from a
commit-installed version may display a stable release as an update even if
the code is identical. A restart is required to load newly installed code.
