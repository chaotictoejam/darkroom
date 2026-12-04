# Darkroom

Local-first video and podcast editor: record or upload tracks → transcribe locally (faster-whisper) → Claude generates an edit decision list (EDL) → review in the browser/desktop app → render with FFmpeg.

## Principles (from ROADMAP.md, apply to every change)

The point of Darkroom is that **nothing leaves the user's control**.

- **Local by default.** Everything must work with no cloud set up, including AI (local models; see `docs/private-ai.md`).
- **Cloud is opt-in and self-hosted** in the user's own account (AWS or similar), and data stays inside that account. Never add a shared Darkroom service or send user data to a third party by default. The only thing that leaves the machine today is transcript text in the Analyse step: Bedrock keeps it in the user's AWS account; the direct Anthropic API is a third party and must be an explicit, labelled opt-in.
- **Bedrock:** don't enable invocation logging; prefer data retention mode `none`; don't silently use models that require retention or human review (Claude Fable 5/5.1) or `global.` inference profiles.
- Cloud resources are **session/job-scoped** and cleaned up automatically.
- Say plainly in the UI when something will be sent off the machine.

## Commands

```bash
make install           # pip install -e "backend/[dev]" into .venv + npm install in frontend/
make dev               # backend :8000 (reload) + Vite :5173 — open http://localhost:5173
make build             # frontend → frontend/dist (FastAPI serves it at :8000)
make lint              # TypeScript check (tsc --noEmit)
make test              # frontend unit tests (Vitest; npm run test:watch to watch, npm run test:coverage for coverage)
make desktop-install   # Electron into desktop/node_modules
make desktop           # build, then Electron starts its own backend on a free port
make desktop-dev       # backend + Vite + Electron with hot reload

cd backend && ../.venv/bin/python -m pytest -q tests   # backend tests (need ffmpeg on PATH)
cd backend && ../.venv/bin/python bench/transcription.py --help   # transcription benchmark (pip install -e ".[bench]")
```

Requires Python 3.11+ (pyproject), Node 20.19+ or 22.12+ (Vite 8), full FFmpeg. AI provider config lives in `.env` (see `.env.example`).

## Layout

