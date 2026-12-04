"""
renderer.py — FFmpeg rendering logic
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import music as music_service


# ---------------------------------------------------------------------------
# FFmpeg availability
# ---------------------------------------------------------------------------

def check_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def get_video_info(file_path: str) -> dict:
    """Return duration, width, height, fps via ffprobe."""
    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-show_streams", "-show_format",
        file_path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    data = json.loads(result.stdout)
    duration = float(data["format"].get("duration", 0))
    width, height, fps = 1920, 1080, 30.0
    for stream in data.get("streams", []):
        if stream.get("codec_type") == "video":
            width = int(stream.get("width", 1920))
            height = int(stream.get("height", 1080))
            # r_frame_rate is the codec fps (e.g. "60000/1001"); avg_frame_rate
            # is the container-level average.  Use avg first, fall back to r.
            for key in ("avg_frame_rate", "r_frame_rate"):
                raw = stream.get(key, "")
                if raw and raw != "0/0":
                    try:
                        num, den = raw.split("/")
                        fps = float(num) / float(den)
                        break
                    except (ValueError, ZeroDivisionError):
                        pass
            break
    return {"duration": duration, "width": width, "height": height, "fps": fps}


# ---------------------------------------------------------------------------
# Smart crop — face/body detection via OpenCV, center-crop fallback
# ---------------------------------------------------------------------------

# Module-level cache: video_path → (cx_ratio, cy_ratio)
# Ratios are 0.0–1.0 relative to original frame dimensions, so they survive
# any downstream scale operation.
_face_center_cache: dict[str, tuple[float, float]] = {}


def _detect_face_center_ratio(video_path: str) -> tuple[float, float]:
    """
    Sample 3 frames from video_path, run face + upper-body detection via OpenCV,
    and return (cx_ratio, cy_ratio) — face centre as a fraction of frame size.

    Falls back to (0.5, 0.5) — dead centre — if OpenCV is unavailable or no
    face/body is found.
    """
    if video_path in _face_center_cache:
        return _face_center_cache[video_path]

    default = (0.5, 0.5)

    try:
        import cv2
    except ImportError:
        _face_center_cache[video_path] = default
        return default

    info = get_video_info(video_path)
    duration = info["duration"]
    if duration <= 0:
        _face_center_cache[video_path] = default
        return default

    face_cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
    )
    body_cascade = cv2.CascadeClassifier(
        cv2.data.haarcascades + "haarcascade_upperbody.xml"
    )

    sample_times = [duration * 0.2, duration * 0.5, duration * 0.8]
    centers = []

    for t in sample_times:
        tmp = tempfile.mktemp(suffix=".jpg")
        try:
            cmd = [
                "ffmpeg", "-y", "-ss", str(t), "-i", video_path,
                "-frames:v", "1", "-q:v", "3", tmp,
            ]
            r = subprocess.run(cmd, capture_output=True, timeout=20)
            if r.returncode != 0:
                continue

            img = cv2.imread(tmp)
            if img is None:
                continue

            h_img, w_img = img.shape[:2]
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

            # Face detection
            faces = face_cascade.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=5, minSize=(30, 30)
            )
            if len(faces):
                x, y, w, bh = max(faces, key=lambda f: f[2] * f[3])
                centers.append(((x + w / 2) / w_img, (y + bh / 2) / h_img))
                continue

            # Upper-body fallback
            bodies = body_cascade.detectMultiScale(
                gray, scaleFactor=1.1, minNeighbors=3, minSize=(50, 50)
            )
            if len(bodies):
                x, y, w, bh = max(bodies, key=lambda f: f[2] * f[3])
                centers.append(((x + w / 2) / w_img, (y + bh / 2) / h_img))

        except Exception:
            pass
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    if not centers:
        _face_center_cache[video_path] = default
        return default

    cx = sum(c[0] for c in centers) / len(centers)
    cy = sum(c[1] for c in centers) / len(centers)
    result = (cx, cy)
    _face_center_cache[video_path] = result
    return result


def _smart_crop_filter(video_path: str, target_w: int, target_h: int, zoom: float = 1.0) -> str:
    """
    Return an FFmpeg filter fragment (no input/output labels) that scales the
    video to fill target_w×target_h and crops it centred on the detected face.

    zoom > 1.0 scales to a larger canvas first so the final crop captures a
    smaller region of the original — effectively zooming in on the face.
    zoom=2.0 means only 50% of the source area is visible after cropping.

    Example output:
        scale=2276:1280,crop=1080:640:598:320
    """
    info = get_video_info(video_path)
    orig_w, orig_h = info["width"], info["height"]

    # Scale so the smaller dimension fills zoom × tile (larger canvas = tighter crop)
    scale = max(target_w * zoom / orig_w, target_h * zoom / orig_h)
    scaled_w = int(orig_w * scale)
    scaled_h = int(orig_h * scale)

    cx_ratio, cy_ratio = _detect_face_center_ratio(video_path)

    # Map face centre to scaled-space pixel coords
    cx_px = cx_ratio * scaled_w
    cy_px = cy_ratio * scaled_h

    # Top-left of crop window, clamped so the window stays inside the frame
    crop_x = int(max(0, min(scaled_w - target_w, cx_px - target_w / 2)))
    crop_y = int(max(0, min(scaled_h - target_h, cy_px - target_h / 2)))

    return f"scale={scaled_w}:{scaled_h},crop={target_w}:{target_h}:{crop_x}:{crop_y},setsar=1"


# ---------------------------------------------------------------------------
# Core render dispatch
# ---------------------------------------------------------------------------

def render_project(project: dict, targets: list[str], projects_dir: Path,
                   camera_layout: str = "edl", cam_order: list = None) -> dict:
    """Render a project to the requested targets. Returns {target: result_dict}."""
    project_dir = Path(projects_dir) / project["id"]
    output_dir = project_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    edl = project.get("edl")

    # Build speakers dict, respecting user-specified camera order for split layouts
    all_speakers = {s["id"]: s for s in project["speakers"]}
    if camera_layout == "split" and cam_order:
        speakers_dict = {cid: all_speakers[cid] for cid in cam_order if cid in all_speakers}
    else:
        speakers_dict = all_speakers

    # Manual word cuts and mutes from the editor apply to every full-length target,
    # so the render matches the preview.
    word_cuts = project.get("word_cuts") or []
    word_mutes = project.get("word_mutes") or []

    # No EDL (manual-only editing) — treat the whole file as one kept segment.
    if edl and edl.get("segments"):
        edl_segments = edl["segments"]
    else:
        first = list(speakers_dict.values())[0]
        info = get_video_info(first["file_path"])
        first_cam = list(speakers_dict.keys())[0]
        edl_segments = [{"start": 0.0, "end": info["duration"],
                         "camera": first_cam, "keep": True}]
        edl = {"segments": edl_segments, "clips": []}

    kept = _apply_word_cuts([s for s in edl_segments if s.get("keep", True)], word_cuts)

    # Music and sound cues, resolved against the edit they are mixed into. Shorts
    # and clips are left out, like word cuts are.
    plan = music_service.plan_music(project, [(s["start"], s["end"]) for s in kept])

    results = {}

    for target in targets:
        try:
            if target == "fullEdit":
                out = str(output_dir / "fullEdit.mp4")
                if camera_layout == "split":
                    input_args, filter_complex = _build_splitscreen_filter_landscape(
                        speakers_dict, kept, word_mutes
                    )
                    _encode_normalized(["ffmpeg", "-y", *input_args, "-filter_complex", filter_complex],
                                       _VIDEO_CODEC, _AAC, out, music=plan)
                else:
                    _render_fulledit(kept, speakers_dict, out, word_mutes, music=plan)
                results["fullEdit"] = {
                    "status": "done",
                    "url": f"/projects/{project['id']}/files/output/fullEdit.mp4",
                    "filename": "fullEdit.mp4",
                }

            elif target in _AUDIO_CODECS:
                filename = f"fullEdit.{target}"
                _render_audio(edl_segments, speakers_dict, word_cuts, word_mutes,
                              str(output_dir / filename), target, music=plan)
                results[target] = {
                    "status": "done",
                    "url": f"/projects/{project['id']}/files/output/{filename}",
                    "filename": filename,
                }

            elif target == "vertical":
                out = str(output_dir / "vertical.mp4")
                _render_vertical(kept, speakers_dict, out, word_mutes, music=plan)
                results["vertical"] = {
                    "status": "done",
                    "url": f"/projects/{project['id']}/files/output/vertical.mp4",
                    "filename": "vertical.mp4",
                }

            elif target == "short":
                clips = edl.get("clips", [])
                if not clips:
                    results["short"] = {"status": "error", "error": "No clips in EDL"}
                    continue
                clip = clips[0]
                out = str(output_dir / "short.mp4")
                _render_clip(clip, edl["segments"], speakers_dict, out, vertical=True)
                results["short"] = {
                    "status": "done",
                    "url": f"/projects/{project['id']}/files/output/short.mp4",
                    "filename": "short.mp4",
                }

        except subprocess.CalledProcessError as exc:
            results[target] = {"status": "error", "error": exc.stderr or str(exc)}
        except Exception as exc:
            results[target] = {"status": "error", "error": str(exc)}

    return results


# ---------------------------------------------------------------------------
# Render helpers
# ---------------------------------------------------------------------------

def _build_concat_filter(kept_segments: list[dict], speakers_dict: dict, vertical: bool = False,
                         word_mutes: list[dict] | None = None):
    """
    Return (input_args, filter_complex, n_segments) for an ffmpeg concat.

    Video: switches per EDL segment camera assignment.
    Audio: ALL cameras' mics are mixed for every segment, so every speaker
           is always audible regardless of which camera is shown. Word mutes
           silence the mix over their ranges.
    """
    # ALL cameras in project — inputs and audio sources
    all_cams: list[str] = list(speakers_dict.keys())
    n_all = len(all_cams)
    if not all_cams:
        raise ValueError("No cameras in speakers_dict")

    # Cameras that appear in segments — needed for video switching
    seg_cams: list[str] = []
    for seg in kept_segments:
        cam = seg.get("camera")
        if cam in speakers_dict and cam not in seg_cams:
            seg_cams.append(cam)
    if not seg_cams:
        raise ValueError("No valid camera assignments found in kept segments")

    fallback_cam = seg_cams[0]
    cam_to_idx_in_all = {cam: i for i, cam in enumerate(all_cams)}

    # Detect source fps once (use first camera in seg_cams) to force CFR output.
    _first_fp = speakers_dict[seg_cams[0]]["file_path"]
    source_fps = get_video_info(_first_fp).get("fps", 30.0)
    # Round to nearest common fps to avoid awkward fractions.
    if source_fps > 55:
        out_fps = 60
    elif source_fps > 27:
        out_fps = 30
    else:
        out_fps = 25

    # Pre-compute crop for cameras that appear in segments (video only)
    crop_cache: dict[str, str] = {}
    for cam in seg_cams:
        fp = speakers_dict[cam]["file_path"]
        crop_cache[cam] = _smart_crop_filter(fp, 1080 if vertical else 1920,
                                              1920 if vertical else 1080)

    # Seek directly to each segment. FFmpeg's default -accurate_seek decodes
    # from the keyframe to the exact position internally, so the first output
    # frame is clean without a manual pre-roll.
    input_args: list[str] = []
    for seg in kept_segments:
        s, e = seg["start"], seg["end"]
        for cam in all_cams:
            input_args.extend(["-ss", str(s), "-to", str(e), "-i",
                                speakers_dict[cam]["file_path"]])

    filter_parts: list[str] = []
    stream_labels: list[str] = []

    for i, seg in enumerate(kept_segments):
        cam = seg.get("camera")
        if cam not in speakers_dict:
            cam = fallback_cam

        s, e = seg["start"], seg["end"]
        base = i * n_all
        cam_v_idx = base + cam_to_idx_in_all[cam]

        filter_parts.append(
            f"[{cam_v_idx}:v]fps={out_fps},"
            f"setpts=PTS-STARTPTS,{crop_cache[cam]}[v{i}]"
        )

        mute = _mute_filter(word_mutes, s, e)
        if n_all == 1:
            filter_parts.append(
                f"[{base}:a]asetpts=PTS-STARTPTS{mute}[a{i}]"
            )
        else:
            for k in range(n_all):
                filter_parts.append(
                    f"[{base + k}:a]asetpts=PTS-STARTPTS[am{i}_{k}]"
                )
            amix_in = "".join(f"[am{i}_{k}]" for k in range(n_all))
            filter_parts.append(
                f"{amix_in}amix=inputs={n_all}:normalize=0:dropout_transition=0{mute}[a{i}]"
            )

        stream_labels.extend([f"[v{i}]", f"[a{i}]"])

    n = len(kept_segments)
    concat_str = "".join(stream_labels) + f"concat=n={n}:v=1:a=1[outv][outa]"
    filter_complex = ";".join(filter_parts) + ";" + concat_str

    return input_args, filter_complex, n


def _build_splitscreen_filter_landscape(speakers_dict: dict, segments: list[dict],
                                        word_mutes: list[dict] | None = None):
    """
    Build a 16:9 split-screen filter showing all cameras side-by-side for the
    full duration of all kept segments (EDL cuts still applied to timing, but all
    cams visible simultaneously).

    Layout for 1920×1080:
      2 cams → side by side, each 960×1080
      3 cams → three columns,  each 640×1080
      4 cams → 2×2 grid,       each 960×540
    """
    cam_ids = list(speakers_dict.keys())
    n_cams = len(cam_ids)
    if n_cams == 0:
        raise ValueError("No cameras in project")

    kept = [s for s in segments if s.get("keep", True)]
    if not kept:
        raise ValueError("No kept segments to render")

    # Tile dimensions (total canvas 1920×1080)
    if n_cams == 1:
        per_w, per_h = 1920, 1080
    elif n_cams == 2:
        per_w, per_h = 960, 1080
    elif n_cams == 3:
        per_w, per_h = 640, 1080
    else:  # 4
        per_w, per_h = 960, 540

    filter_parts = []
    concat_v_labels = []
    concat_a_labels = []

    # Pre-compute smart crop per camera (runs face detection once per cam)
    tile_zoom = {1: 1.0, 2: 2.0, 3: 2.0, 4: 1.5}.get(n_cams, 1.5)
    cam_crop = {
        cam_id: _smart_crop_filter(speakers_dict[cam_id]["file_path"], per_w, per_h, zoom=tile_zoom)
        for cam_id in cam_ids
    }

    # Rebuild input_args per-segment so each segment gets its own dedicated inputs
    input_args = []
    for si, seg in enumerate(kept):
        cs, ce = seg["start"], seg["end"]
        for cam_id in cam_ids:
            input_args.extend(["-ss", str(cs), "-to", str(ce), "-i", speakers_dict[cam_id]["file_path"]])

    for si, seg in enumerate(kept):
        cs, ce = seg["start"], seg["end"]
        base = si * n_cams

        for ki, cam_id in enumerate(cam_ids):
            filter_parts.append(
                f"[{base + ki}:v]setpts=PTS-STARTPTS,"
                f"{cam_crop[cam_id]}[sv{si}_{ki}]"
            )

        tile_labels = "".join(f"[sv{si}_{ki}]" for ki in range(n_cams))
        if n_cams == 1:
            filter_parts.append(f"[sv{si}_0]copy[sv{si}]")
        elif n_cams == 2:
            filter_parts.append(f"{tile_labels}hstack=inputs=2[sv{si}]")
        elif n_cams == 3:
            filter_parts.append(f"{tile_labels}hstack=inputs=3[sv{si}]")
        else:
            filter_parts.append(
                f"{tile_labels}xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0[sv{si}]"
            )

        # Mix audio from all cams
        for ki in range(n_cams):
            filter_parts.append(
                f"[{base + ki}:a]asetpts=PTS-STARTPTS[sa{si}_{ki}]"
            )
        amix_in = "".join(f"[sa{si}_{ki}]" for ki in range(n_cams))
        mute = _mute_filter(word_mutes, cs, ce)
        filter_parts.append(f"{amix_in}amix=inputs={n_cams}:normalize=0:dropout_transition=0{mute}[sa{si}]")

        concat_v_labels.append(f"[sv{si}]")
        concat_a_labels.append(f"[sa{si}]")

    n = len(kept)
    all_labels = "".join(concat_v_labels[i] + concat_a_labels[i] for i in range(n))
    filter_parts.append(f"{all_labels}concat=n={n}:v=1:a=1[outv][outa]")

    return input_args, ";".join(filter_parts)


def _build_splitscreen_filter(clips: list[dict], speakers_dict: dict):
    """
    Build an FFmpeg filter that shows ALL cameras simultaneously, stacked/tiled
    for each clip window, then concatenates the clips.

    Layout for 9:16 (1080×1920):
      1 cam  → 1080×1920 full
      2 cams → stacked vertically, each 1080×960
      3 cams → stacked vertically, each 1080×640
      4 cams → 2×2 grid, each 540×960
    """
    cam_ids = list(speakers_dict.keys())
    n_cams = len(cam_ids)
    if n_cams == 0:
        raise ValueError("No cameras in project")

    # Per-cam tile dimensions
    if n_cams == 1:
        per_w, per_h = 1080, 1920
    elif n_cams == 2:
        per_w, per_h = 1080, 960
    elif n_cams == 3:
        per_w, per_h = 1080, 640
    else:  # 4+
        per_w, per_h = 540, 960

    filter_parts = []
    concat_v_labels = []
    concat_a_labels = []

    # Detect source fps for CFR conversion (same logic as _build_concat_filter).
    _first_fp = speakers_dict[cam_ids[0]]["file_path"]
    _src_fps = get_video_info(_first_fp).get("fps", 30.0)
    if _src_fps > 55:
        out_fps = 60
    elif _src_fps > 27:
        out_fps = 30
    else:
        out_fps = 25

    # Pre-compute smart crop per camera once
    tile_zoom = {1: 1.0, 2: 1.5, 3: 2.0, 4: 1.5}.get(n_cams, 1.5)
    cam_crop = {
        cam_id: _smart_crop_filter(speakers_dict[cam_id]["file_path"], per_w, per_h, zoom=tile_zoom)
        for cam_id in cam_ids
    }

    input_args = []
    for ci, clip in enumerate(clips):
        cs, ce = clip["start"], clip["end"]
        for cam_id in cam_ids:
            input_args.extend(["-ss", str(cs), "-to", str(ce), "-i",
                                speakers_dict[cam_id]["file_path"]])

    for ci, clip in enumerate(clips):
        cs, ce = clip["start"], clip["end"]
        # Input index base for this clip
        base = ci * n_cams

        for ki, cam_id in enumerate(cam_ids):
            filter_parts.append(
                f"[{base + ki}:v]fps={out_fps},"
                f"setpts=PTS-STARTPTS,{cam_crop[cam_id]}[cv{ci}_{ki}]"
            )

        # Stack tiles
        tile_labels = "".join(f"[cv{ci}_{ki}]" for ki in range(n_cams))
        if n_cams == 1:
            filter_parts.append(f"[cv{ci}_0]copy[cv{ci}]")
        elif n_cams <= 3:
            filter_parts.append(f"{tile_labels}vstack=inputs={n_cams}[cv{ci}]")
        else:
            filter_parts.append(
                f"{tile_labels}xstack=inputs=4:layout=0_0|w0_0|0_h0|w0_h0[cv{ci}]"
            )

        for ki in range(n_cams):
            filter_parts.append(
                f"[{base + ki}:a]asetpts=PTS-STARTPTS[ca{ci}_{ki}]"
            )
        amix_in = "".join(f"[ca{ci}_{ki}]" for ki in range(n_cams))
        filter_parts.append(f"{amix_in}amix=inputs={n_cams}:normalize=0:dropout_transition=0[ca{ci}]")

        concat_v_labels.append(f"[cv{ci}]")
        concat_a_labels.append(f"[ca{ci}]")

    n_clips = len(clips)
    all_labels = "".join(concat_v_labels[i] + concat_a_labels[i] for i in range(n_clips))
    filter_parts.append(f"{all_labels}concat=n={n_clips}:v=1:a=1[outv][outa]")

    return input_args, ";".join(filter_parts)


def _run_ffmpeg(cmd: list[str]) -> str:
    """Run FFmpeg, raising on failure. Returns its stderr, which is where the
    measuring filters (`ebur128`, `loudnorm`) print what they found."""
    import sys
    cmd_str = "\n=== FFmpeg CMD ===\n" + " ".join(cmd) + "\n=================\n"
    sys.stderr.write(cmd_str)
    sys.stderr.flush()
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        err_str = "\n=== FFmpeg STDERR ===\n" + result.stderr[-3000:] + "\n====================\n"
        sys.stderr.write(err_str)
        sys.stderr.flush()
        raise subprocess.CalledProcessError(result.returncode, cmd, result.stderr)
    return result.stderr


_VIDEO_CODEC = ["-c:v", "libx264", "-preset", "medium", "-crf", "23", "-bf", "0"]
_AAC = ["-c:a", "aac", "-b:a", "192k"]

# Exports are normalised to podcast loudness, with a limiter catching the
# odd peak the gain would push over the true-peak ceiling.
_TARGET_LUFS = -16.0
_PEAK_CEILING_DB = -1.5

# Bringing a quiet recording up to _TARGET_LUFS lifts its room noise by the
# same amount, so the export also gets background-noise cleanup: a high-pass
# for rumble and hum, and a gentle expander that turns pauses down by up to
# _PAUSE_REDUCTION_DB. The expander opens _GATE_MARGIN_DB above the measured
# noise floor, but never higher than _GATE_MAX_DB, so quiet speech stays put.
_HIGHPASS_HZ = 80
_PAUSE_REDUCTION_DB = 14.0
_GATE_MARGIN_DB = 10.0
_GATE_MAX_DB = -30.0


def _measure_loudness(audio_path: str) -> tuple[float, float] | None:
    """
    Integrated loudness of a file in LUFS and its noise floor in dBFS (the
    10th percentile of 100 ms RMS levels), or None if it's silent.
    """
    rms = ("aresample=48000,asetnsamples=n=4800,"
           "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
           "ametadata=print:key=lavfi.astats.Overall.RMS_level")
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", audio_path,
         "-af", f"{rms},loudnorm=print_format=json", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    # The JSON block is followed by ffmpeg's own summary lines
    stats, _ = json.JSONDecoder().raw_decode(result.stderr, result.stderr.rindex("{"))
    loudness = float(stats["input_i"])  # "-inf" for digital silence
    levels = sorted(
        float(line.rsplit("=", 1)[1])
        for line in result.stderr.splitlines()
        if "lavfi.astats.Overall.RMS_level=" in line and not line.endswith("inf")
    )
    if loudness <= -70 or not levels:
        return None
    return loudness, levels[len(levels) // 10]


def _cleanup_filter(gain: float, noise_floor: float) -> str:
    """High-pass plus pause expander for a mix whose noise sits at
    `noise_floor` dBFS before `gain` dB is applied."""
    threshold_db = min(noise_floor + gain + _GATE_MARGIN_DB, _GATE_MAX_DB)
    return (f"highpass=f={_HIGHPASS_HZ},"
            f"agate=threshold={10 ** (threshold_db / 20):.5f}:ratio=2"
            f":range={10 ** (-_PAUSE_REDUCTION_DB / 20):.4f}:attack=5:release=250")


def _encode_normalized(head: list[str], video_codec: list[str], audio_codec: list[str],
                       output_path: str, music: "music_service.MusicPlan | None" = None) -> None:
    """
    Run `head` (ffmpeg, its inputs and a -filter_complex producing [outa], and
    [outv] when `video_codec` is given) and write `output_path` with the audio
    brought to _TARGET_LUFS by one constant gain, then cleaned up (see
    _cleanup_filter).

    A single-pass loudnorm normalises dynamically: it rides the gain up in
    every pause, so background hiss ends up far louder than in the editor.
    Instead the mix goes to a lossless temp file, is measured, and is then
    gained linearly while the already-encoded video is copied through.

    Music and sound cues are mixed into that second pass, once the speech is at
    _TARGET_LUFS: cue levels are relative to the voice, so they need a speech
    level that is known rather than measured along with the music. The limiter
    stays last, so a loud stinger still can't push the mix over the ceiling.
    """
    with tempfile.TemporaryDirectory(dir=Path(output_path).parent) as tmp:
        # Float Wave64: no clipping of a hot mix, no 4 GB WAV limit
        mix = os.path.join(tmp, "mix.w64")
        video = os.path.join(tmp, "video.mp4") if video_codec else None
        cmd = list(head)
        if video:
            cmd += ["-map", "[outv]", *video_codec, "-an", video]
        cmd += ["-map", "[outa]", "-c:a", "pcm_f32le", mix]
        _run_ffmpeg(cmd)

        filters = []
        measured = _measure_loudness(mix)
        if measured:
            loudness, noise_floor = measured
            gain = _TARGET_LUFS - loudness
            filters += [f"volume={gain:.2f}dB", _cleanup_filter(gain, noise_floor)]
        limit = 10 ** (_PEAK_CEILING_DB / 20)
        limiter = f"alimiter=limit={limit:.4f}:level=0"

        cmd = ["ffmpeg", "-y"]
        inputs = ["-i", video, "-i", mix] if video else ["-i", mix]
        speech_index = 1 if video else 0

        if music:
            speech = ",".join([*filters, music_service.STEREO])
            parts = [f"[{speech_index}:a]{speech}[speech]"]
            extra_inputs, music_parts, mixed = music_service.build_music_filter(
                music, "[speech]", speech_index + 1, _TARGET_LUFS, Path(tmp))
            parts += music_parts
            parts.append(f"{mixed}{limiter}[outa]")
            cmd += [*inputs, *extra_inputs, "-filter_complex", ";".join(parts)]
            if video:
                cmd += ["-map", "0:v", "-c:v", "copy"]
            cmd += ["-map", "[outa]"]
        else:
            cmd += inputs
            if video:
                cmd += ["-map", "0:v", "-map", "1:a", "-c:v", "copy"]
            cmd += ["-af", ",".join([*filters, limiter])]
        cmd += ["-ar", "48000", *audio_codec]
        if video:
            cmd += ["-movflags", "+faststart"]
        _run_ffmpeg([*cmd, output_path])


def _render_fulledit(segments: list[dict], speakers_dict: dict, output_path: str,
                     word_mutes: list[dict] | None = None,
                     music: "music_service.MusicPlan | None" = None) -> None:
    kept = [s for s in segments if s.get("keep", True)]
    if not kept:
        raise ValueError("No kept segments to render")

    input_args, filter_complex, _ = _build_concat_filter(kept, speakers_dict, vertical=False,
                                                         word_mutes=word_mutes)

    _encode_normalized(["ffmpeg", "-y", *input_args, "-filter_complex", filter_complex],
                       _VIDEO_CODEC, _AAC, output_path, music=music)


def _render_vertical(segments: list[dict], speakers_dict: dict, output_path: str,
                     word_mutes: list[dict] | None = None,
                     music: "music_service.MusicPlan | None" = None) -> None:
    kept = [s for s in segments if s.get("keep", True)]
    if not kept:
        raise ValueError("No kept segments to render")

    input_args, filter_complex, _ = _build_concat_filter(kept, speakers_dict, vertical=True,
                                                         word_mutes=word_mutes)

    _encode_normalized(["ffmpeg", "-y", *input_args, "-filter_complex", filter_complex],
                       _VIDEO_CODEC, _AAC, output_path, music=music)


_AUDIO_CODECS = {
    "mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    "wav": ["-c:a", "pcm_s16le"],
}


def _mute_filter(word_mutes: list[dict] | None, start: float, end: float) -> str:
    """
    A `,volume=0:enable=...` suffix silencing the word mutes inside [start, end],
    shifted to be relative to the clip's start; empty if none overlap.
    """
    ranges = [
        f"between(t,{max(m['start'], start) - start:.3f},{min(m['end'], end) - start:.3f})"
        for m in word_mutes or [] if m["end"] > start and m["start"] < end
    ]
    return f",volume=0:enable='{'+'.join(ranges)}'" if ranges else ""


def _build_audio_concat(kept: list[dict], speakers_dict: dict,
                        word_mutes: list[dict] | None) -> tuple[list[str], str]:
    """
    (input_args, filter_complex) for an audio-only concat of `kept`, producing
    [outa]: every speaker's track mixed for each segment, word mutes silenced.
    """
    cams = list(speakers_dict.keys())
    if not cams:
        raise ValueError("No audio tracks in project")
    n = len(cams)

    input_args: list[str] = []
    filter_parts: list[str] = []
    for i, seg in enumerate(kept):
        s, e = seg["start"], seg["end"]
        for cam in cams:
            input_args.extend(["-ss", str(s), "-to", str(e), "-i", speakers_dict[cam]["file_path"]])
        base = i * n
        for k in range(n):
            filter_parts.append(f"[{base + k}:a]asetpts=PTS-STARTPTS[am{i}_{k}]")
        labels = "".join(f"[am{i}_{k}]" for k in range(n))
        mix = f"amix=inputs={n}:normalize=0:dropout_transition=0" if n > 1 else "anull"
        mix += _mute_filter(word_mutes, s, e)
        filter_parts.append(f"{labels}{mix}[a{i}]")

    concat = "".join(f"[a{i}]" for i in range(len(kept))) + f"concat=n={len(kept)}:v=0:a=1[outa]"
    return input_args, ";".join([*filter_parts, concat])


def _render_audio(segments: list[dict], speakers_dict: dict, word_cuts: list[dict],
                  word_mutes: list[dict], output_path: str, fmt: str,
                  music: "music_service.MusicPlan | None" = None) -> None:
    """
    Audio-only export for podcast projects: every speaker's track is mixed for
    each kept segment, with word cuts removed and word mutes silenced, so the
    file matches what the editor plays back.
    """
    kept = _apply_word_cuts([s for s in segments if s["keep"]], word_cuts)
    if not kept:
        raise ValueError("No kept segments to render")
    input_args, filter_complex = _build_audio_concat(kept, speakers_dict, word_mutes)
    _encode_normalized(["ffmpeg", "-y", *input_args, "-filter_complex", filter_complex],
                       [], _AUDIO_CODECS[fmt], output_path, music=music)


# ---------------------------------------------------------------------------
# Subtitle generation (ASS format, Submagic/Instagram-style)
# ---------------------------------------------------------------------------

def _ass_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{int(s):02d}.{int((s % 1) * 100):02d}"


def _esc_ass(text: str) -> str:
    return text.replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def _hex_to_ass(hex_color: str, alpha: int = 0) -> str:
    """Convert #RRGGBB to ASS &HAABBGGRR& color string."""
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}&"


