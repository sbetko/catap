# Release Checklist

## For each release

1. Update `project.version` in [`pyproject.toml`](./pyproject.toml), then run
   `uv lock`.
2. Add release notes in [`CHANGELOG.md`](./CHANGELOG.md).
3. Run `uv sync --group dev` and the
   [quality checks in `README.md`](./README.md#quality-checks).

Run the permissioned integration tests on the latest macOS release. Grant the
test runner access to System Audio Recording, Microphone, and Automation.
Close QuickTime Player, keep the default output audible, and pause other audio.

```bash
CATAP_RUN_INTEGRATION=1 CATAP_RUN_TONE_INTEGRATION=1 \
  CATAP_RUN_INTERRUPT_STRESS=1 uv run --group dev pytest -m integration
```

Every test must run with zero skips. The suite plays audible tones, controls
QuickTime Player, and records the default microphone, so hosted CI can't run it.

4. Commit and tag:

```bash
git add pyproject.toml uv.lock CHANGELOG.md
git commit -m "chore: release X.Y.Z"
git tag vX.Y.Z
git push origin main vX.Y.Z
```

5. Publish to TestPyPI:

```bash
gh workflow run publish-test.yml --ref vX.Y.Z
gh run watch
```

6. Smoke-test the TestPyPI upload:

```bash
uv venv --clear --seed --python 3.12 /tmp/catap-testpypi
source /tmp/catap-testpypi/bin/activate
pip install \
  --index-url https://test.pypi.org/simple/ \
  --extra-index-url https://pypi.org/simple/ \
  catap==X.Y.Z
catap --help
catap list-apps
```

(The `--extra-index-url` is required because TestPyPI does not mirror
the `pyobjc-*` runtime dependencies.)

7. Create the GitHub Release for `vX.Y.Z`. This runs `publish.yml`.
8. Confirm the workflow succeeds and `catap==X.Y.Z` is on PyPI.

## Optional smoke checks after publish

```bash
uv venv --clear --seed --python 3.12 /tmp/catap-smoke
source /tmp/catap-smoke/bin/activate
pip install catap==X.Y.Z
catap --help
```