- `backend/darkroom/` — FastAPI app
  - `main.py` app + SPA serving; `run()` honours `DARKROOM_PORT`; `__main__.py` lets the desktop app run `python -m darkroom`
  - `storage.py` project JSON persistence + `editing_project()` lock
  - `api/projects.py` CRUD + PATCH (including a project's `group`) · `api/groups.py` groups in use, rename, ungroup · `api/media.py` upload, word cuts/mutes, transcript edits, waveform · `api/music.py` the global music library and a project's sound cues · `api/jobs.py` transcribe/analyse/render/preview jobs + WebSocket progress, and `retranscribe` (re-decode one time range and splice it into the transcript) · `api/takes.py` recording studio takes, per-take transcription worker, crash recovery · `api/publish.py` DarkRelay episode details, cover art, bundle export job
  - `services/transcription.py` faster-whisper (cached model, VAD + batched pipeline, int8 CPU / float16 CUDA, default model by device and language: `small` for English on CPU, else `turbo`) + transcript merge · `services/editor.py` Claude EDL generation (Anthropic API or Bedrock) · `services/renderer.py` FFmpeg rendering (video, and MP3/WAV for audio-only), face-centred crops · `services/takes.py` chunk append, finalise to WAV, join takes, transcript offsets · `services/publish.py` DarkRelay bundles (edited-time transcripts and chapters, `episode.json`) · `services/library.py` the global music library (import, measure, index) · `services/music.py` sound cues: placement in edited time, the duck envelope and the mix filter graph
- `frontend/src/` — React + TypeScript + Vite
  - `App.tsx` routes between views by `project.source` and `project.status` (no router library)
  - `views/` Welcome (project grid, filtered by group; New Project: Upload or Record), Setup (upload), Studio (recording), Processing, Editor · `components/` TranscriptEditor, VideoPreview, `Timeline/` (`Timeline.tsx` drag/selection state and lanes; `useTimelineView.ts` zoom/pan; pure logic in `chunks.ts`, `zoom.ts`, `ruler.ts`, `waveform.ts`, `timeMap.ts` source ↔ edited time; `SelectionToolbar`, `ZoomControls`, `PauseChip`, `Waveform`, `MusicLane` with cue logic in `musicCues.ts`), `Editor/` (sidebar panels: EDL, render, publish to DarkRelay, music & sound, manual analysis, advanced tools; Analyse confirm and episode details dialogs), `Studio/` (mic engine, AudioWorklet, chunk uploader, waveform lanes, meters, takes strip), `Projects/` (Welcome grid card, group chips, move/rename/confirm dialogs)
  - `transcriptionOptions.ts` Whisper model and language lists shared by Setup and Studio · `projectGroups.ts` grouping and filtering for the project grid
  - `api/client.ts` typed API client + `subscribeToProgress` WebSocket · `api/types.ts` shared types
  - `desktop.ts` typed `window.darkroom` bridge (undefined in a plain browser)
- `desktop/` — Electron shell: `main.cjs` (spawns backend, permissions, CSP, single instance), `preload.cjs` (bridge)
- `infra/` — optional AWS CDK (Python) stacks; `infra/bench/run-gpu-benchmark.sh` runs the transcription benchmark on a temporary EC2 GPU instance
- `backend/bench/` — transcription benchmark (`README.md`: datasets, running locally/on AWS, sharing results); committed results without transcripts in `bench/results/`
- `docs/` — design plans for roadmap items (`private-ai.md`: local AI and Bedrock data handling); `ROADMAP.md` — Done / Next / Ideas
- `projects/` — user data, gitignored; never commit or delete it

## How things work

**Projects** are `projects/<8-hex-id>/project.json` plus media and `output/`. `save_project` writes atomically. When adding a field to the project, add it to `new_project()` **and** to `_DEFAULTS` in `storage.py` so old projects backfill.

**Projects have a `source`:** `"upload"` or `"record"` (backfilled to `"upload"`).

**Projects have a `group`:** a free-text label the Welcome grid filters by, `""` when ungrouped (backfilled). There is no group record anywhere — a group exists while a project names it — and names are compared case-insensitively, so renaming or emptying a group PATCHes every project in it (`api/groups.py`).

**Status lifecycle:** upload: `created → uploaded → transcribing → transcribed → analyzing → ready`; record: `recording` (in the studio) `→ transcribed` on Finish & edit, then the same. Plus `rendering` and `error`. Keep `ProjectStatus` in `api/types.ts` and `App.tsx` routing in sync with the backend.

**Speakers/tracks:** up to 4, ids `A`–`D`. Uploaded files are named `cam_<id>_<name>`; recorded projects get joined tracks `cam_<id>.wav`. Each speaker's track is transcribed separately and merged by time. Audio-only projects have `project_type: "podcast"`; for uploads it's detected from the files (any real video stream → `video`, recorded in `has_video`). The Render panel switches a video project to audio only (and back, if `has_video`) by PATCHing `project_type`: that changes the editor's player, the export formats and whether the DarkRelay bundle gets a video, and deletes nothing.

**Concurrent writes:** background jobs run alongside each other (e.g. a take transcribing while the next records), so change a project with `with editing_project(project_id) as proj:` (per-project lock, load, save) rather than a bare `get_project` → `save_project`.

**Preview proxy:** video projects play a rendered proxy of the edit (`render_preview`) instead of the source file. Each render writes a new `output/preview_<ms>.mp4` (temp file, then `os.replace`) and prunes all but the newest two: overwriting the file the editor is playing stalls playback. A preview requested while one renders is queued and re-rendered from the project as saved then (`_preview_jobs` in `api/jobs.py`), so the proxy can't silently stay behind the cuts. The editor keeps one WebSocket subscription for `preview_*` events and maps times through the ranges the loaded proxy was built from (`proxyRangesRef`), which may be a render behind. With music a proxy is two FFmpeg passes — the speech concat, then the mix — and the first is cached in `output/speech_cache/<fingerprint>.<ext>`, fingerprinted on the kept pieces, word mutes, output kind and source files but **not** on the cues, so an edit that only moves a cue re-runs the mix alone. The speech level the cues are placed under is measured by `ebur128` inside that pass (parsed from FFmpeg's stderr, which is why `_run_ffmpeg` returns it); bump `_SPEECH_CACHE_VERSION` when the speech pass itself changes.

