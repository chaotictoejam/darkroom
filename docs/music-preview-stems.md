# Music preview stems: hear a cue change without re-rendering the episode

Status: **planned**, not started. Follows on from [recording-studio.md](recording-studio.md) Phase 6 (music and sound cues), which is done.

Changing a music cue should be as immediate as dragging a slider, because that is what it is. Today it re-encodes the whole episode. This plan renders the cues on their own, as short **stems**, and lets the browser lay them over the speech proxy it is already playing.

---

## Goals

- **A cue edit costs the cue, not the episode.** Rendering a 78-second bed should take about a second, whatever the episode's length.
- **No reload on a cue edit.** The speech proxy's `src` never changes, so playback does not stall, the playhead does not have to be carried over, and you can keep listening while the music updates.
- **One source of truth for the mix.** Cue placement, levels relative to the voice, and ducking stay in `services/music.py` and are rendered by FFmpeg. The browser schedules audio; it does not compute gains or envelopes.
- **No change to exports.** `render_project` keeps mixing in `_encode_normalized` exactly as it does now.
- Everything stays local; no new data leaves the machine.

## Non-goals

- Mixing in the browser from first principles (a WebAudio reimplementation of `build_music_filter`). That would duplicate the gain and ducking maths and let the preview drift away from the export.
- Making a **cut** edit cheaper. Cutting a word genuinely changes the speech, and the speech pass has to run; it is ~8 s on a half-hour episode and already cached (see below).
- Live scrubbing of a cue while dragging. The debounce in `handleCuesChange` stays; this plan shortens what happens after it, not before.
- Video projects getting a separate video path. Stems are audio; a video proxy keeps its own video and loses only its music mix.

---

## What exists today

