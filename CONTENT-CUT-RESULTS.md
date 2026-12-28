# Content-cut renderer handoff

PIAB branch `codex/content-cut`, based on Shared Sync `e7cadfe`. This implements the receiving side of the v0.6 handoff. The editor and its original exports were unavailable. The tests use reconstructed fixtures. Marcus still needs to verify the real editor's Submit and publication steps.

## Running the editor

Set `PIAB_ROOT` in the editor process to the checkout root. On this machine that is
`E:\Podcast Support\piab-content-cut`. Use Python 3.10+ with NumPy and PIAB's existing dependencies, and FFmpeg and FFprobe on PATH. No episode folder or Render Plan is needed. Run from `src` with absolute paths.

```powershell
python -m podcast_dsl "C:\export\Edited Interview.dsl" -o "C:\export\new.mp4" --segments-file "C:\export\segments.json" --margin 0 --workers 1 --dry-run
```

Remove `--dry-run` to render to an unused path. The same plan drives both operations. A nonzero exit blocks publication. Successful renders check frames, frame rate, audio sample rate and audio length before staging the result at the requested name. The adapter should still fully decode the movie before publishing.

```text
!cut 0 0
!opening 0
!content-cut START 0 0
!camera wide
$segmentmain/0
!content-cut 1 2 20
$segmentmain/1
!content-cut 3 END 0
```

For [0,1) and [2,3) at 48 kHz this removes one second, blends 960 retained samples and prints a duration of 1.980 seconds. The second picture starts on zero-based frame 24.

## Implementation and limits

- `parser.py` parses each line independently. `content_cut.py` binds all edges and validates the complete program before rendering. Content directives or a first row with `editor_source_samples` select the editor path. Ordinary DSL stays on the existing path.
- The plan uses rational times, integer master samples and cumulative 24000/1001 frame positions. Within one retained span, consecutive pieces must touch. Adjacent same-camera rows merge only inside the span. Every splice is a picture boundary, even on the same angle. The final audio is encoded once. Overlays use output sample positions.
- Use one master and one segment per export. Supply a zero-start master WAV and zero-start mapped cameras with signed offsets. Explicit embedded mode uses the wide camera (otherwise the first configured camera) as one continuous audio reference. Other used cameras are spot-checked against it. This is a sampled check, not proof of whole-track identity. Prefer the WAV.
- Video is software H.264, YUV420p at the largest used camera dimensions, with AAC at the master rate. The reference path runs sequentially, starts a decoder per shot and uses temporary float PCM disk space for source and mix. Allow roughly eight bytes per audio sample per channel plus staged video, more for overlays. No GPU, parallel-worker or color-matching optimization is applied. Use same-aspect-ratio sources. Camera streams whose nominal and average rates diverge by more than 0.1 frame over their duration use packet presentation timestamps.
- Partial renders, camera rewriting, nonzero margin, mixed segments, black/fade effects, volume commands and shorten joins on an editor timeline are unsupported. Render complete editor versions. Explicit START/END own their boundaries. The external WAV and camera offsets are each applied once. Use a fresh output file.

## Reproducible checks

From the checkout root run `python -m unittest discover -s scripts -p test_content_cut.py`. Tests create temporary sources and decode the outputs. No network services or transcription are used.

| Case | Measured result |
| --- | --- |
| 3 s wide-only compatibility probe | 95,040 samples, 1.980 s, 48 frames, seam 24, peak decoded PCM 0, maximum scaled RGB 0 |
| Synthetic 40 s, 15 pieces and 8 joins | 1,591,632 samples, 33.159 s, 796 frames. Planned seams 91, 197, 251, 357, 445, 497, 559, 693. Decoded color switches 91, 173, 280, 369, 509, 643, 724. Deleted green marker and 1800 Hz tone absent. |
| Synthetic continuous control | 40.000 s, 960 frames, decoded switches 85, 181, 354, 454, 543, 617, 788, 888 |
| 100 joins from 30000/1001 | 873,600 samples, 18.200 s, 437 frames. Three audio and picture markers within one frame. |
| Repeated-row slice with negative offset | 253,440 samples, 5.280 s, 127 frames. Retained 600 Hz master tone, no deleted marker. |
| Real December 18 two-camera excerpts | Temporary local 4K renders decoded and monitored at 5.340, 5.650 and 5.170 s. No full episode render. |

The suite also exercises hard joins, fractional fades, a non-silent lossless blend, two-sided short pieces, signed offsets, sampled embedded copies, overlays, invalid input, variable frame timing and stdin. The original Train v001/v002 exports and adapter remain the final interoperability test. No change to the editor syntax is requested.
