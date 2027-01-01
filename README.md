# Automatic Shorts Generator (ASG)

**Experimental Python source archive.** ASG explores how to turn a group of news reports into a short, captioned vertical video. The included tests use fictional stories, generated images and synthetic audio. You can inspect the code and run those tests without a model, an account or a publisher.

There is no installer or supported production deployment. The project is available under the [MIT License](LICENSE). AI tools assisted in creating the project.

## Start with a local check

Clone or extract into a new directory. From the directory containing this file, run the following with Python 3.12.

```sh
python3 -I -B verify_source.py
```

The verifier compares all 13 files under [source/](source/) with [SOURCE_MANIFEST.json](SOURCE_MANIFEST.json) and parses Python syntax. It does not import the application. A match checks consistency with the supplied manifest. It cannot authenticate the sender or verify the rest of the archive.

See [SETUP.md](SETUP.md) for the optional archive check, offline Linux environment, CLI checks and test commands. Leave network access, credentials and scheduling out of the test environment. [config.example.md](config.example.md) explains the disabled settings.

## What has been tested

| Evidence | What it shows | Limits |
| --- | --- | --- |
| Offline regression suite | Dedicated SQLite flow, synthetic feeds, editorial and narration interfaces, mocked publishing controls, integrity and privacy checks. The renderer encodes and decodes a 1080 × 1920 test video with eight credited frames. | The included render uses generated shapes and a test tone. No live service or voice model runs. |
| Earlier isolated Qwen rehearsal | An existing CPU runtime generated eight fictional narration clips from an artificial reference. The clips totalled 62.32 seconds of raw audio. An isolated QA render using the eight clips was also reported. | The runtime was already installed. The clips, model, reference and QA video are excluded. This is separate from the synthetic render above. |
| Earlier editorial rehearsal | One authenticated text draft on fictional evidence passed the then-current structured checks. | This did not exercise a complete review, live reporting or the current workflow end to end. |

**Still unverified** are a clean installation of the voice stack, complete model and dependency locks, real-source and image rights review, full editorial approval, OAuth, private upload and recovery, and public publishing. A passing test or model critique cannot establish the truth of a story, permission to reuse material or consent to publish.

## Code map

| Stage | Files under `source/` | Role |
| --- | --- | --- |
| Collection and selection | `newsroom.py`, `server_newsroom.py`, `news_auto_queue.py`, `edition_cadence.py` | Group reports, maintain local state and select eligible events. The dedicated path supplies a SQLite adapter. The legacy `town_backend` dependency is absent. |
| Editorial work | `server_produce.py`, `server_photos.py` | Prepare structured drafts, check citations, select images and record credits. |
| Narration and rendering | `server_voice.py`, `server_render.py`, `server_presentation.py` | Call a separate local voice runtime, compose frames and captions, and check the encoded file against its edition. |
| Coordination and account operations | `server_worker.py`, `server_authorize.py`, `server_publish.py`, `server_playlist.py` | Coordinate jobs, verify eligibility and manage account operations. Use only the isolated tests in the setup guide. |

## Scope and reuse

[RELEASE_CHANGES.json](RELEASE_CHANGES.json) describes the export. The [base lock](requirements-base-linux-x86_64-cp312.lock) pins one Linux Pillow wheel. [requirements-observed.txt](requirements-observed.txt) is an inventory of earlier environments.

No Git history, private configuration, credentials, account data, news articles, photos, fonts, reference recordings, video, models, weights, third-party executables or runtime state are included. Code references to external tools, services and content confer no rights to them. Check the applicable terms, permissions, attribution and consent before any use beyond these offline fixtures.
