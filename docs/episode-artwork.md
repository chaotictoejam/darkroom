# Episode artwork, audiograms and social exports: Plan

Status: **planned**, not started. Tracked in [ROADMAP.md](../ROADMAP.md).

Everything an episode needs on top of the audio: the audiogram video for YouTube,
the still artwork (cover, thumbnails, the card deck the full video runs through),
the vertical shorts, and the DarkRelay bundle that carries them. Today each of
those is a hand-run script in `chaotic-commits-podcast/scripts/`, with colours,
positions and episode text in the code.

This is the umbrella plan. The audiogram render itself keeps its own doc,
[audiograms.md](audiograms.md); the bundle keeps
[publishing-darkrelay.md](publishing-darkrelay.md). What is new here is the thing
all of them need: **one layout engine**, and a path for people who just want to
upload a picture.

---

## Goals

- **Upload-a-picture always works.** A cover image (or nothing at all, a solid
  colour) is enough to get an audiogram, a thumbnail and a bundle. The layout
  engine is the step up, never the toll gate.
- **One layout engine, four outputs.** The same template renders a PNG still, a
  deck of stills, a full-episode audiogram and a vertical short.
- **Templates per show**, saved once outside any project, so every episode of a
  show looks like the show. Per-episode text fills in from fields.
- **Chaotic Commits ships as a template** — the duotone stat card, the stencil
  band thumbnail, the terminal-green bars, the type pair — as the worked example
  and as proof the engine is expressive enough to replace the scripts.
- **Local, including fonts.** Nothing is fetched at render time.
- **Memory-flat renders** on hour-long episodes, which the scripts already
  achieve and which naive FFmpeg graphs do not.

## Non-goals

- A general motion-graphics editor: keyframes, scene transitions, video
  backgrounds, stock asset libraries.
