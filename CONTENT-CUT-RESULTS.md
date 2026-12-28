# Content-cut renderer handoff

**For Marcus · Renderer commit `2a5a6bf` · Ready for editor integration testing.**
Keep the v0.6 export syntax. Include exact source samples even in continuous exports,
keep all edit times on the master clock, and run the real Submit tests in section 6
before publishing an episode. The proposed capability query in section 7 is future work.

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

## 1. vMix timing and dropped-frame gaps

The December 18 Camera 3 MP4 reported 85,009 pictures over 3,545.578148 s.
At its nominal rate of 1199/50 (23.98 fps), that interval corresponds to
85,022.964 frames. The difference is about 14 frame periods, or **582 ms**.
That is the potential end-of-recording error from treating frame index divided
by nominal rate as elapsed time. It does not establish 582 ms of audible drift
or prove that vMix dropped exactly 14 frames. The timestamps carry information
that the count alone cannot supply.

**Editor action.** Store source boundaries in master samples. If the editor
needs to identify an actual source picture, use its presentation timestamp
(PTS) and stream time base. Do not stretch the master or compensate by adding
a continuously increasing camera offset. The output grid is always 24000/1001,
even for nominal 23.98, 30 or 30000/1001 input. Keep those rates distinct.

PIAB compares `abs(r_frame_rate - avg_frame_rate) × stream_duration` with
0.1 frame. Above that threshold it looks up packet PTS within each retained
shot, sorts them into presentation order and chooses the nearest permitted
picture. Otherwise it uses the nominal-rate grid. Both paths exclude the
upper bound. Missing coverage or no eligible picture is an error. This
heuristic can miss irregular intervals that cancel out over the whole file.
For suspect material, check sync near discontinuities as well as at the ends.

## 2. Continuous exports and renderer selection

The renderer selects the editor path when it sees any `!content-cut` or when
the **first referenced transcript row** contains `editor_source_samples`.
For an untrimmed continuous program there is no content directive. If the
first row lacks the field or cannot be resolved, the legacy path may run.
Neither the filename nor the presence of `!cut 0 0` identifies an editor export.

For example, a continuous export could begin with this transcript entry at 48 kHz.

```json
{
  "0": {
    "start": 0,
    "end": 3.799,
    "text": "",
    "speaker": "speaker_0",
    "editor_source_samples": [0, 182352]
  }
}
```

- Include the integer pair on **every** exported piece. Use half-open ranges
  [start, end). Rounded decimal endpoints must agree within one sample.
  Keep the original sample indices when serializing repeatedly.
- Emit explicit `!camera` commands, including the opening angle. The renderer
  follows those commands. The row's speaker field alone does not switch cameras.
- Keep `!cut 0 0` and `!opening 0`. Adjacent pieces inside one retained span
  must touch exactly. A picture-only switch never creates a blend. Use the
  same source boundary integer for both sides of a continuous row change.
- For any trim or deletion, keep both outer directives as specified in v0.6.
  A START and END around one piece are valid. Put each interior cut between
  its two retained neighbors. An intervening camera change is allowed.
- Check dry-run output for the planned sample count, frame count, seams and
  camera changes, including the continuous case. A successful process exit
  or plausible total duration alone cannot prove that the plan was honored.

## 3. Four clocks and one worked splice

| Clock | Owner and conversion |
| --- | --- |
| Original master | Editor supplies absolute source samples and OUT/IN seconds. Never subtract prior deletions from these values. |
| Camera file | PIAB adds the camera's signed offset once at lookup. With +0.200 s, master 4.108 s means camera 4.308 s. Use the offset of the file actually supplied, zero if already aligned. |
| Edited audio | PIAB subtracts each deletion and each retained overlap exactly once. Use this clock for overlays, final transcript words and SRT times. |
| Output picture | PIAB derives absolute frame indices from the cumulative edited sample clock. Do not add per-clip rounded frame counts. |

For the first published example, `!content-cut 3.799 4.108 20`, assume
output starts at source zero. At 48 kHz the outgoing end B is 182,352,
the incoming source start is 197,184 and the fade F is 960 samples.
The next span starts at output sample A = B − F = 181,392 (3.779 s).
Source 4.108 maps to output 3.779. Source 4.208 maps to output 3.879.
The ideal picture seam is 3.789 s and the first incoming frame is 91.
That frame occurs at about 3.79546 s on the output grid, so the incoming
source clock has advanced about 16.46 ms at the switch. Starting the new
picture at exactly 4.108 s there would introduce an error.

For transcript retiming, map each surviving sample S in a span to
`span_output_start + (S - span_source_start)`. During a blend the two
retained sources legitimately share output time. Drop deleted material,
preserve the editor's partial-word decisions and round only when writing
the final subtitle format. The CLI prints a summary, not a word-level map.
The editor remains responsible for companion files.

For a seam, round `(B - F/2) × fps / sample_rate` to nearest, ties up,
then clamp between the ceilings of A and B converted to frames. A hard
join uses the ceiling of B. A picture-only change rounds its cumulative
output position to nearest. Total frames use the ceiling of total sample
duration. At 48 kHz each output frame is exactly 2,002 samples.

## 4. Camera-policy comparison

Use [Legacy.MD](Legacy.MD) for the exact PIAB planner order, normalization,
state transitions, special cases and expected DSL. Compare decisions before
content-seam adjustments, then compare the final exported frame list.

