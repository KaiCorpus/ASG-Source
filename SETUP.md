# Inspect and test ASG offline

ASG is an experimental source snapshot. The reproducible starting point is a static check, followed by a Linux regression suite on synthetic inputs. Stop at the end of the suite. You do not need a feed account, an API key, a CLI login, a model or any real media.

## 1. Check the download and the source

For a Git clone or GitHub source download, skip the optional ZIP steps and run the source verifier below from the repository root. The companion checksums apply only to a separately packaged archive.

If you have `ASG-source.zip`, `ASG-source.sha256.json` and `SHA256SUMS`, keep the three files together. Compare the ZIP hash against a trusted copy before extraction. From their containing directory on Linux, run the following in a new location where `ASG` does not already exist.

```sh
set -e
test ! -e ASG
sha256sum -c SHA256SUMS
python3 -I -B -m zipfile -t ASG-source.zip
python3 -I -B -m zipfile -e ASG-source.zip ASG
cd ASG
```

On Windows, use `Get-FileHash -Algorithm SHA256 .\ASG-source.zip` in PowerShell and extract to an empty directory. From the extracted root, use `python -I -B verify_source.py` with Python 3.12. The static check needs only the standard library.

On Linux, run these commands from the extracted root.

```sh
python3 -I -B verify_source.py
python3 -I -B -O verify_source.py
```

Expect `Verified 13 archived source files` in both runs. The verifier checks the exact module list, byte counts, SHA-256 and Python syntax without importing ASG. It will reject extra files in `source/`, including bytecode caches. Use `-B` and keep scratch state elsewhere. Do not regenerate the manifest to get around a mismatch.

The companion JSON lists the SHA-256 of every packaged file, including tests, docs, metadata and the verifier itself. The internal [source manifest](SOURCE_MANIFEST.json) covers only the modules. Neither a checksum nor a manifest authenticates a package if an attacker can replace both the files and the checksums.

## 2. Prepare an isolated Linux test environment

Use a clean Linux x86-64 environment with glibc and no private files, credentials, real media, service mounts or scheduled tasks. The runtime suite requires Linux features including `/proc`, file locking and executable temporary files. A Windows source check alone does not qualify the runtime.

Make these prerequisites available **before** testing. No dependencies are distributed in the archive.

- CPython 3.12 with `venv`, `ensurepip`, SQLite, SSL and system time zone data including `America/Los_Angeles`.
- Bash, standard Unix utilities and `unshare` with permission to create user and network namespaces.
- Linux FFmpeg and FFprobe with PNG input, H.264 via libx264, AAC, `atempo` and `loudnorm`. DejaVu Sans, Sans Bold and Sans Mono must be under `/usr/share/fonts/truetype/dejavu` for the commands below.
- One externally obtained Pillow 13.0.0 wheel for CPython 3.12, Linux x86-64, manylinux 2.27/2.28. Put it in a separate `wheelhouse` directory next to the extracted `ASG` folder. The [base lock](requirements-base-linux-x86_64-cp312.lock) specifies the expected hash. Verify the wheel's origin before use. No source build, alternate package or relaxed hash check is needed.

`requirements-observed.txt` describes other historical packages. Do not install it for this test. The dedicated server path supplies `server_newsroom.NewsDatabase` as a SQLite adapter. The older standalone fallback needs the absent `town_backend` module and may try a loopback API. Keep that path disabled. Do not install a similarly named package.

## 3. Exercise the entry points and run all eight suites

Start a **Bash** shell in the extracted root. Run the complete block in one session on an isolated machine. It builds a fresh environment outside the archive, suppresses inherited settings, and puts temporary files under one new directory. Some tests create executable stubs, so use a short scratch path on a filesystem that allows execution. Expect CPU work for one synthetic video.

```bash
set -euo pipefail
umask 077
root=$PWD
scratch=$(mktemp -d /tmp/asg.XXXXXXXX)
mkdir "$scratch/home" "$scratch/tmp"
printf 'Temporary test directory %s\n' "$scratch"

unshare --user --map-root-user --net --mount --fork \
  env -i HOME="$scratch/home" TMPDIR="$scratch/tmp" LC_ALL=C.UTF-8 \
  PATH="$(dirname "$(command -v ffmpeg)")":"$(dirname "$(command -v ffprobe)")":/usr/bin:/bin \
  ROOT="$root" SCRATCH="$scratch" PY312="$(command -v python3.12)" \
  WHEELHOUSE="$root/../wheelhouse" \
  /bin/bash --noprofile --norc <<'OFFLINE'
set -euo pipefail
cd "$ROOT"
"$PY312" -I -B - <<'PY'
from pathlib import Path
import sqlite3, ssl, sys, venv, zoneinfo
interfaces = {row.split(":", 1)[0].strip()
              for row in Path("/proc/net/dev").read_text().splitlines()[2:] if ":" in row}
routes = Path("/proc/net/route").read_text().splitlines()[1:]
if interfaces != {"lo"} or any(row.split()[1] == "00000000" for row in routes):
    raise SystemExit("Stop. Expected loopback only and no default route.")
if sys.version_info[:2] != (3, 12):
    raise SystemExit("Use CPython 3.12 for this wheel.")
zoneinfo.ZoneInfo("America/Los_Angeles")
print("Offline namespace verified", sys.version.split()[0], sqlite3.sqlite_version)
PY
"$PY312" -I -B verify_source.py
"$PY312" -I -B -m venv "$SCRATCH/venv"
app="$SCRATCH/venv/bin/python"
export PATH="$SCRATCH/venv/bin:$PATH"
"$app" -I -B -m pip --isolated --disable-pip-version-check install \
  --no-index --no-cache-dir --only-binary=:all: --require-hashes \
  --find-links "$WHEELHOUSE" -r requirements-base-linux-x86_64-cp312.lock
"$app" -I -B -m pip --isolated --disable-pip-version-check check
"$app" -I -B -c 'import PIL; print("Pillow", PIL.__version__)'
ffmpeg -version | sed -n '1p'
ffprobe -version | sed -n '1p'

# Only the disposable copy can accumulate state.
cp -R source "$SCRATCH/app"
"$app" -B "$SCRATCH/app/server_newsroom.py"
"$app" -B "$SCRATCH/app/server_worker.py" --prepare-only
mkdir "$SCRATCH/app/data-newsroom"
"$app" -B "$SCRATCH/app/server_worker.py" --prepare-only

for suite in tests/*_smoke.py; do
  printf '\nRunning %s\n' "$suite"
  "$app" -I -B "$suite"
done
"$app" -I -B verify_source.py
OFFLINE
```

