# Contributing

Beyond code, the most useful contribution most people can make is **hands-on testing against your own hardware** — running beta releases, sharing diagnostics dumps and debug logs from your install when something the integration doesn't cover, and iterating until it works. If you have a device family, a co-branded app, or a feature that isn't supported (video streaming, WaterStop bidirectional control, an unrecognised device family, a new co-branded app, …), see the [Help Wanted section in the README](README.md#help-wanted) for the areas that need community input and how to get involved.

## Development Setup

The dev image (`Dockerfile.dev`) carries every tool at the supported floor. Build it once and run the `make` targets inside it:

```bash
docker run --rm -v "$PWD":/app -w /app aegis-ajax-dev make check
```

The targets themselves call `pytest`, `ruff`, `mypy` and `vulture` directly, so they also work on a host that has the dev dependencies installed (`pip install -e .[dev]`).

```bash
git clone https://github.com/bvis/aegis-hass.git
cd aegis-hass

# Configure git hooks (one-time; pre-push runs lint, format, typecheck, dead-code and tests in the dev image)
make setup

# Build dev container
make build-docker

# Compile protobuf files
make proto

# Run all checks
make check
```

## Commands

| Command | Description |
|---|---|
| `make setup` | One-time: configure git hooks (`core.hooksPath = .githooks`) |
| `make build-docker` | Build the `aegis-ajax-dev` image from `Dockerfile.dev` |
| `make check` | Run all checks (lint, format, typecheck, tests, dead code) |
| `make test` | Run unit tests with coverage |
| `make test-e2e` | Run E2E tests (requires AJAX_EMAIL + AJAX_PASSWORD) |
| `make lint` | Run linter |
| `make format` | Format code |
| `make typecheck` | Run type checker |
| `make proto` | Compile protobuf files (add `PROTOS="path/rel/to/proto_src.proto"` for just one) |
| `make cli` | Interactive connection test |

## Supported versions

**Minimum Home Assistant: 2025.11.0. Minimum Python: 3.13.**

The minimum is not a guess about which APIs we call — it is the oldest core that can
*install* the integration at all. Home Assistant runs every requirement in
`manifest.json` through pip with its own `homeassistant/package_constraints.txt`, and
that file pins `grpcio` exactly. Our floor is `grpcio>=1.75.1` (stamped into the
generated stubs, see above), and:

| Home Assistant | pins `grpcio` | our `grpcio>=1.75.1` resolves? |
|---|---|---|
| 2025.10.x and older | `==1.72.1` or older | no — `ResolutionImpossible`, setup fails |
| 2025.11.0 | `==1.75.1` | yes |
| 2026.4+ | `==1.78.0` | yes |

So anything below 2025.11.0 fails with *"Requirements for aegis_ajax not found"*, no
matter which HA APIs the code touches. The Python floor follows from the HA floor:
2025.11 requires >=3.13.2, and every core from 2026.3 on requires >=3.14.2 — which is
why CI runs both 3.13 (oldest supported, resolves HA 2026.2.x) and 3.14 (resolves the
current core).

**Never raise a requirement floor above the version the minimum core pins.** Our
requirements carry no upper caps, so a transitive collision (a dependency of ours
capped below what the core pins) cannot happen — the exposure is entirely the
inverse and entirely self-inflicted: bumping `grpcio` or `protobuf` in
`manifest.json` past the pin above breaks every install at once, silently, with
the failure surfacing as a Home Assistant setup error rather than anything of
ours. `scripts/check_ha_requirement_floors.py` is the guard (a CI job runs it, and
the weekly build re-runs it so a core-side pin change surfaces on its own):

```bash
python3 scripts/check_ha_requirement_floors.py              # against the hacs.json minimum
python3 scripts/check_ha_requirement_floors.py --ha 2026.9.2
python3 scripts/check_ha_requirement_floors.py --pins-only  # no package index access
```

If it fails, the fix is one of two: lower our floor, or raise the minimum in
`hacs.json` to a core whose pin satisfies it — and then the rest of the
declarations below have to follow.

These declarations have to agree, and `tests/unit/test_supported_versions.py` fails if
they drift: `hacs.json` (`homeassistant`), `pyproject.toml` (`requires-python`, the
`homeassistant>=` dev floor, `tool.ruff.target-version`), `Dockerfile.dev`
(`ARG PYTHON_VERSION`) and `.github/workflows/ci.yml` (the test and type-check
matrices). Lint runs at the floor. The type check runs on every tested Python, each
against the core that interpreter installs, so mypy has no `python_version`: to
check the newer one locally, build the image with `--build-arg PYTHON_VERSION=3.14`.
Two CI jobs have no local equivalent in the pre-push hook: `proto-runtime-floor`
and `ha-requirement-floors` (`scripts/check_ha_requirement_floors.py`, below).

## Regenerating protobuf stubs

Two rules, both enforced by `tests/unit/test_proto_gencode_version.py`:

**Always compile through `make proto`, never an ad-hoc `python -m grpc_tools.protoc`.** Every generated stub embeds the version of the compiler that produced it, and protobuf refuses to load a stub built by a version newer than the runtime installed next to it. A stray compiler therefore ships code that raises `VersionError` on import for every user — which is exactly what happened in the 1.15.1 betas (#354). `make proto` verifies the installed `grpcio-tools` matches the exact pin in `pyproject.toml` before writing anything, and refuses to run if it doesn't (rebuild the dev image: `make build-docker`).

**Regenerate only what you changed:** `make proto PROTOS="systems/ajax/.../hub_device.proto"`. A full `make proto` rewrites ~2600 files and buries the real change; a partial one keeps the diff reviewable. Bumping the `grpcio-tools` pin is the exception — that requires a full recompile so the whole tree stays on one version, plus raising the `protobuf`/`grpcio` floors in **both** `manifest.json` and `pyproject.toml` to whatever the new compiler stamps in.

## Requests to Ajax

Never make the integration call Ajax's servers more than the official app would. Use data that already flows (device stream, hub status channel, push, the periodic refresh) rather than adding a request. Any PR that touches the network must say how many extra calls it makes; the answer should almost always be zero. See [Why some values from the Ajax app are missing](README.md#why-some-values-from-the-ajax-app-are-missing).

## Commit Conventions

We use [Conventional Commits](https://www.conventionalcommits.org/):

- `feat(scope):` New feature
- `fix(scope):` Bug fix
- `docs:` Documentation
- `chore:` Maintenance
- `refactor:` Code refactoring
- `test:` Tests

## Signed commits

`main` only accepts signed commits, so a pull request whose commits show as *Unverified* on GitHub can't be merged. Set signing up once, following GitHub's guides: [telling Git about your signing key](https://docs.github.com/en/authentication/managing-commit-signature-verification/telling-git-about-your-signing-key) (an SSH key is the quickest) and [signing commits](https://docs.github.com/en/authentication/managing-commit-signature-verification/signing-commits). `git config --global commit.gpgsign true` then signs every commit you make.

To sign commits you have already pushed, where `N` is the number of commits in your pull request:

```bash
git rebase --exec "git commit --amend --no-edit -S" HEAD~N
git push --force-with-lease
```

That recipe is for a branch with a straight line of commits. If yours has merge commits (for example, you merged `main` into it), say so in the pull request and we'll sort it out together.

## Credentials and secrets

Do not commit FCM credentials (`fcm_project_id`, `fcm_app_id`, `fcm_api_key`, `fcm_sender_id`), Ajax session tokens, OAuth client secrets, or any other credential — in source, tests, fixtures, issues, PR descriptions, or commit messages. Each user supplies their own values through the integration's config flow (Settings → Devices & Services → Aegis for Ajax → Configure) or through the Repair card. See the README's [Where the values live](README.md#where-the-values-live) section for how a user extracts them from their own Ajax mobile app.

Patterns to watch for in `git diff` before staging:

- `AIza[A-Za-z0-9_-]{35}` (Google API key)
- `1:[0-9]+:android:[0-9a-f]+` (Firebase App ID)
- `.env`, `credentials.json`, `*.pem`, `*.p12` files
- Long alphanumeric strings paired with words like `token`, `secret`, or `bearer`

GitHub's secret scanning runs on every push. Alerts on credentials in current code should be fixed by reverting the commit and re-staging without the value.

## Adding a New Device Type

1. Find the device's `ObjectType` variant in the proto files
2. Register it in the handler table in `device_handlers.py` (binary-sensor keys plus any capability flag: `is_camera`, `is_phod`, `is_doorbell`, `has_siren_settings`, …)
3. If it has switch/relay capabilities, add to `SWITCH_DEVICE_TYPES` in `switch.py`
4. Write tests for the new mappings
5. Update `README.md` device table

## E2E Testing

```bash
AJAX_EMAIL=your@email.com AJAX_PASSWORD=yourpass make test-e2e
```

Destructive tests (arm/disarm) are skipped by default. To run them:

```bash
AJAX_EMAIL=... AJAX_PASSWORD=... pytest tests/e2e/ -v -m "e2e"
```