- Recreating genuinely bespoke art (E33's two-panel meme, cut-out photos). Those
  stay hand-made and get **uploaded** as an image layer or as the whole frame.
- Publishing to YouTube or social platforms.
- Copyediting transcripts outside the editor.

---

## The layout engine

`backend/darkroom/services/artwork.py`. A **layout** is an ordered list of layers
with fractional positions; it renders two ways from one definition:

- **To a PNG** with PIL, for stills (thumbnail, cover, deck cards) and for the
  static part of a video frame.
- **To an FFmpeg filter-graph fragment**, for the layers that have to move: bars,
  captions, progress.

Static layers are drawn **once** into a PNG and then repeated, which is why the
split falls there and not somewhere tidier.

### Layer kinds

| Layer | Properties | Renders as |
|---|---|---|
| **Background** | uploaded image (cover art), solid colour, two-colour duotone gradient, optional star/grain field, darken-band at an edge | PIL |
| **Image** | any uploaded image (logo, cut-out, guest photo); fit, opacity, corner radius | PIL |
| **Text** | text with `{variables}`; font, size, weight, colour, alignment, line spacing; background box; wrap and shrink-to-fit | PIL |
| **Rule** | a line or filled box — the accent hairline under a kicker, a footer divider | PIL |
| **Bars** | frequency bars from the audio: colour, count, gap, opacity, frequency range, sensitivity | FFmpeg |
| **Captions** | transcript words, karaoke or block, reusing the editor's existing subtitle styles | FFmpeg (ASS) |
| **Progress** | elapsed bar or time | FFmpeg |

Positions are **fractions of the frame plus an anchor**, so one layout survives
720p ↔ 1080p. Each template keeps a **separate layout per aspect ratio** (16:9,
1:1, 9:16, 4:5): a vertical card is a re-stack, not a squash.

### Where the preview comes from

The canvas in the editor shows a **server-rendered PNG of the static layers**,
with draggable boxes over it; the browser does not re-draw text. PIL is the only
renderer that knows the fonts, and shrink-to-fit depends on real font metrics —
a second renderer in the browser would drift from the output, which is exactly
the bug the scripts avoid by measuring before they draw. Bars animate in the
browser from an `AnalyserNode` over the box, since their look does not depend on
type. The cost is a round trip per drag-release; the PNG is small and the render
is a few tens of milliseconds.

### Templates and fields

```
~/.darkroom/templates/<id>/template.json   # layouts per aspect ratio
~/.darkroom/templates/<id>/assets/         # images the template itself owns
```

User-level, like the music library (`DARKROOM_TEMPLATE_DIR` to move it), so a
template is made once and used by every episode. A project stores which template
it uses, its own field values, its own uploaded images, and per-episode
`overrides` keyed by layer id — so nudging the bars clear of this episode's cover
does not touch the template.

Variables: `{title}`, `{episode}`, `{date}`, `{duration}`, `{speakers}`, plus
**custom fields** per show (`hash`, `parent_hash`, `kicker`, `headline`). A
missing field is an error before the render, not a literal `{hash}` in the frame.
`{parent_hash}` comes from the show's previous episode, which is what the script
scrapes out of the neighbouring `notes.md` today.

### Fonts

Resolved in order: fonts bundled with Darkroom, then fonts installed on the
machine (`fc-list` on Linux, OS folders elsewhere). Bundled set covers the house
pair the templates need plus a neutral sans. Nothing from Google Fonts at
runtime; a template records the font it wants and says so plainly if it is
missing.

---

## The four outputs

### 1. Audiogram video — [audiograms.md](audiograms.md)

A still cover or a **card deck** (the background changes as the episode moves),
plus bars, text and optionally captions and progress. Full episode or a clip.
Audio comes from the same path as the MP3 export, so the audiogram is the edit.

### 2. Stills: cover, thumbnails, deck cards

The same template rendered to PNG. Thumbnails are a layout at 16:9 with the
episode's fields; a deck is a layout rendered once per entry in a list of
`{time, fields}`, where the times can come from chapters. Written to
`output/artwork/`.

### 3. Audio-only shorts

A vertical layout + bars + progress + karaoke captions + handles and fades: the
same clip windows the video shorts already use (`edl.clips`, which Analyse
already produces). This is what makes an audio podcast postable, and it is the
most hand-work per episode today.

### 4. Bundle and publish — [publishing-darkrelay.md](publishing-darkrelay.md)

The bundle already carries audio, transcripts, chapters, cover and video. The
hand-work left is `thumbnail.png`, the show open concatenated in front of the
video, and the YouTube transcript shifted by the open's length.

---

## What of the scripts carries over

`chaotic-commits-podcast/scripts/`, honestly assessed. Most of the FFmpeg is
worth porting line for line; most of the Python *layout* becomes template data;
the episode-specific parts go away.

| Script / part | Verdict |
|---|---|
| `audiogram.sh` bars chain: `aresample=3500` → `showfreqs` → `crop` noise gate → `scale=neighbor` → `drawgrid` → `colorkey` | **Port as-is.** This is the bars layer. Hard-won: the resample is what makes every bar move, the crop is what stops the room floor lighting them all |
| `audiogram.sh` bar pitch must divide the strip width | **Port as a constraint**, solved in Python when the box is resized, instead of the script's search loop |
| `audiogram.sh` `loop=-1:size=1,fps,trim` + `-t` + `-tune stillimage` | **Port.** The comment explaining why `-loop 1 -i cover` OOMs at ~16 GB in two minutes goes into the code |
| `audiogram.sh` `systemd-run MemoryMax=2G` | **Drop**, replaced by a test that asserts peak RSS stays flat on a long file. A Linux-only backstop does not belong in the app |
| `audiogram.sh` `drawtext` via `textfile=` | **Port.** Titles have colons and apostrophes; filter-graph escaping is not worth it |
| `audiogram.sh` shrink-to-fit at 0.6 em per character | **Generalise**: measure with PIL instead of estimating |
| `audiogram.sh` `field()` scraping `notes.md`, parent-hash chaining by episode number | **Drop.** Becomes custom fields and a previous-episode variable |
| `audiogram_cards.sh` two-pass: silent slideshow, then bars over a real timed stream | **Port, and make it the default** whenever the background changes over time. Its own header says why: a still racing an audio stream is what forces the loop/trim dance |
| `audiogram_cards.sh` `NN-SSSSS-slug.png` naming as the schedule | **Drop.** Card times live in the project (and can be taken from chapters) |
| `e34_wrapped.py` `duotone`, `starfield`, `darken_bottom`, `lighten` | **Port** as background kinds and colour helpers |
| `e34_wrapped.py` `fit`, `fit_lines`, `wrap` | **Port** as the text layer's wrap and shrink-to-fit — used by both renderers |
| `e34_wrapped.py` `card()`, `section_card()`, 41-card `deck()` | **Becomes template data**, not code: a stat-card layout, a section-card layout, and a list of field values per card |
| `e34_wrapped.py` `thumbs`, `e33_thumbnail.py` band / cardstack / receipt layouts | **Become template layouts.** The cut-out photos stay uploaded image layers |
| `e33_thumbnail.py` `_font()` candidate search | **Port** as the font resolver |
| `asr_words.py` | **Drop.** Darkroom already transcribes with word timestamps |
| `vtt_cues.py` `align()` (difflib, interpolate the holes) | **Port, but off the main path.** Darkroom keeps word times through transcript edits, so the aligner is only needed to import externally edited text or re-time a transcript whose words were lost — worth having for exactly the E34 situation, not run every episode |
| `vtt_cues.py` cue rules: 42-char lines, two balanced lines, 6 s max, hold short cues, no break before 26 chars, 0.7 s pause | **Fold into `publish.py::_cues`**, which today only breaks at 84 characters / 6 s with no line balancing. This is a real quality gap in shipped bundles and is worth doing on its own |
| `e34_shorts.py` karaoke ASS writing | **Reuse** `renderer.py::generate_ass`, which already has a karaoke style; add the "cue holds still, current word lights" variant if it differs |
| `e34_shorts.py` progress `drawbox` with `w='W*min(t/dur,1)'` | **Port** as the progress layer |
| `e34_shorts.py` `LEAD`/`TAIL` handles, in/out fades on both streams | **Port** as clip render options |
| `e34_shorts.py` `CLIPS` table | **Drop.** Clips come from the EDL |
| `e34_shorts.py` per-clip whisper cache | **Drop.** Word times are already in the project |
| `capture_open.py` (CDP capture of the HTML open) | **Out of scope.** The open stays a separately produced asset; Darkroom gains "prepend this video", nothing more |
| `e34_clean_transcript.py` | **Drop.** Episode-specific copyedits belong in the transcript editor |

The scripts stay in the podcast repo and stay the source of truth for a job until
the matching Darkroom feature lands and has rendered an episode.

---

## TODO

### Phase 1: Audiogram from an uploaded image
The replacement for `audiogram.sh`, and the smallest thing that is useful every week.

- [ ] `artwork` project field (`new_project()` **and** `_DEFAULTS`); `output/artwork/`
- [ ] Layout model and the engine's PNG path: background (image or solid), text, rule
- [ ] Bars layer as an FFmpeg fragment: the ported chain, pitch constraint, colour, opacity, frequency range, sensitivity
- [ ] Still-image video pipeline: static PNG, `loop`/`fps`/`trim`, `-t` cap, `-tune stillimage`, audio from the export mix path
- [ ] `audiogram` render target and job with progress, like the other renders
- [ ] Audiogram panel: upload an image (or pick a colour), drag the bars box and one text header on a server-rendered preview, colour, 16:9
- [ ] **Render 10 s preview** for the exact output
- [ ] Tests: filter graph from a layout, fraction→pixel, pitch constraint, duration matches the audio, peak memory flat on an hour of audio
- [ ] Render E34 and E25 through it and compare against `audiogram.sh` output

### Phase 2: Templates, the full layer set, and stills
- [ ] Template storage (`~/.darkroom/templates`, `DARKROOM_TEMPLATE_DIR`), create/duplicate/delete, export and import as a folder
- [ ] Remaining layers: duotone and star/grain backgrounds, image layer, shrink-to-fit and wrap, box behind text
- [ ] Variables and per-project custom fields, with a missing-field check before render
- [ ] Bundled fonts + local font listing + "this template wants a font you do not have"
- [ ] Layers panel: order, show/hide, select; snapping to edges, centre and safe area
- [ ] Per-aspect layouts (16:9, 1:1, 9:16) and per-episode `overrides`
- [ ] **Stills export**: thumbnail and cover as PNG from a layout
- [ ] The Chaotic Commits template, built as data, matching the script output closely enough to retire `e33_thumbnail.py`'s branded layout
- [ ] Tests: variable substitution, shrink-to-fit against known metrics, overrides, template round-trip

### Phase 3: Card decks
- [ ] Deck model: a list of `{time, fields, overrides}` against one layout; times editable, or taken from chapters
- [ ] Deck stills export (what `e34_wrapped.py cards` does), named for review
- [ ] Two-pass render: slideshow pass, then bars/captions/progress over a timed stream; becomes the default for time-varying backgrounds
- [ ] Deck editor: a strip of cards along the timeline, add/remove/retime, reusing the chapter interactions
- [ ] Tests: schedule → concat list, last card runs to the end, a card at t=0 is required, deck render duration

### Phase 4: Audio-only shorts
- [ ] Vertical layouts for clips; clip windows shared with the video shorts (`edl.clips`)
- [ ] Captions layer: karaoke through `generate_ass`, words mapped through the EDL, the existing subtitle styles
- [ ] Progress layer; lead/tail handles; audio and video fades
- [ ] A short inherits the deck card that is on screen at its start, so a short and the frame it came from match
- [ ] Shorts panel: pick clips, pick a layout, render all
- [ ] Fix #47 for this path: word cuts and mutes must apply to clips
- [ ] Tests: caption times inside the clip, handles clamped at the episode edges, graph for a clip

### Phase 5: Bundle and publish gaps
- [ ] `thumbnail.png` in the bundle (DarkRelay already reads `thumbnail.*`; Darkroom only writes `cover.*`), from the artwork or an upload
- [ ] Prepend a show open to the video, and shift the YouTube transcript and chapters by its length — the bundle keeps audio times
- [ ] Audiogram as `video.mp4` for audio-only shows (Phase 3 of the publishing plan)
- [ ] Better cues in shipped transcripts: `vtt_cues.py`'s rules in `publish.py::_cues`, with the bundle criteria tests extended
- [ ] Import or re-time an externally edited transcript with the difflib aligner

### Phase 6: Show-level automation
- [ ] A template remembered per show (project `group`), so a new episode starts with the show's look
- [ ] One action: full-episode audiogram, thumbnail, deck stills and the picked shorts
- [ ] Previous-episode variables (`{parent_hash}`) from the show's other projects
- [ ] Optional: Claude suggests deck beats as part of Analyse (transcript text only, as today)

---

## Decisions

| Question | Decision |
|---|---|
| How is artwork authored? | **A layer template on a canvas, with uploading a finished image always available and always the default.** A show that just has cover art never opens the editor; a show with a look builds a template once |
| Does the Chaotic Commits look live in code? | **No — it ships as a template**, fonts included. If the engine cannot express it, the engine is wrong |
| Where does the canvas preview come from? | **Server-rendered PNG with draggable boxes over it.** PIL owns the fonts and the metrics; a browser text renderer would drift from the output. Bars animate client-side, where look does not depend on type |
| One pass or two for video? | **Two passes whenever the background changes over time**, as `audiogram_cards.sh` does. One pass stays only for a single still, where it is proven |
| Where do word times come from? | **Darkroom's own transcript.** The difflib aligner is for importing or repairing text, not the weekly path |
| Own plan or part of audiograms? | **Umbrella plan.** The audiogram render keeps [audiograms.md](audiograms.md); the bundle keeps [publishing-darkrelay.md](publishing-darkrelay.md); the layout engine, stills and shorts are here |
| What happens to the scripts? | They stay in the podcast repo and stay authoritative per job until Darkroom has rendered a real episode that way |

## Open questions

- **Bundled fonts:** the house pair is JetBrains Mono, Big Shoulders Stencil
  Display and Anton, all open-licence. Ship them (tens of MB, and templates then
  render identically everywhere) or require them installed and warn?
- **Preview latency:** is a round trip per drag-release acceptable, or does the
  canvas need a cheap client-side approximation for the drag with the PNG
  re-rendered on release?
- **Bespoke episodes:** E33's thumbnail is a cut-out photo and a meme crop. Is
  "upload the finished frame, or upload an image into a template slot" enough, or
  is an image-cropping step needed in Darkroom?
- **Randomness:** `duotone` and `starfield` take a seed, and the deck uses a
  different one per card. Expose the seed as a field, or re-roll with a button?
- **Deck times vs chapters:** 41 cards against 6 chapters — are decks always
  their own thing, or should chapters be able to drive a coarse deck?
- **Non-desktop builds:** templates are user-level, but a browser-only install has
  no `~/.darkroom` to speak of beyond the server's own. Same answer as the music
  library?