After [#54](https://github.com/chaotictoejam/darkroom/pull/54), a proxy preview with music is two FFmpeg passes in `render_preview`:

1. **Speech pass** — concat the kept pieces, measure the level with `ebur128` in the same pass, and store the result in `output/speech_cache/<fingerprint>.<ext>`. Fingerprinted on the kept pieces, word mutes, output kind and source files, but **not** on the cues, so a cue edit reuses it.
2. **Mix pass** — `_mix_preview_music` lays the cues over that file and writes `output/preview_<ms>.<ext>`, which the editor plays.

Measured on a real half-hour audio-only episode (28087656) with one 78-second ducked bed:

| | time |
|---|---|
| speech pass | ~8 s |
| mix pass | ~12 s |

Profiling the mix pass isolates where that goes. Against the same cached speech proxy: decoding it took **1.0 s**, the entire music filter graph — trim, gain, fades, `adelay`, `amix`, `alimiter` — took **2.1 s**, and the AAC encode of the result took everything else.

The mixing was never the cost. Re-encoding the whole episode is, and no codec gets out of it — `aac -aac_coder fast` (11.99 s), `libopus` (11.61 s) and `libmp3lame` (13.06 s) all land in the same place. The cue covers 4.5 % of the episode; the other 95.5 % is re-encoded to bytes identical to what is already in the cache.

Playback lives in `views/Editor.tsx`: a native `<audio controls>` or `<video controls>` bound to `proxyUrl`, with `onProxyTime`, `onProxyLoaded` (which carries the playhead across a re-render via `resumeRef`) and `onProxyError`. The element, not the app, owns play, pause, scrub, volume and speed.

---

## Design

### Stems

A **stem** is a short rendered file holding the cues alone — placed, gained relative to the measured speech level, faded, looped and ducked exactly as the mix pass would have done — plus the output time it starts at.

Cues are grouped into **clusters**: contiguous runs of cue spans, merged when they are within a few seconds of each other. One stem per cluster. An intro and an outro are two small stems, not one file spanning the episode. The common case (one bed, or an intro plus an outro) is one or two files of tens of seconds.

`render_preview` with cues then becomes: render or reuse the speech pass, render or reuse the stems, and **return both** — no mix pass. The file the editor plays is the cached speech proxy itself, served from `output/speech_cache/`, which `main.py`'s `{filename:path}` route already handles.

### Scheduling in the browser

The speech proxy stays in the same media element. It is routed through a `MediaElementAudioSourceNode` into an `AudioContext`, and each stem is fetched, decoded once, and played as an `AudioBufferSourceNode` scheduled on **that same context's clock**.

This is the part worth being deliberate about. The obvious alternative — a second `<audio>` element per stem — has two independent decoders with independent clocks, and they drift; that is the classic "the music is 80 ms late" bug and it is miserable to chase. One `AudioContext` gives sample-accurate scheduling against a single clock, and the speech element's own `currentTime` only has to be read when playback *starts* or *seeks*, not continuously.

The element is same-origin (the relative-URL rule in CLAUDE.md guarantees it), so `MediaElementAudioSourceNode` is allowed.

Because the element's audio then flows through the graph, `element.volume` and the word-mute `element.muted` apply to the speech only. The music needs its own `GainNode` mirroring `volume`, and must *not* follow `muted` (a word mute silences a word, not the bed over it).

### What the browser is responsible for

Only *when* each stem starts and stops:

- **play** → for each stem overlapping the playhead, start it at the right offset into its buffer
- **pause / seeking / ended** → stop every running stem
- **seeked** → restart whatever now overlaps the playhead
- **timeupdate** → start stems the playhead has just entered, stop ones it has left
- **ratechange** → `playbackRate` on the running sources
- **volumechange** → the music `GainNode`

Levels, fades, loops and the duck envelope are already baked into the stem by FFmpeg. The browser never computes a gain from `gain_db`.

### Where it leaves the preview

A cue edit renders one short stem (~1 s) and pushes new stem URLs. The speech proxy is untouched, so nothing reloads. A cut edit re-renders the speech pass (~8 s) and the stems, because the duck envelope depends on where the speech now is.

---

## Phases

### Phase 1: render stems (backend only, nothing user-visible)

- [ ] `build_music_filter` takes `speech_label: str | None`; with `None` the final `amix` carries only the cue layers. Keep one code path — the export must keep using the same function
- [ ] `cluster_cues(plan, gap)` in `services/music.py`: contiguous groups of `ResolvedCue` spans → one `MusicPlan` per cluster, each with its own output offset
- [ ] `duck_envelope` gains a `start` offset so a stem's envelope covers its own window rather than always starting at output zero
- [ ] `render_stems(project, kept, speech_lufs, projects_dir)` in `renderer.py` → `[{path, start, duration}]`, written to `output/stems/`
- [ ] Stem cache and pruning, mirroring `_speech_fingerprint` / `_prune_speech_cache`: keyed on the cluster's resolved cues, the speech level and the duck spans
- [ ] Tests: clustering (adjacent, far apart, overlapping, intro + outro); an offset envelope dips in the right place; a rendered stem's real RMS shows the duck depth; a cue on a muted track or a deleted library track produces no stem

### Phase 2: serve stems and play them

- [ ] `render_preview` with cues returns `{url, stems: [{url, start}]}` and skips the mix pass; the served URL is the cached speech proxy
- [ ] `preview_ready` carries `stems`; `api/types.ts` and `api/client.ts` follow
- [ ] `components/VideoPreview/musicStems.ts` (pure): given stems, a playhead and a play state, which stems should be sounding and at what offset into each
- [ ] `useMusicStems.ts`: owns the `AudioContext`, the `MediaElementAudioSourceNode`, fetch-and-decode with a cache by URL, scheduling, and teardown on unmount
- [ ] `Editor.tsx` wires the hook to `proxyRef` and the stem list; the music no longer arrives inside the proxy file
- [ ] Tests: `musicStems.ts` to 100 %; the hook against a stubbed `AudioContext` in jsdom; backend tests that a preview with cues returns stems and leaves the speech proxy's URL unchanged across a cue edit

### Phase 3: make it feel right

- [ ] Mirror `volumechange` and `ratechange`; make sure a word mute does not silence the bed
- [ ] Scope the `UPDATING…` badge: a cue edit should not make the whole preview look stale
- [ ] Don't start playback with stems still decoding — either wait, or start and splice them in at the next boundary
- [ ] Drift guard: on `timeupdate`, if a running stem is more than ~50 ms from where the element says it should be, reschedule it
- [ ] Decide what `usesProxy` means for an audio-only project once music no longer needs a mix (see Open questions)

---

## Decisions

| Question | Decision |
|---|---|
| Browser-side mixing or backend-rendered stems? | **Stems.** The mix maths (gain relative to the voice, the duck envelope) stays in `services/music.py` and is rendered by FFmpeg, so the preview cannot drift from the export. The browser only decides when each stem starts |
| Two `<audio>` elements or one `AudioContext`? | **One `AudioContext`.** Independent media elements have independent clocks and drift audibly; `AudioBufferSourceNode`s scheduled against the element's context share one clock and are sample-accurate |
| One stem for the whole episode, or one per cue cluster? | **Per cluster.** A single stem spanning an intro and an outro would be as long as the episode, which is the thing this plan exists to avoid |
| Is there a limiter over the preview mix? | **No.** The limiter today runs on the speech + music sum, which no longer exists on the backend. Cue levels sit well under an un-normalised speech proxy, so clipping is unlikely, and the export's limiter is authoritative. Revisit if a loud stinger ever clips in the editor |
| Which file does the editor play? | The **cached speech proxy**, served straight from `output/speech_cache/`. It is already written via a temp file and `os.replace`, kept two deep and touched on a cache hit, so the file being played is not pruned out from under it |
| Does a cut edit still re-render the stems? | **Yes.** The duck envelope is built from where the speech lands in output time, so cutting a word changes it. Stems are cheap, so this is not worth optimising around |
| Does a word mute silence the music over it? | **No.** A mute removes a word; the bed under it keeps playing, which is what the export does |
| What happens in a browser without `AudioContext` or with decoding disabled? | **Fall back to the mix pass.** `_mix_preview_music` stays in the codebase and is used when the client reports it cannot schedule stems, so the editor is never silently missing its music |

## Open questions

- **Does an audio-only project still need a speech proxy at all?** Cues are stored in source time, and without music such a project plays its source files directly with skip ranges. Stems could in principle be scheduled against that player too, which would make music on a podcast need no render whatsoever — but the skip player jumps across cuts, and every jump would have to reschedule. Probably not worth it; decide in Phase 2.
- **Looping beds and buffer size.** A bed that loops over a 20-minute stretch is a 20-minute stem. Alternatives: render one loop and let WebAudio loop it (the fades and the duck envelope then have to be applied in the browser, which this plan is specifically avoiding), or cap a stem's length and chain several. Needs a number from a real project before choosing.
- **How close is close enough?** The 50 ms drift threshold in Phase 3 is a guess. Measure it in Electron before committing to it.
- **Video projects.** The video proxy's audio would also lose its music to stems. That is the same mechanism, but the video re-encode dominates anyway, so the win is smaller — is it worth the extra path, or should video keep the mix pass?
- **Is 12 s actually the problem?** The reload-and-resume on every cue edit may annoy more than the wait. Worth confirming against real editing before spending Phase 2's budget.
