# Test suites

Run from the repository root with Python 3.13 and pymodbus==3.12.1.

- Unit: `python -m unittest discover -s tests/unit -v`
- Integration: `python -m unittest discover -s tests/integration -v`
- System: reserved for future Home Assistant and TCP simulator tests.

Run both commands for full current coverage. Shared fixtures belong in tests/fixtures; unit tests may still share helpers within their own suite. Integration tests must not import unit test modules. GitHub Actions runs each suite independently on push, pull request and manual dispatch.

## Real disk storage tests

Run separately from the repository root, in a Python >=3.14.2 environment:
```sh
python -m pip install 'homeassistant==2026.11.0'
python -m unittest discover -s tests/integration/storage -v
```
The storage job uses disposable config directories and does not contact a real installation. The existing fast suite remains independent.
