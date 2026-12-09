# Vendored Freehand

Alloy's `freehand` runner (`src/alloy/runners/freehand.py`) drives this
harness. The copy keeps it available if the upstream package or repository
goes away.

- Upstream: https://github.com/microsoft/FreeHand (MIT, see `LICENSE` and
  `THIRD_PARTY_NOTICES.md`)
- Package: `freehand-ai` 0.1.5 from PyPI, sdist
  `freehand_ai-0.1.5.tar.gz`, sha256 `f5617a9b3a58108f1914a18a61b22814ebb0c4ff37aef97533156d81ea688037`
- Kept: `src/`, `pyproject.toml`, `setup.cfg`, `LICENSE`, `README.md`,
  `THIRD_PARTY_NOTICES.md`, unmodified. Left out: the sdist's `tests/`
  (2 MB) and `src/freehand_ai.egg-info/`.

Alloy does not import this code: the runner runs Freehand under Freehand's own
interpreter, found from the `freehand` launcher on PATH. Install it from here:

```sh
uv tool install ./vendor/freehand-ai     # or: pipx install ./vendor/freehand-ai
```

Alloy patches Freehand at run time, not in this tree
(`src/alloy/runners/freehand_shim.py`): folder trust, Codex sign-in, headless
fork, per-call usage. When upgrading, replace this directory with the new
sdist's files, update the version and hash above, and run
`tests/test_runners_freehand.py` plus one live call of each kind (new, resume,
fork).
