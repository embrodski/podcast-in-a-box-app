# Render Audio Text Editor exports in PIAB

The editor can pass `Edited Interview.dsl`, `segments.json`, and the transcript
referenced by that config directly to PIAB. No episode folder, delivery setup,
new CLI flags, or `Render Plan.json` are required.

Run from the checkout's `src` directory:

```powershell
python -m podcast_dsl "C:\export\Edited Interview.dsl" --segments-file "C:\export\segments.json" -o "C:\export\edited.mp4" --margin 0 --workers 1 --dry-run
```

Check `TOTAL DURATION`, then repeat without `--dry-run`, using a new MP4
filename. The renderer does not overwrite existing output. The editor owns any
subsequent publication or companion transcripts.

## Protected cuts

```text
!cut 0 0
!opening 0
!content-cut START 0 0
!camera speaker_0
$segmentmain/0
!content-cut 3.799 4.108 20
!camera wide
$segmentmain/1
!content-cut 8.549 END 0
```

An interior cut removes `[OUT, IN)` in master-WAV seconds. The final value is
the overlap in milliseconds (`0` for a hard join). The overlap uses only
retained samples; picture switches occur on the corresponding quantized output
frame without a second offset or a dissolve. START and END are separate
commands, use `0` fade, and protect the respective edge. The camera selection
persists until the next `!camera`. Picture-only changes don't cut the audio.

The renderer accepts the editor's `editor_source_samples` rows (including empty
text), signed camera offsets, and an external master WAV. It preserves the WAV
sample rate, renders the picture at 24000/1001 fps, and mixes supported `!audio`
overlays at sample positions on the edited audio timeline. Continuous editor
exports with exact-sample rows and `!opening 0` also use this path. Existing
non-editor DSL uses the legacy renderer.

This path currently requires an external WAV and one source segment. It
rejects embedded-audio mode, automatic color matching, black clips,
fade-to/from-black, `!shorten-join`, partial render flags, and camera-rewriting
modes such as `--auto-cuts` and `--massive`. It uses a consistent software H.264
encoder for the picture parts and encodes AAC once at final mux. Invalid or
unsupported plans fail instead of silently shifting a join.

Temporary files are stored beside the target MP4 and removed when the render
finishes. Allow space for the picture parts, the staged MP4, and about 1.4 GB
per hour for stereo 48 kHz intermediate audio.

## Verification

From `src`, run `python -m unittest test_podcast_dsl_content_cut -v`. The test
suite exercises the CLI with generated media, including:

- The editor's documented one-camera probe: 95,040 audio samples at 48 kHz
  (**1.980 s**) and **48 picture frames**. Decoded output excludes the tone and
  green picture from the removed interval. A separate PCM test checks the
  linear gain ramp and exact overlap on non-silent handles.
- A synthetic recreation of the 40-second handoff example: **1,591,632 audio
  samples, 33.159 s, 796 frames**. It checks the specified seam and camera
  switch frames, including a +0.2 s camera offset, and checks for excluded
  picture and audio markers and camera scratch audio. A separate continuous
  control uses the eight documented picture-only switch frames.
- 100 hard and blended joins with 30000/1001 fps input: the decoded video
  matches the scheduled frame count and picture/audio markers stay aligned
  near the start, middle, and end.

The legacy segment-overlay, encoder, DSL generator, preview, massive-renderer,
and phrase-flag suites also pass. The standalone shorten-join tests pass with a
scratch segment fixture replacing the original segment 41, which isn't in this
checkout.

The actual editor repository and exported demo are not in the PIAB checkout.
On the editor machine, set `PIAB_ROOT` to this checkout and run Submit on the
actual demo before rolling this out. Listen to a few real-world edits before
delivery, especially where a cut is close to speech, breath, or crosstalk.