**Music and sound cues:** the library is **global** (`~/.darkroom/library`, or `DARKROOM_LIBRARY_DIR`), not per project, and every import is transcoded to stereo 48 kHz FLAC with its integrated loudness measured and stored. A project's `sound_cues` name a library track and are anchored in **source** time, like chapters, so cutting speech moves them. A cue's `gain_db` is **relative to the voice**: `services/music.py` turns it into an absolute gain from the track's loudness and the speech level, which is why music is mixed in the **second** pass of `_encode_normalized` (after the speech is at −16 LUFS) rather than before `loudnorm`. Ducking comes from the transcript, not a compressor: word spans become a gain envelope that is written out as raw floats and multiplied into the music with `amultiply`. Cues never extend the output — they are clamped to the end of the speech. Audio-only projects play their source files until they have cues, then get an `.m4a` mix proxy (`render_preview`), since music exists only in the mix.

**Long-running jobs** run in a `threading.Thread` and report through `_update_progress(project_id, status=..., progress={step, percent, message})` in `api/jobs.py`, which saves the project and pushes to WebSocket subscribers. Follow that pattern for new jobs; don't block the event loop (use `asyncio.to_thread` for slow work in async routes). uvicorn must run with **one worker**: the Whisper model and job state live in process memory.

**FFmpeg/ffprobe** are called via `subprocess` with arg lists (never `shell=True`).

**Recording studio** (`docs/recording-studio.md`, Phase 1 done: audio only):
- Takes live in `projects/<id>/takes/take_NNN/`. While recording, each mic's 1-second `MediaRecorder` chunks are POSTed to `/api/projects/:id/takes/:take/mic_<id>/chunk?offset=N` and appended to `mic_<id>.part`; the byte offset makes resends safe and gaps an error.
- **Stop** finalises each `.part` to mono 48 kHz 16-bit WAV (`mic_<id>.wav`), then queues the take for transcription. One worker transcribes one take at a time; results go to `take_NNN/transcript.json` with take-relative times, and progress is pushed as WebSocket events `{type: "take", take}`.
- **Finish & edit** joins takes in strip order into `cam_<id>.wav` (silence for a mic missing from a take), shifts take transcripts into `merged_transcript`, and saves `take_boundaries`.
- On startup, `recover_unfinished_takes()` finalises takes left `recording` by a crash (flagged `recovered`) and requeues unfinished transcriptions.
- Live waveforms come from an `AudioWorklet` (`components/Studio/peak-worklet.js`, one peak per 10 ms). It must load as a bundled file: the production CSP blocks blob/data script URLs, which is why `vite.config.ts` never inlines `.js` assets.
- Uploads still pass through `api/media.py::_normalize_recording`, which transcodes duration-less streamed WebM/Ogg (e.g. browser recordings) to FLAC.

**Publishing to DarkRelay** (`docs/publishing-darkrelay.md`, Phase 1 done: bundle export). The bundle format belongs to DarkRelay (`packages/core/src/bundle.ts` in chaotictoejam/darkrelay); keep `services/publish.py` in step with it. Bundles go to `output/darkrelay/` plus `output/darkrelay.zip`. Transcripts and chapters are mapped into edited time with the same kept pieces the renders use (`_apply_word_cuts`); chapters are stored in source time. `publish.guid` is set on the first export and never changed. Export writes local files only; anything that uploads must be an explicit, labelled step.

## Conventions

