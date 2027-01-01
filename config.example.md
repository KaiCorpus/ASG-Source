# Offline configuration reference

This file is documentation. ASG does not load it. Use a new home directory and a process with a clean environment inside the offline environment in [SETUP.md](SETUP.md). A switch cannot isolate the process from the network or grant consent.

| Setting | Offline value | Purpose |
| --- | --- | --- |
| `NEWSROOM_AUTO_INGEST` | `0` | Disable feed ingestion. |
| `NEWSROOM_USE_DEFAULT_FEEDS` | `0` | Leave the built-in feed list inactive. |
| `NEWS_AUTO_SELECT`, `NEWS_AUTO_DISCOVER` | `0` | Disable selection and discovery. |
| `ATH_EDITOR_ENABLED` | `0` | Leave article retrieval and the editorial CLI disabled. |
| `ATH_REMOTE_PHOTOS_ENABLED` | `0` | Disable remote image retrieval. |
| `ATH_YOUTUBE_ENABLED` | `0` | Disable YouTube account operations. |

The harness creates its own synthetic inputs. If a separate scratch copy needs an explicit empty feed list, `NEWSROOM_SOURCES` takes the **path to a file** containing `[]`. An invalid explicit file does not select the built-in feeds. The application can still see local files, so keep real archives and credentials outside the test environment.

Leave `ATH_CODEX_BIN`, `ATH_EDITOR_MODEL`, `ATH_PHOTO_ARCHIVE`, `ATH_PHOTO_CONTACT_URL`, `ATH_PRIVACY_POLICY_URL`, `ATH_TERMS_URL` and `ASG_YOUTUBE_TOKEN` unset. A test may set temporary values for a local stub or mock. Keep voice profiles and account settings absent. `ATH_FONT_DIR` can point to a reviewed DejaVu directory when testing a different host layout.

Remote photo contact and OAuth privacy and terms pages require separate review. No such pages are supplied. Synthetic policy URLs in the tests are strings for validation only. Never visit them as part of setup.