If `unshare` is denied, stop. Use an isolated Linux VM that supports these namespaces. Keep host protections and test guards intact. If pip cannot find or verify the wheel, check the platform, path and original file. Do not enable the network as a fallback.

The three command-line checks should return `ingest_disabled`, then `deferred` with `newsroom_data_missing`, then `deferred` with `newsroom_database_missing`. These are expected safe stops. A successful exit code alone does not mean an edition was prepared. The `--prepare-only` flag skips publication but can perform expensive work with a configured candidate. Use it here only in the empty, isolated copy shown above.

The eight test scripts contain 108 tests. Look for an `OK` result from each script and check for any skips. The tests can enable a boundary temporarily for mocks. They do not require live accounts. Review the printed scratch location when done and discard the disposable environment. Do not copy its files into the archive.

| Suites in `tests/` | Coverage |
| --- | --- |
| `integrity_smoke.py` | 11 checks for changes, inventory errors, symlinks, optimization and syntax |
| `ingest_safety_smoke.py` | 17 feed and configuration checks |
| `editorial_safety_smoke.py`, `editorial_voice_smoke.py` | 20 editorial checks and 13 interface checks with synthetic subprocesses |
| `release_privacy_smoke.py`, `runtime_optin_smoke.py` | 6 policy and contact checks plus 4 tests of disabled account operations and receipts |
| `publish_safety_smoke.py` | 23 mocked publisher, history and eligibility checks |
| `offline_smoke.py` | 14 dedicated-path checks including SQLite, a real encode and decode, prepare-only reuse with substitutes, and tamper rejection |

## 4. Interpret the results

**Included render.** The offline test generates simple images and eight non-musical test tones, then runs Pillow, FFmpeg and FFprobe. It checks a roughly 61-second 1080 × 1920 video at 30 fps, 48 kHz stereo audio, loudness, image placement and the edition digest. The fixture supplies fabricated credits and a mock voice profile. Passing these checks establishes neither media rights nor real speech quality.

**Earlier eight-clip QA.** On December 26, 2026, an isolated rehearsal used a pre-existing, read-only Qwen3-TTS CPU installation and an artificial reference. A configured worker generated eight fictional English clips, 24 kHz mono PCM16, totalling 62.32 seconds before video timing or normalization. The earlier audit also records an isolated QA render with these clips. That duration describes the raw WAVs. This package contains neither the audio nor the video, and the suite above does not regenerate the speech. The evidence does not validate a clean voice build, real narrator consent, intelligibility, editorial approval or publication.

**Editorial work.** An earlier single authenticated draft on fictional evidence passed a structured eight-beat check. The present tests substitute local stubs. Actual CLI compatibility, real article and image retrieval, model-assisted review and a complete story-to-video run remain unverified. Check every claim against independent reporting, exact citations, dates and context. Mechanical evidence checks and model feedback cannot replace human review.

## 5. Understand the omitted components

For code review only, see [config.example.md](config.example.md). Ingestion, automatic selection, discovery, editorial requests, remote images and account operations default to disabled. A configuration flag is neither permission nor a network boundary.

- **State.** The dedicated modules use `data-newsroom/` beside their code. An isolated runtime copy must have its own state, locks and journals. This export uses ASG defaults under `~/.local/share/asg/` and `~/.config/asg/`. It supplies no migration, production ledger or schedule.
- **Images and sources.** Feed definitions and outlet allowlists are routing and validation rules. They convey no permission to copy, process or republish content. The image code can read local catalogs under `library/outputs/` even with remote requests off. Verify each source, creator, license version, modifications, credits and depiction rights independently.
- **Narration.** `server_voice.py` expects a separate `voices/qwen-runtime/venv/bin/python` under the ASG data root, local `models/<revision>/` inside that runtime and an authorized private reference with matching preset and transcript under `voices/approved/`. The source identifies `Qwen/Qwen3-TTS-12Hz-0.6B-Base` at `5d83992436eae1d760afd27aff78a71d676296fc` and checks two weight files. The remaining tokenizer, configuration and dependency set is not locked. Reference fields and the profile label are placeholders. There is no verified fresh installation recipe. Keep recordings, models, consent records and configuration outside the tree.
- **Accounts.** The channel identifier, covered history and some account classifications are withheld. Policy, terms and contact URL checks validate form only. The publisher requires a current eligibility callback for transition to public. That callback is an application check, not human consent. The worker can publish if configured. Do not use the authorization, playlist or publisher commands for offline verification. OAuth, account access, private uploads, retries, reconciliation and public transitions have no live validation here.

Any future deployment needs its own rights review, operator approval, protected configuration, human editorial review, tested recovery and independent validation. No scheduling or production activity is part of this guide.