- **Frontend:** inline `style={{}}` objects using the CSS variables in `index.css` (`--bg`, `--bg-card`, `--bg-elevated`, `--border`, `--text`, `--text-muted`, `--accent`, `--radius`). No CSS framework. TS is strict with `noUnusedLocals`/`noUnusedParameters`.
- **Same-origin, relative URLs only** (`/api/...`, `/projects/...`). Never hardcode `localhost:8000`: Vite proxies in dev, and the desktop app uses a random port.
- Desktop-only features go through `window.darkroom` and must degrade gracefully in a browser (`if (desktop) ...`).
- **Electron security:** `contextIsolation` + `sandbox` on, no Node in the renderer. The permission handler in `main.cjs` is an allow-list (currently microphone + clipboard write); camera/screen capture must be added there explicitly. Production pages get a strict CSP: no external scripts, inline `<script>`, or blob/data script URLs (AudioWorklets included).
- Python: type hints, small private helpers prefixed `_`, module docstrings at the top of files.
- Commits: one logical change each, imperative subject line; work on a feature branch, not `main`.

## Planning docs

Roadmap items have a plan in `docs/` with Goals, design, a phased **TODO** checklist, Decisions and Open questions. When implementing:
- Read the relevant plan first and follow its Decisions.
- Tick TODO boxes as work lands; move finished roadmap items to **Done** in `ROADMAP.md`.
- Record new decisions in the doc's Decisions table rather than only in code or commit messages.

## Testing

- Backend: pytest in `backend/tests/` (uses `tmp_path`; skips if ffmpeg is missing). Point `DARKROOM_PROJECTS_DIR` at a temp dir for anything that touches storage, or monkeypatch `PROJECTS_DIR` in each module that imported it (see `tests/test_takes.py`, which also stubs `transcribe_file` so no Whisper model is needed).
- DarkRelay bundles: `tests/test_bundle_criteria.py` checks exports against `tests/bundle_criteria.py` (DarkRelay's rules, mirrored). Keep the checker in step with DarkRelay; `DARKRELAY_DIR=/path/to/darkrelay` (with `npm install` done) also runs bundles through DarkRelay's own code.
- Frontend: Vitest + React Testing Library in jsdom (`make test`). Tests sit next to the code as `*.test.ts(x)`; `src/test/setup.ts` cleans up between tests and stubs pointer capture. Test pure logic directly and components through their roles and events. `make lint`, `npm run test:coverage` and `npm run build` must pass.
- Coverage thresholds live in `vite.config.ts`: a global floor just under the current numbers (raise it as tests land, never lower it) and 100% for everything in `components/Timeline/` except `Timeline.tsx`. Logic or components pulled out of a component need full coverage.
- End to end: Playwright can drive the app in Chrome (or the desktop app via `_electron`). Launch with `--use-fake-device-for-media-stream --use-fake-ui-for-media-stream` to record without real mics (two fake inputs, a full-scale beep each second, so meters show clipping). PATCH the project's `transcribe_model` to `tiny` to keep transcription fast.
- CI: `.github/workflows/tests.yml` runs the frontend checks (tsc, Vitest with coverage thresholds, build; Node 22) and backend pytest (Python 3.11 with FFmpeg and the `bedrock` extra) on every PR and push to `main`. It has no secrets, so tests must stub AI providers and never download a Whisper model. Actions are pinned to commit SHAs.
- First real transcription downloads the selected Whisper model (hundreds of MB to GBs).

## Known gotchas

- Manual `word_cuts`/`word_mutes` apply to the preview, full edit (EDL or split layout), vertical and MP3/WAV renders (`_apply_word_cuts`, `_mute_filter` in `renderer.py`), but not to shorts/clips (#47). Sound cues follow the same rule.
- Deleting a library track leaves cues that name it in place; they are skipped at render and shown as missing in the editor.
- `make desktop` needs a built frontend; `make desktop-dev` needs ports 8000 and 5173 free.
- Upload currently reads whole files into memory (`await f.read()`); fine for audio, heavy for large video (planned fix in `docs/fast-transcription.md`).
