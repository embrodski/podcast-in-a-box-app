# Podcast in a Box App

### Optional transcription channels

Run `python scripts/conversation_master.py "Host mic.wav" "Guest mic.wav" --multichannel` or set `$env:PIAB_MULTICHANNEL="1"` before launching the current conversation sync harness. Leave it unset for normal mono-only delivery. Legacy sync does not support this option.

The extra **Combined Audio Multichannel.wav** has the mono master's length and 48 kHz clock, with 16-bit PCM channels in input order. The sync report lists channel_files starting at index zero. Use this file only for transcription, with independent channel processing enabled. Keep the 24-bit mono master for editing and delivery. No files are uploaded. Move existing companion files aside before rerunning.

Keep the matching sync report in Temp and preserve both WAV modification times when copying the episode. Audio Text Editor uses the master filename, file sizes and timestamps in the report to verify the pair. Select the mono master in Transcribe or Prepare video.

The mixer estimates spill from sustained level dominance and similar spectral energy. It preserves uncertain overlaps and a margin around independent speech, attenuates probable spill and gates the highest-confidence spill. This heuristic can miss bleed or suppress quiet replies. Keep the original microphones. Budget about 691 MB per hour for two channels plus temporary disk space. The PCM WAV limit is 4 GB.

Standalone app leg of **Podcast in a Box (PIAB)** — built from the Cursor/agent pipeline in the parent project.

## Shared Sync microphone mix

Fast Preview and full preparation combine the two close microphones before
the manual DeRoom step. The app measures shared sound in short windows
throughout the recording. It pads the earlier timeline to preserve both
ends and applies a single speed correction only when both speaker groups
show consistent drift. Insufficient matches or conflicting timing can stop
preparation for review.

The mixer estimates typical speech levels from isolated passages, limits
the quieter mic's boost to 10 dB, then turns down bleed between replies.
It writes a 48 kHz, 24-bit mono Combined Audio WAV with a −1.5 dBFS sample
peak. Check the sync report in Temp for the gain, lag in samples (positive
means the second input is late), drift, and warnings. Outlier and reply
detection use signal levels and frequency bands. Listen for quiet replies
before approving a mix. DeRoom and camera sync still follow this step.

The default is Sample E (`24`). It uses a steeper gain curve, 40 ms of
lookahead, an 80 ms hold and up to 24 dB of attenuation. Other positive
limits use the original curve. To switch for one launch, close the app
and run the following in PowerShell from this checkout. Choose `0` for
Sample A, `9` for the previous default, `15` for Sample C, or `legacy`
for the old piecewise mixer. This affects newly combined audio only.

```powershell
$env:PIAB_AUTOMIX_DB = '15'
python -m app.main
```

## Relationship to the fallback pipeline

| | **This repo (App)** | **Fallback (PIAB pipeline)** |
|---|---------------------|------------------------------|
| **Local path** | `E:\PodcastRoom\PodcastInABox` | `E:\PodcastRoom\Cursor\automated-video-editing` |
| **Git remote (`upstream`)** | — | `https://github.com/embrodski/automated-video-editing` |
| **Frozen branch** | — | `lighthaven-podcast-in-a-box` |
| **Purpose** | Next phase: standalone app / GUI / productization | Cursor-guided walk-in pipeline (recording + autocut + delivery) |

The fallback branch is **not modified** here. To cherry-pick fixes or sync shared scripts, use `upstream`:

```powershell
git fetch upstream
git cherry-pick <commit>   # or merge upstream/lighthaven-podcast-in-a-box
```

## Starting point

This fork was created from commit on `lighthaven-podcast-in-a-box` with the full recording flow (vMix / MultiCorder) and autocut flow (label → prep → render → Frame.io delivery).

Default branch: **`main`**.

## Run (unchanged from PIAB)

```powershell
python scripts/piab_start_session.py
```

See `.cursor/skills/lighthaven-podcast-in-a-box/SKILL.md` for the full pipeline until app-specific docs replace it.

**App design (GUI + controller):** [`docs/piab-app-architecture.md`](docs/piab-app-architecture.md)

**Controller CLI (no GUI):**