def _ass_header(accent: str = "#FFFF00", box_alpha: int = 0) -> str:
    """
    Build the ASS [Script Info] + [V4+ Styles] header dynamically so the accent
    colour is baked into the named styles used by each render mode.

    box_alpha — ASS alpha for the box fill (0=opaque, 255=fully transparent).

    Styles defined
    ──────────────
    plain   – white text, thick black outline (classic)
    box     – white text on accent-coloured background box
    neon    – accent-coloured text, thick black outline, bold
    active  – for karaoke: accent box behind the active word
    inactive– for karaoke: dimmed white text for non-active words
    """
    ac_text   = _hex_to_ass(accent, alpha=0)                          # always opaque (neon text)
    ac_fill   = _hex_to_ass(accent, alpha=box_alpha)                  # box fill, user-controlled alpha
    ac_shadow = _hex_to_ass(accent, alpha=min(box_alpha + 0x20, 0xFF)) # slightly more transparent shadow
    ac_dim    = _hex_to_ass(accent, alpha=0x99)                       # dim accent for inactive words

    # Format: Name, Font, Size, Primary, Secondary, Outline, Back, Bold, Italic,
    #         Underline, Strike, ScaleX, ScaleY, Spacing, Angle,
    #         BorderStyle, Outline, Shadow, Align, MarginL, MarginR, MarginV, Encoding
    styles = [
        # plain: white, black outline, BorderStyle=1
        f"Style: plain,Arial,82,&H00FFFFFF,&H000000FF,&H00000000,&HA0000000,"
        f"-1,0,0,0,100,100,2,0,1,5,2,2,60,60,180,1",

        # box: white text on accent-coloured box, BorderStyle=3
        f"Style: box,Arial,82,&H00FFFFFF,&H000000FF,{ac_fill},{ac_shadow},"
        f"-1,0,0,0,100,100,2,0,3,10,0,2,60,60,180,1",

        # neon: accent text, bold, thick black outline
        f"Style: neon,Arial,88,{ac_text},&H000000FF,&H00000000,&HA0000000,"
        f"-1,0,0,0,100,100,2,0,1,7,3,2,60,60,180,1",

        # active word in karaoke: black text on accent box
        f"Style: active,Arial,82,&H00000000,&H000000FF,{ac_fill},{ac_fill},"
        f"-1,0,0,0,100,100,2,0,3,10,0,2,60,60,180,1",

        # inactive words in karaoke: dimmed white, thin outline
        f"Style: inactive,Arial,82,&H80FFFFFF,&H000000FF,&H40000000,&HA0000000,"
        f"0,0,0,0,100,100,2,0,1,2,1,2,60,60,180,1",
    ]

    return (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1080\n"
        "PlayResY: 1920\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        + "\n".join(styles)
        + "\n\n[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )


def _clamp_chunks(all_words: list[dict], chunk_size: int = 4):
    """Split words into chunks and clamp each chunk's end to the next chunk's start."""
    chunks = [all_words[i:i + chunk_size] for i in range(0, len(all_words), chunk_size)]
    clamped = []
    for ci, chunk in enumerate(chunks):
        t_start = chunk[0]["start"]
        t_end = (
            min(chunk[-1]["end"], chunks[ci + 1][0]["start"] - 0.001)
            if ci + 1 < len(chunks)
            else chunk[-1]["end"]
        )
        if t_end <= t_start:
            t_end = t_start + 0.1
        clamped.append((chunk, t_start, t_end))
    return clamped


def _sub_position_tag(position: str, speakers_dict: dict | None = None) -> str:
    """
    Return an ASS override tag string that positions the subtitle line.

    position values
    ───────────────
    bottom  – \an2  near the bottom edge (default)
    top     – \an8  near the top edge
    auto    – uses face detection on the first camera: if the face sits in the
              bottom half of the frame, subs go to the top, and vice-versa.
              Falls back to bottom if detection fails.
    """
    if position == "top":
        return r"{\an8\pos(540,200)}"

    if position == "middle":
        return r"{\an5\pos(540,960)}"

    if position == "auto" and speakers_dict:
        # Sample the first camera in the dict
        first_cam = next(iter(speakers_dict.values()), None)
        if first_cam:
            _, cy = _detect_face_center_ratio(first_cam["file_path"])
            # Face in bottom 55% → put subs at top
            return r"{\an8\pos(540,200)}" if cy > 0.45 else r"{\an2\pos(540,1730)}"

    # default: bottom
    return r"{\an2\pos(540,1730)}"


def generate_ass(
    merged_transcript: list[dict],
    clips: list[dict],
    edl_segments: list[dict],
    style: str = "chunk",
    accent_color: str = "#FFFF00",
    sub_position: str = "bottom",
    speakers_dict: dict | None = None,
    box_alpha: int = 0,
    video_segments: list[dict] | None = None,
) -> str:
    """
    Generate ASS subtitle content for a short.

    Styles
    ──────
    word        – one word at a time, plain white
    chunk       – 4 words at a time, plain white
    box         – 4 words on a coloured background box
    box_word    – one word at a time on a coloured background box
    karaoke     – 4-word group; active word highlighted in accent box
    neon        – 4-word chunk in bold accent colour
    none        – no subtitles
    """
    if style == "none":
        return ""

    # ── Collect rendered source pieces ────────────────────────────────────────
    # If the caller provides the exact video segments (transcript-driven), use
    # those directly so subtitle timing matches the video cut-for-cut.
    # Otherwise fall back to EDL-based reconstruction.
    if video_segments is not None:
        rendered_pieces = [{"src_start": s["start"], "src_end": s["end"]} for s in video_segments]
    else:
        rendered_pieces = []
        for clip in clips:
            for seg in edl_segments:
                if not seg.get("keep", True):
                    continue
                s = max(seg["start"], clip["start"])
                e = min(seg["end"], clip["end"])
                if e > s:
                    rendered_pieces.append({"src_start": s, "src_end": e})

    if not rendered_pieces:
        return ""

    # ── Build word list with output-timeline timestamps ───────────────────────
    all_words = []
    output_offset = 0.0
    for piece in rendered_pieces:
        for seg in merged_transcript:
            for w in seg.get("words", []):
                ws, we = w["start"], w["end"]
                if we > piece["src_start"] and ws < piece["src_end"]:
                    cs = max(ws, piece["src_start"])
                    ce = min(we, piece["src_end"])
                    word_text = w["word"].strip()
                    if word_text:
                        all_words.append({
                            "word": word_text,
                            "start": (cs - piece["src_start"]) + output_offset,
                            "end":   (ce - piece["src_start"]) + output_offset,
                        })
        output_offset += piece["src_end"] - piece["src_start"]

    if not all_words:
        return ""

    # ── Fix timestamp overlaps ────────────────────────────────────────────────
    all_words.sort(key=lambda w: w["start"])
    for i in range(len(all_words) - 1):
        if all_words[i]["end"] > all_words[i + 1]["start"]:
            all_words[i]["end"] = all_words[i + 1]["start"] - 0.001
        if all_words[i]["end"] - all_words[i]["start"] < 0.05:
            all_words[i]["end"] = all_words[i]["start"] + 0.05

    # ── Build ASS events ──────────────────────────────────────────────────────
    events = []
    pos = _sub_position_tag(sub_position, speakers_dict)

    ac_ass = _hex_to_ass(accent_color, alpha=0)  # inline colour override

    if style == "word":
        for w in all_words:
            if w["end"] > w["start"]:
                events.append(
                    f"Dialogue: 0,{_ass_time(w['start'])},{_ass_time(w['end'])},"
                    f"plain,,0,0,0,,{pos}{_esc_ass(w['word'].upper())}"
                )

    elif style == "chunk":
        for chunk, t_start, t_end in _clamp_chunks(all_words):
            text = " ".join(w["word"].upper() for w in chunk)
            events.append(
                f"Dialogue: 0,{_ass_time(t_start)},{_ass_time(t_end)},"
                f"plain,,0,0,0,,{pos}{_esc_ass(text)}"
            )

    elif style == "box":
        for chunk, t_start, t_end in _clamp_chunks(all_words):
            text = " ".join(w["word"].upper() for w in chunk)
            events.append(
                f"Dialogue: 0,{_ass_time(t_start)},{_ass_time(t_end)},"
                f"box,,0,0,0,,{pos}{_esc_ass(text)}"
            )

    elif style == "box_word":
        for w in all_words:
            if w["end"] > w["start"]:
                events.append(
                    f"Dialogue: 0,{_ass_time(w['start'])},{_ass_time(w['end'])},"
                    f"box,,0,0,0,,{pos}{_esc_ass(w['word'].upper())}"
                )

    elif style == "karaoke":
        ac_inline = _hex_to_ass(accent_color, alpha=0)
        for chunk, _, group_end in _clamp_chunks(all_words):
            for j, active_w in enumerate(chunk):
                w_start = active_w["start"]
                w_end = chunk[j + 1]["start"] if j + 1 < len(chunk) else group_end
                if w_end <= w_start:
                    w_end = w_start + 0.05

                parts = []
                for k, w in enumerate(chunk):
                    word_up = _esc_ass(w["word"].upper())
                    if k == j:
                        # Active word: black text with thick accent outline ≈ box background.
                        # Single line avoids the overlap caused by two centered overlays.
                        parts.append(
                            f"{{\\1c&H00000000&\\3c{ac_inline}\\4c{ac_inline}\\bord8\\shad0}}"
                            f"{word_up}{{\\r}}"
                        )
                    else:
                        parts.append(word_up)
                events.append(
                    f"Dialogue: 0,{_ass_time(w_start)},{_ass_time(w_end)},"
                    f"inactive,,0,0,0,,{pos}{' '.join(parts)}"
                )

    elif style == "neon":
        for chunk, t_start, t_end in _clamp_chunks(all_words):
            text = " ".join(w["word"].upper() for w in chunk)
            events.append(
                f"Dialogue: 0,{_ass_time(t_start)},{_ass_time(t_end)},"
                f"neon,,0,0,0,,{pos}{_esc_ass(text)}"
            )

    return _ass_header(accent_color, box_alpha=box_alpha) + "\n".join(events) + "\n"


def _ffmpeg_escape_path(path: str) -> str:
    """Escape a file path for use inside an FFmpeg filter string."""
    p = path.replace("\\", "/")
    # Escape drive-letter colon: C:/... → C\:/...
    if len(p) >= 2 and p[1] == ":":
        p = p[0] + "\\:" + p[2:]
    return p


# ---------------------------------------------------------------------------
# Transcript-driven camera segment builder
# ---------------------------------------------------------------------------

def _transcript_camera_segments(
    clips: list[dict],
    edl_segments: list[dict],
    merged_transcript: list[dict],
    speakers_dict: dict,
) -> list[dict]:
    """
    Build fine-grained camera-switching segments from speaker assignments in the
    merged transcript, respecting EDL keep/cut decisions.

    Each transcript segment already knows which speaker (= camera) is active.
    We intersect those with the clip window and the EDL kept ranges to produce
    a list of {start, end, camera, keep} dicts ordered by time.

    Consecutive segments on the same camera are merged to avoid pointless cuts.
    Silences/gaps between transcript segments hold the last known camera.
    """
    kept_ranges = [(s["start"], s["end"]) for s in edl_segments if s.get("keep", True)]

    raw: list[dict] = []
    for clip in clips:
        cs, ce = clip["start"], clip["end"]
        for tseg in merged_transcript:
            s = max(tseg["start"], cs)
            e = min(tseg["end"], ce)
            if e <= s:
                continue
            speaker_id = tseg.get("speaker_id")
            if speaker_id not in speakers_dict:
                continue
            # Intersect with each EDL kept range
            for ks, ke in kept_ranges:
                ss = max(s, ks)
                ee = min(e, ke)
                if ee > ss:
                    raw.append({"start": ss, "end": ee, "camera": speaker_id, "keep": True})

    if not raw:
        return []

    raw.sort(key=lambda x: x["start"])

    # Resolve overlaps: if two segments overlap, the later one wins
    resolved: list[dict] = []
    for seg in raw:
        if resolved and seg["start"] < resolved[-1]["end"]:
            # Trim the previous segment to end where this one begins
            resolved[-1]["end"] = seg["start"]
            if resolved[-1]["end"] <= resolved[-1]["start"]:
                resolved.pop()
        resolved.append(dict(seg))

    # Merge consecutive same-camera segments (gap ≤ 0.5 s counts as same shot)
    merged: list[dict] = []
    for seg in resolved:
        if merged and merged[-1]["camera"] == seg["camera"] and seg["start"] - merged[-1]["end"] <= 0.5:
            merged[-1]["end"] = seg["end"]
        else:
            merged.append(dict(seg))

    # Drop segments shorter than 2 frames at 30 fps (≈ 67 ms).
    # The select filter can produce zero output frames for sub-frame slivers,
    # which causes FFmpeg's concat filter to fail.
    _MIN_SEG = 2 / 30.0
    return [s for s in merged if s["end"] - s["start"] >= _MIN_SEG]


# ---------------------------------------------------------------------------
# Custom short renderer (multi-clip + subtitle burn-in)
# ---------------------------------------------------------------------------

def render_short_custom(
    clips: list[dict],
    edl_segments: list[dict],
    speakers_dict: dict,
    subtitle_style: str,
    merged_transcript: list[dict],
    output_path: str,
    output_dir,
    camera_layout: str = "active",
    accent_color: str = "#FFFF00",
    sub_position: str = "auto",
    box_alpha: int = 0,
) -> None:
    """
    Render a short from one or more user-defined clip windows.

    clips          — [{start, end, label?}, ...]  (original-timeline timestamps)
    edl_segments   — full EDL segment list (kept + cut)
    subtitle_style — 'word'|'chunk'|'box'|'box_word'|'karaoke'|'neon'|'none'
    camera_layout  — 'active' (EDL-driven single cam) | 'all' (split-screen all cams)
    accent_color   — hex colour string e.g. '#FFFF00'
    """
    if camera_layout == "all":
        # Show all cameras simultaneously stacked/tiled — use full clip windows, no EDL cuts
        if not clips:
            raise ValueError("No clips provided for split-screen render.")
        input_args, filter_complex = _build_splitscreen_filter(clips, speakers_dict)
    else:
        # Use transcript speaker assignments to drive camera switching.
        # Falls back to EDL camera assignments if transcript yields nothing.
        all_clip_segs = _transcript_camera_segments(
            clips, edl_segments, merged_transcript, speakers_dict
        )
        if not all_clip_segs:
            # Fallback: EDL-based segments
            for clip in clips:
                for seg in edl_segments:
                    if not seg.get("keep", True):
                        continue
                    s = max(seg["start"], clip["start"])
                    e = min(seg["end"], clip["end"])
                    if e > s:
                        all_clip_segs.append({**seg, "start": s, "end": e})

        if not all_clip_segs:
            raise ValueError("No kept segments found within the specified clip range(s).")

        input_args, filter_complex, _ = _build_concat_filter(all_clip_segs, speakers_dict, vertical=True)

    # Subtitle burn-in
    if subtitle_style and subtitle_style != "none":
        ass_content = generate_ass(
            merged_transcript, clips, edl_segments,
            subtitle_style, accent_color,
            sub_position=sub_position,
            speakers_dict=speakers_dict,
            box_alpha=box_alpha,
            # For splitscreen, video is the full clip windows with no EDL cuts,
            # so pass clips directly so subtitle timestamps match the output timeline.
            video_segments=all_clip_segs if camera_layout != "all" else clips,
        )
        if ass_content:
            from pathlib import Path as _Path
            ass_path = str(_Path(output_dir) / "subtitles.ass")
            with open(ass_path, "w", encoding="utf-8") as f:
                f.write(ass_content)
            # Reroute the final video output through the ass filter.
            # Replace only the first [outv] (the concat output), not any later one.
            filter_complex = filter_complex.replace("[outv]", "[outv_presub]", 1)
            escaped = _ffmpeg_escape_path(ass_path)
            filter_complex += f";[outv_presub]ass=filename='{escaped}'[outv]"

    _encode_normalized(["ffmpeg", "-y", *input_args, "-filter_complex", filter_complex],
                       _VIDEO_CODEC, _AAC, output_path)


def _apply_word_cuts(segments: list[dict], word_cuts: list[dict]) -> list[dict]:
    """Slice kept segments around word-level cuts, dropping sub-2-frame slivers."""
    refined: list[dict] = []
    for seg in segments:
        pieces = [dict(seg)]
        for cut in word_cuts:
            new_pieces: list[dict] = []
            for p in pieces:
                if cut["end"] <= p["start"] or cut["start"] >= p["end"]:
                    new_pieces.append(p)
                else:
                    if cut["start"] > p["start"]:
                        new_pieces.append({**p, "end": cut["start"]})
                    if cut["end"] < p["end"]:
                        new_pieces.append({**p, "start": cut["end"]})
            pieces = new_pieces
        refined.extend(pieces)
    _MIN = 2 / 30.0
    return [s for s in refined if s["end"] - s["start"] >= _MIN]


# Each proxy render gets its own file so a new one never overwrites the bytes
# the editor is still playing; only the newest few are kept on disk.
_PREVIEW_PREFIX = "preview_"
_PREVIEW_KEEP = 2
# Video projects preview as video; an audio-only project only gets a proxy when
# it has music to hear, and then it is just the mix.
_PREVIEW_SUFFIXES = (".mp4", ".m4a")


def _preview_files(output_dir: Path) -> list[Path]:
    """Finished proxy previews, oldest first (names sort by their timestamp)."""
    return sorted(
        (p for suffix in _PREVIEW_SUFFIXES for p in output_dir.glob(f"{_PREVIEW_PREFIX}*{suffix}")
         if ".part" not in p.name and ".speech" not in p.name),
        key=lambda p: p.name,
    )


def _prune_previews(output_dir: Path, keep: int = _PREVIEW_KEEP) -> None:
    """Delete all but the newest `keep` proxy previews, plus any legacy file."""
    stale = _preview_files(output_dir)[:-keep] if keep else _preview_files(output_dir)
    stale.append(output_dir / "preview.mp4")  # pre-versioning name, now unused
    for path in stale:
        try:
            path.unlink()
        except OSError:
            pass


# ── Speech-proxy cache ────────────────────────────────────────────────────────
#
# A proxy with music is rendered in two stages: the speech concat, then the mix
# of the cues over it. Only the first depends on the cuts and only the second on
# the cues, so nudging a bed or dragging its level -- the thing the editor does
# over and over -- should not pay for the concat again. The speech stage is
# therefore kept in `output/speech_cache/<fingerprint>.<ext>` and reused until
# something it actually depends on changes.
# A proxy is a throwaway listen, so its audio uses FFmpeg's fast AAC coder: the
# default rate-distortion search costs about 2.5x as much CPU, and on a half-hour
# episode that is the single biggest line in a preview render. Exports keep the
# default coder. Mixing music in also turns a mono episode stereo, which doubles
# the encode again -- the reason a preview with music felt so much slower.
_PREVIEW_AAC = ["-c:a", "aac", "-aac_coder", "fast"]

_SPEECH_CACHE = "speech_cache"
_SPEECH_CACHE_KEEP = 2
# Bump when the speech pass itself changes (encoder settings, filter graph), so
# proxies cached by an older version are not mixed into new ones.
_SPEECH_CACHE_VERSION = 2

# `ebur128` prints its summary as indented "I: -23.0 LUFS"; per-frame lines put
# the same text mid-line, and `framelog=quiet` keeps them out of the way anyway.
_EBUR128_I = re.compile(r"^\s*I:\s*(-?[\d.]+|-inf)\s*LUFS", re.MULTILINE)
# Measured on the speech pass, inserted just before the encoder.
_EBUR128 = "ebur128=peak=none:framelog=quiet"


def _parse_integrated(stderr: str) -> float | None:
    """
    The integrated loudness `ebur128` reported, in LUFS, or None when the audio
    is silent (or FFmpeg printed no summary).
    """
    found = _EBUR128_I.findall(stderr)
    if not found or found[-1] == "-inf":
        return None
    loudness = float(found[-1])
    return None if loudness <= -70 else loudness


def _speech_fingerprint(kept: list[dict], speakers_dict: dict,
                        word_mutes: list[dict], audio_only: bool) -> str:
    """
    Everything the speech stage of a proxy depends on, as a short hash: the
    pieces being concatenated, the mutes inside them, and the source files
    (re-transcribing a range can rewrite one under us).

    Cues are deliberately absent — that is the whole point of the cache.
    """
    sources = []
    for speaker_id, speaker in sorted(speakers_dict.items()):
        path = Path(speaker.get("file_path", ""))
        stat = path.stat() if path.exists() else None
        sources.append([speaker_id, str(path),
                        stat.st_size if stat else 0,
                        int(stat.st_mtime_ns) if stat else 0])
    payload = json.dumps([
        _SPEECH_CACHE_VERSION,
        audio_only,
        [[round(s["start"], 4), round(s["end"], 4), s.get("camera")] for s in kept],
        [[round(m["start"], 4), round(m["end"], 4)] for m in word_mutes or []],
        sources,
    ], sort_keys=True)
    return hashlib.sha1(payload.encode()).hexdigest()[:16]


def _cached_speech(cache_dir: Path, fingerprint: str,
                   suffix: str) -> tuple[Path, float | None] | None:
    """The cached speech proxy for `fingerprint` and its measured level, if both
    are on disk. A hit is touched so pruning drops the least recently used."""
    media = cache_dir / f"{fingerprint}{suffix}"
    meta = cache_dir / f"{fingerprint}.json"
    if not (media.exists() and meta.exists()):
        return None
    try:
        lufs = json.loads(meta.read_text())["lufs"]
    except (OSError, ValueError, KeyError):
        return None
    try:
        os.utime(meta)
    except OSError:
        pass
    return media, (None if lufs is None else float(lufs))


def _store_speech(cache_dir: Path, fingerprint: str, suffix: str,
                  rendered: Path, lufs: float | None) -> Path:
    """Move a freshly rendered speech proxy into the cache, level and all."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    media = cache_dir / f"{fingerprint}{suffix}"
    os.replace(rendered, media)
    (cache_dir / f"{fingerprint}.json").write_text(json.dumps({"lufs": lufs}))
    _prune_speech_cache(cache_dir)
    return media


def _prune_speech_cache(cache_dir: Path, keep: int = _SPEECH_CACHE_KEEP) -> None:
    """Keep the `keep` most recently used entries; a proxy is tens of MB."""
    metas = sorted(cache_dir.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for meta in (metas[:-keep] if keep else metas):
        for path in cache_dir.glob(f"{meta.stem}.*"):
            try:
                path.unlink()
            except OSError:
                pass


def _mix_preview_music(speech_path: Path, out_path: Path,
                       plan: "music_service.MusicPlan", audio_only: bool,
                       speech_lufs: float | None) -> None:
    """
    Add the music cues to a finished speech-only proxy, copying its video.

    The proxy skips loudness normalisation, so the speech sits wherever the
    recording does; `speech_lufs` is where the speech pass measured it, and cue
    gains are taken relative to that. That keeps the balance the editor plays the
    same as the balance the export will have, where the speech is normalised to a
    target. A silent track has no level to be relative to, so cues are placed
    against the target instead.
    """
    if speech_lufs is None:
        speech_lufs = _TARGET_LUFS
    limit = 10 ** (_PEAK_CEILING_DB / 20)
    with tempfile.TemporaryDirectory(dir=out_path.parent) as tmp:
        extra_inputs, music_parts, mixed = music_service.build_music_filter(
            plan, "[speech]", 1, speech_lufs, Path(tmp))
        parts = [f"[0:a]{music_service.STEREO}[speech]", *music_parts,
                 f"{mixed}alimiter=limit={limit:.4f}:level=0[outa]"]
        cmd = ["ffmpeg", "-y", "-i", str(speech_path), *extra_inputs,
               "-filter_complex", ";".join(parts)]
        if not audio_only:
            cmd += ["-map", "0:v", "-c:v", "copy"]
        cmd += ["-map", "[outa]", *_PREVIEW_AAC, "-b:a", "128k",
                "-movflags", "+faststart", str(out_path)]
        _run_ffmpeg(cmd)


def render_preview(project: dict, projects_dir) -> dict:
    """
    Render a fast low-quality proxy preview that exactly mirrors the final render:
    - Applies EDL keep/cut decisions
    - Applies word-level cuts and mutes
    - Mixes in music and sound cues, ducked under speech
    - 960px wide, CRF 42, ultrafast preset (typically 5–20 s for a 10 min clip)

    Audio-only projects get an `.m4a` proxy of the mix instead of a video; they
    only need one once there is music to hear, since otherwise the editor plays
    the source file directly.

    The file is named `preview_<ms>.mp4` and written via a temp file, so the
    preview the editor is playing is never rewritten underneath it (which stalls
    playback); older previews are pruned once the new one is in place.

    With music it is two passes — the speech concat, then the mix — and the
    first is cached (see `_speech_fingerprint`), so an edit that only touches a
    cue skips straight to the mix instead of re-encoding the whole episode.

    Returns a render result dict with status/url/filename.
    Raises on FFmpeg failure.
    """
    project_id = project["id"]
    project_dir = projects_dir / project_id
    output_dir = project_dir / "output"
    output_dir.mkdir(parents=True, exist_ok=True)

    speakers_dict = {s["id"]: s for s in project.get("speakers", [])}
    if not speakers_dict:
        raise ValueError("No speakers/files in project")

    edl = project.get("edl")
    word_cuts = project.get("word_cuts") or []
    audio_only = project.get("project_type") == "podcast"

    # ── Build kept segment list ───────────────────────────────────────────────
    if edl and edl.get("segments"):
        base_segs = [s for s in edl["segments"] if s.get("keep", True)]
    else:
        # No EDL yet — treat whole file as one kept segment
        first = list(speakers_dict.values())[0]
        info = get_video_info(first["file_path"])
        first_cam = list(speakers_dict.keys())[0]
        base_segs = [{"start": 0.0, "end": info["duration"],
                      "camera": first_cam, "keep": True}]

    kept = _apply_word_cuts(base_segs, word_cuts)
    if not kept:
        raise ValueError("No segments remain after applying cuts")

    plan = music_service.plan_music(project, [(s["start"], s["end"]) for s in kept])

    # ── Build filter complex (reuse existing helpers) ─────────────────────────
    word_mutes = project.get("word_mutes") or []
    if audio_only:
        input_args, filter_complex = _build_audio_concat(kept, speakers_dict, word_mutes)
        codec_args = ["-map", "[outa]", *_PREVIEW_AAC, "-b:a", "128k"]
    else:
        input_args, filter_complex, _ = _build_concat_filter(kept, speakers_dict, vertical=False,
                                                             word_mutes=word_mutes)
        # For preview: skip loudness normalisation (slow) and scale to 960p
        # [outv] appears exactly once in the concat output; rename it so we can scale
        filter_complex = filter_complex.replace("[outv]", "[outv_raw]", 1)
        filter_complex += ";[outv_raw]scale=960:-2[outv]"
        codec_args = ["-map", "[outv]", "-map", "[outa]",
                      "-c:v", "libx264", "-preset", "ultrafast", "-crf", "42",
                      *_PREVIEW_AAC, "-b:a", "96k"]

    suffix = ".m4a" if audio_only else ".mp4"
    final = output_dir / f"{_PREVIEW_PREFIX}{time.time_ns() // 1_000_000}{suffix}"
    tmp = output_dir / f"{final.stem}.part{suffix}"

    def render_speech(dest: Path, measure: bool) -> float | None:
        """
        Concat the kept pieces into `dest`. With `measure`, the speech level is
        read off this pass through `ebur128` rather than by decoding the result
        again afterwards, which costs about as much as the pass itself.
        """
        chain, out_label = filter_complex, "[outa]"
        if measure:
            out_label = "[outa_measured]"
            chain = f"{chain};[outa]{_EBUR128}{out_label}"
        mapped = [out_label if arg == "[outa]" else arg for arg in codec_args]
        stderr = _run_ffmpeg(["ffmpeg", "-y", *input_args, "-filter_complex", chain,
                              *mapped, "-movflags", "+faststart", str(dest)])
        return _parse_integrated(stderr) if measure else None

    try:
        if plan:
            # With music the concat lands in the cache first, so a later edit
            # that only moves a cue mixes straight over it.
            cache_dir = output_dir / _SPEECH_CACHE
            fingerprint = _speech_fingerprint(kept, speakers_dict, word_mutes, audio_only)
            cached = _cached_speech(cache_dir, fingerprint, suffix)
            if cached is None:
                staged = output_dir / f"{final.stem}.speech{suffix}"
                try:
                    lufs = render_speech(staged, measure=True)
                    speech = _store_speech(cache_dir, fingerprint, suffix, staged, lufs)
                finally:
                    staged.unlink(missing_ok=True)
            else:
                speech, lufs = cached
            _mix_preview_music(speech, tmp, plan, audio_only, lufs)
        else:
            render_speech(tmp, measure=False)
        os.replace(tmp, final)  # atomic: the URL only ever serves a complete file
    finally:
        tmp.unlink(missing_ok=True)
    _prune_previews(output_dir)

    return {
        "status": "ready",
        "url": f"/projects/{project_id}/files/output/{final.name}",
        "filename": final.name,
    }


def _render_clip(clip: dict, segments: list[dict], speakers_dict: dict, output_path: str, vertical: bool = True) -> None:
    """Render a specific clip (e.g. Shorts candidate) by finding overlapping segments."""
    clip_start = clip["start"]
    clip_end = clip["end"]

    # Find segments that overlap with the clip window and are kept
    clip_segs = []
    for seg in segments:
        if not seg["keep"]:
            continue
        seg_start = max(seg["start"], clip_start)
        seg_end = min(seg["end"], clip_end)
        if seg_end > seg_start:
            clip_segs.append({**seg, "start": seg_start, "end": seg_end})

    if not clip_segs:
        raise ValueError(f"No kept segments overlap with clip window {clip_start}–{clip_end}")

    input_args, filter_complex, _ = _build_concat_filter(clip_segs, speakers_dict, vertical=vertical)

    _encode_normalized(["ffmpeg", "-y", *input_args, "-filter_complex", filter_complex],
                       _VIDEO_CODEC, _AAC, output_path)
