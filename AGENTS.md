# Airzone integration development

- Start new work from the latest qualified development snapshot, verifying the
  active branch and its ancestry (including infrastructure-only commits not yet
  in that snapshot). Preserve independent work; do not silently return to an
  older release or lose CI improvements.
- Read [CI policy](docs/ci.md) when changing workflows, dependencies or release
  qualification. Keep its three exact-SHA push checks; preserve all test suites.
- Use one coherent commit/push for a finished change, including its documentation.
  Do not push each incremental documentation edit separately merely to validate
  it. Local targeted checks precede the full qualification.
- Do not change main, merge pull requests, tag, publish or deploy without explicit
  approval. Development versions retain their -dev suffix.