```powershell
python -m app.cli preflight
python -m app.cli sessions
python -m app.cli resume --folder "E:\PodcastRoom\PodcastInABox\Sessions\<name>"
```

**Desktop app (PySide6):**

```powershell
pip install -r requirements-app.txt
python -m app.main
```

Or double-click `run_piab_app.bat` (keeps a console for errors).

To add **Start Menu** and **Desktop** shortcuts (quiet launch with `pythonw.exe`, no console, uses `assets/piab.ico`):

```powershell
python scripts/piab_install_shortcuts.py
```

That prefers **All Users** (Public Desktop + All Users Start Menu) when those folders are writable, so every account on the PC sees one **Podcast in a Box** icon. If Windows blocks those folders, it installs for the current account instead. Use `--all-users` (as Administrator) or `--current-user` to force a scope.

Run that once after clone. Rebuild the icon with `python scripts/piab_build_app_icon.py` if the source PNG changes. `run_piab_app.bat` stays as the console debug launcher.

## Process log

Every autocut session is summarized in a single app-wide log:

**`E:\PodcastRoom\PodcastInABox\Sessions\piab-process-log.json`**

Each entry records when the process began, the delivery email (if any), the project folder and its subfolders, completed steps with timestamps, and whether the final video finished, uploaded to Frame.io, and emailed (with dates). The log updates whenever session state is saved.

**Clean Old Working Files** (home screen) lists logged projects that still have `Raw` / `Input` / `Temp` / `Preview Files`, moves those folders to the Recycle Bin (keeps `Output`), and records the cleanup on the same log entry.

## Syncing scripts from the fallback pipeline

Shared PIAB logic lives in both repos. The **app** vendors copies under `scripts/`; the **fallback** repo (`automated-video-editing` @ `lighthaven-podcast-in-a-box`) is the usual source for new features.

**Do not blindly overwrite app scripts.** Merge manually and run tests after each sync.

### Copy as-is (new files only)

- New shared modules with no app-specific fork (e.g. `harness_av_sync_lib.py`, `harness_loudnorm.py`, new one-off `piab_*.py` helpers)

### Merge manually (diff both sides)

| File | Why |
|------|-----|
| `scripts/piab_lib.py` | App: multi-cluster scan (`cluster_index`), GUI session naming, copy-vs-move labeling. Fork: sync step markers, other prep tweaks. |
| `scripts/piab_run_prep.py` | Prep flow + sync A/B; app uses PIAB step IDs (`10`/`11`/`10a`), not harness `15`/`18`. |
| `scripts/piab_rerun_one_min.py` | Must expose `rerun_one_min_test()` for GUI speaker-swap fix. |
| `scripts/piab_run_full_render.py` | Forced-offset full render when sync confidence failed. |
| `scripts/piab_resume.py` | Resume routing including `10a_sync_offset_approval`. |

### Never copy from fork → app

| File | Reason |
|------|--------|
| `scripts/harness_episode_lib.py` | App state file is `podcast-in-a-box.json`; fork/CLI uses `cursor-podcast-in-a-box.json`. App also has ElevenLabs key fallback and prep `started_at` UI support. |

### After every sync

```powershell
cd E:\PodcastRoom\PodcastInABox\scripts
python -m unittest test_piab_lib.DiscoverClustersTests test_piab_sync_offset -v
cd ..
python -m unittest tests.test_controller -v
```

Confirm `collect_session_scan` still accepts `cluster_index` and the GUI special-folder scan works.

## Prep loudness normalization

Video-sync prep (`*-prepped.mp4` / `*-prepped.wav`) is two-pass loudnorm'd to **−14 LUFS**. Multicam applies pass 2 during re-encode (pass 1 uses `-vn` on trimmed audio); single-camera prep uses post-copy loudnorm. See [`docs/loudness-normalization.md`](docs/loudness-normalization.md).

### State files (do not mix)

| Repo | Session JSON |
|------|----------------|
| **This app** | `<folder>/podcast-in-a-box.json` |
| **Fallback / Cursor agent** | `<folder>/cursor-podcast-in-a-box.json` |

Both can exist in the same episode folder; the app treats the Cursor file as a conflict, not a resumable GUI session.