| Decision | Shared Sync baseline | Editor v0.6 or check requested |
| --- | --- | --- |
| Opening | First retained speaker, including a brief acknowledgment | Same stated policy. Test a guest opener. |
| Closing | Four seconds wide, aligned to overlapping rows, including any final tail | Three seconds wide. Confirm whether this difference is intentional. |
| Short programs | Reserve the opener. Split a single piece when feasible. | A single wide shot under six seconds. Confirm intent. |
| Acknowledgments | Hold the current picture for one recognized reply up to 850 ms from any ID. A second consecutive reply targeting the same alternate angle can switch. | Verify third and fourth speakers, two IDs sharing wide, and a return to the current speaker between replies. Keep all voices audible. |
| Rapid exchanges | Two angle changes less than three seconds apart trigger a row-aligned wide span with a three-second target minimum and extension rules. | Check 2.999 s versus exactly 3.000 s and a rapid exchange beside an edit. |
| Switch timing | Ordinary switches lead by 250 ms with the exceptions in Legacy.MD. | Apply the creative lead once in the base plan. A switch deliberately moved onto a content seam must stay on its computed frame. |

These are editorial choices. PIAB does not reapply the baseline to a finalized
editor plan. If the two applications differ, first compare camera commands and
their planned frames, then inspect decoded frames. A difference in the supplied
plan calls for an editor decision. A difference between the supplied plan and
the render calls for a renderer investigation.

## 5. Performance and production readiness

The short tests establish timing behavior. They provide no full-episode speed
estimate. Each shot starts a decoder. A same-camera content splice also starts
a new shot. Timestamp lookup on irregular footage adds work. Raising
`--workers` does not parallelize this path. Software H.264 encoding and moving
uncompressed frames can dominate runtime on 4K material.

Temporary audio storage is approximately
`4 × channels × sample_rate × (source_seconds + edited_seconds)` bytes.
For a three-hour 48 kHz mono source with little removed, that is about
4.15 GB, or 8.29 GB for stereo, plus staged video. Audio overlays can add
another edited-length float file. Check space on the output volume.

For the first production benchmark, record CPU, storage, camera dimensions,
source and output durations, shot and seam counts, peak temporary space,
dry-run time, render time and complete decode time. Report wall time divided
by edited duration. Compare a continuous control with a heavily edited
version of the same media before estimating progress in the editor UI.

## 6. Acceptance checklist for the editor team

**Passed locally.** The measurements above cover synthetic equivalents of
the adapter probe and both Train timelines, 100 joins, lossless blend
checks and three real 4K excerpts. The PIAB suites passed 328 script tests
and 118 desktop tests. The separate shorten-join checks passed with a
temporary segment 41 configuration. The real excerpts used local audio
extracts and manually supplied boundaries. No editor-generated episode
was submitted here.

**Still open.** Run the following against the actual editor build.

1. Record both Git revisions and the resolved `PIAB_ROOT`. Confirm the
   Python import resolves to that checkout. Run the editor's actual
   `editor.piab._smoke`. Require 48 frames, first incoming frame 24,
   audio duration within 2 ms of 1.980 s, decoded mono PCM16 peak ≤300
   and scaled RGB channels ≤45.
2. Copy the original Train v001 and v002 configs to scratch paths, resolving
   moved media there. Preserve the verified movies. Compare dry-run counts
   and every seam and camera switch with each original Render Plan. Use
   `max(one output frame, 15 ms)` for the adapter's duration tolerance.
   Confirm the CLI works without Render Plan.json.
3. Render to fresh names. For real v001 check for the absence of the
   **magenta** deleted frames, 1,800 Hz tone and 100 Hz camera scratch track.
   The synthetic reconstruction used a green marker and different source
   material. Check the +0.200 s camera using a known visual event.
   For v002 confirm all eight switches and uninterrupted master audio.
4. Run Submit through the editor. Require a full FFmpeg decode, 24000/1001
   output, the master sample rate, and each stream within
   `max(one frame, 25 ms)` of plan. Inspect each stream separately. A final
   fractional frame can make the video slightly longer than the audio.
5. Verify publication of MP4, transcript and SRT only after success.
   Spot-check retained words either side of a blend, a same-camera cut,
   a pause-only deletion and the final minute. Check that a deliberate
   invalid export leaves the last published version intact.
6. Benchmark one full production episode. Listen for clipped consonants,
   breaths, overlapping replies and unnatural gaps. Compare lip sync at
   the beginning, middle and end. Return the failing DSL line, adjacent
   row IDs, expected and observed samples or frames, and CLI logs for
   any discrepancy.

## 7. Proposed capability discovery, future work only

**This build does not implement `--capabilities`.** Do not require it or
change the current adapter based on this suggestion. A future coordinated
release could expose `python -m podcast_dsl --capabilities` with a single
JSON object on standard output. An illustrative response follows.

```json
{
  "content_cut_version": "0.6",
  "sample_accurate_audio": true,
  "variable_frame_rate_input": "packet_pts_when_rate_check_triggers",
  "finalized_camera_plan": true
}
```

Agree on field types and version negotiation before shipping. An older
renderer that rejects the query should still be tested with the existing
line parser, dry run and decoded smoke probe. Never strip a directive to
force compatibility. A future positive capability response would supplement
the media probe because it cannot establish local codec or timing behavior.
