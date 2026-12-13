# Contributing to indico-mcp

Thanks for helping out! Bug reports, feature requests, documentation fixes and
code are all welcome.

## Development setup

The project uses [pixi](https://pixi.sh) for environments and tasks, as CI does.
Pixi is the only supported setup for development; no other path is tested:

```bash
pixi install
pixi run pre-commit-install   # run the pre-commit hooks on every commit
```

## Build and test commands

```bash
pixi run test          # quick tests (no network, no Indico token)
pixi run test-slow     # also the live tests against a real Indico
pixi run lint          # pre-commit (ruff, mypy, prettier, ...) + pylint
pixi run build         # build sdist + wheel
pixi run docs-serve    # build and serve the docs locally
```

`pixi run test` uses Python 3.14; `pixi run -e py311 test` (or `py312`, `py313`)
picks another version.

The quick suite runs offline and needs no Indico token. It mocks HTTP with
[httpx2-respx](https://github.com/Mergifyio/httpx2-respx) and replaces the
Indico client in tool-level tests (see `tests/test_server.py`), and
`tests/test_http_transport.py` runs the HTTP transport against a stand-in Indico
on loopback ports. `tests/conftest.py` clears all `INDICO_*` environment
variables for each test, so your local `.env` doesn't affect results.

The live tests in `tests/integration/` are marked `slow` and only run with
`--runslow` (`pixi run test-slow`). They use `https://indico.cern.ch` unless
`INDICO_E2E_URL` names another instance; set `INDICO_E2E_TOKEN` to a personal
token to include the authenticated tests. CI does not run them.

Indico instances vary in what they export and which token scopes they accept. If
your change touches API calls, please also try it against a real instance, and
say in the pull request which instance and what you checked.

## Pull requests

- Open a pull request against `main`. Direct pushes to `main` are blocked.
- CI (`.github/workflows/ci.yml`) must pass: pre-commit and pylint, then the
  tests on Python 3.11–3.14 on Linux and macOS.
- Every pull request needs approval from a code owner (see `.github/CODEOWNERS`)
  before it can be merged. Reviews from other contributors are very welcome and
  help get changes ready, but for now the maintainer gives the final approval.
- New pushes after an approval dismiss it, so the approved version is the one
  that gets merged.
- Add or update tests for behaviour you change, and update `README.md` when
  tools, parameters or configuration change.
- Agenda data can be confidential (see "Data Sensitivity & Privacy" in the
  README). Don't put real tokens, private event IDs or restricted content into
  tests, fixtures or issues.

## Credit

Every contributor is listed in the README's Contributors section, using
[all-contributors](https://allcontributors.org). This covers code, docs,
reviews, bug reports, ideas and testing, not only merged code. After your first
contribution lands, a maintainer comments on the pull request or issue:

```
@all-contributors please add @your-username for code, doc
```

The bot then opens a small pull request updating the list. Feel free to ask if
you think you've been missed, or to suggest additional contribution types
([emoji key](https://allcontributors.org/docs/en/emoji-key)).

## Licence

This project is MIT licensed. By submitting a contribution you agree that it is
licensed under the same terms (see [LICENSE](LICENSE)).
