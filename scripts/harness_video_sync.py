"""Select camera roles and prepare a shared master before transcription."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from harness_episode_lib import (
    BEN_HOST_RE,
    FRONT_RE,
    INTRO_RE,
    RAW_WORD_RE,
    READING_RE,
    SIDE_RE,
    VID_RE,
    WIDE_RE,
)


@dataclass
class VideoSyncDirs:
    working_folder: Path
    episode_root: Path
    input_dir: Path
    temp_dir: Path
    sync_dir: Path


def sanitize_raw_stem(stem: str) -> str:
    parts = re.split(r"[\s\-_]+", stem)
    kept = [p for p in parts if p and not RAW_WORD_RE.fullmatch(p)]
    return " ".join(kept) if kept else stem


def resolve_video_sync_dirs(working_folder: Path) -> VideoSyncDirs:
    working_folder = working_folder.resolve()
    wf_raw = working_folder.name.lower() == "raw"
    episode_root = working_folder.parent if wf_raw else working_folder

    if wf_raw:
        input_dir = episode_root / "Input"
        if not input_dir.is_dir():
            input_dir = working_folder / "Input"
        temp_candidates = [episode_root / "Temp", episode_root / "temp"]
        temp_dir = next((p for p in temp_candidates if p.is_dir()), episode_root / "Temp")
    else:
        input_dir = working_folder / "Input"
        if not input_dir.is_dir():
            alt = episode_root / "Input"
            input_dir = alt if alt.is_dir() else working_folder / "Input"
        temp_candidates = [working_folder / "Temp", working_folder / "temp", episode_root / "Temp"]
        temp_dir = next((p for p in temp_candidates if p.is_dir()), working_folder / "Temp")

    input_dir.mkdir(parents=True, exist_ok=True)
    temp_dir.mkdir(parents=True, exist_ok=True)
    return VideoSyncDirs(
        working_folder=working_folder,
        episode_root=episode_root,
        input_dir=input_dir,
        temp_dir=temp_dir,
        sync_dir=temp_dir,
    )


def synced_basename(video_path: Path) -> str:
    stem = sanitize_raw_stem(video_path.stem)
    return f"{stem}-synced.mp4"


def prepped_basename(synced_name: str) -> str:
    return synced_name.replace("-synced.mp4", "-prepped.mp4")


def prepped_wav_basename(audio_path: Path) -> str:
    stem = sanitize_raw_stem(audio_path.stem)
    return f"{stem}-prepped.wav"


def _list_raw_mp4(raw_dir: Path) -> list[Path]:
    return sorted(
        (p for p in raw_dir.iterdir() if p.is_file() and p.suffix.lower() == ".mp4"),
        key=lambda p: p.name.lower(),
    )


def find_scope_videos(raw_dir: Path, scope: str) -> list[Path]:
    videos = _list_raw_mp4(raw_dir)
    scoped: list[Path] = []
    for path in videos:
        name = path.name
        is_intro = INTRO_RE.search(name) is not None
        is_reading = READING_RE.search(name) is not None
        if scope == "intro":
            if not is_intro or is_reading:
                continue
        elif scope == "reading":
            if not is_reading:
                continue
        else:
            if is_intro or is_reading:
                continue
        if not VID_RE.search(name) and scope != "reading":
            continue
        if scope == "reading" and not (FRONT_RE.search(name) or SIDE_RE.search(name)):
            continue
        scoped.append(path)
    if scope == "intro" or scope == "main":
        ben = [p for p in scoped if BEN_HOST_RE.search(p.name)]
        guest = [p for p in scoped if not BEN_HOST_RE.search(p.name) and not WIDE_RE.search(p.name)]
        wide = [p for p in scoped if WIDE_RE.search(p.name)]
        ordered: list[Path] = []
        if len(ben) != 1 or len(guest) != 1 or len(wide) != 1:
            raise FileNotFoundError(
                f"Expected 1 Ben/Host, 1 Guest, 1 Wide {scope} video in {raw_dir}; "
                f"got ben={len(ben)}, guest={len(guest)}, wide={len(wide)}: "
                f"{[p.name for p in scoped]}"
            )
        ordered.extend([ben[0], guest[0], wide[0]])
        return ordered
    if scope == "reading":
        front = [p for p in scoped if FRONT_RE.search(p.name)]
        side = [p for p in scoped if SIDE_RE.search(p.name)]
        if len(front) != 1 or len(side) != 1:
            raise FileNotFoundError(
                f"Expected 1 front and 1 side reading video; got "
                f"front={len(front)}, side={len(side)}: {[p.name for p in scoped]}"
            )
        return [front[0], side[0]]
    raise ValueError(f"Unknown scope: {scope}")


def run_video_sync(
    raw_dir: Path,
    audio_file: Path,
    videos: list[Path],
    *,
    no_downscale_1080p: bool = False,
    allow_overwrite: bool = False,
) -> dict:
    dirs = resolve_video_sync_dirs(raw_dir)
    return prepare_in_dirs(dirs, audio_file, videos, allow_overwrite=allow_overwrite,
                           downscale=not no_downscale_1080p)


def prepare_in_dirs(
    dirs: VideoSyncDirs, audio_file: Path, videos: list[Path], *,
    allow_overwrite: bool, downscale: bool = True,
) -> dict:
    from shared_master import prepare_shared

    outputs = [dirs.input_dir / prepped_basename(synced_basename(v)) for v in videos]
    wav = dirs.input_dir / prepped_wav_basename(audio_file)
    return prepare_shared(audio_file, videos, outputs, wav, dirs.temp_dir,
                          downscale=downscale, allow_overwrite=allow_overwrite)
