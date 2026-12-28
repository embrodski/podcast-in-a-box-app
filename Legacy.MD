# PIAB interview camera rules

Shared Sync · 27 December 2026 · Reference for the Audio Text Editor

This describes the camera planner in `generate_full_dsl.py` on the
`codex/shared-master-sync` branch. It describes how PIAB **writes** an
interview DSL. An editor that already supplies the final camera plan should
run these decisions once, before export. The renderer should follow that plan.

**Open on the first retained speaker. Close on wide.** There is no initial
Host lock. The closing window is **four seconds**, including any final tail.
The Audio Text Editor handoff v0.6 specifies three seconds and a single wide
shot under six seconds. Those are differences to check for parity.

## 1. Inputs and order of operations

1. Establish the speaker-to-camera mapping and retain the pieces that survive
   start, end and pause trimming. Read PIAB row IDs in numeric order. Each
   piece refers to a transcript row with `start`, `end`, `speaker_id` and
   `text`, plus optional start/end slices in seconds relative to the row start.
   For a partial piece PIAB still classifies the **original row text and duration**.
2. Follow the active speaker, suppressing isolated acknowledgments as below.
3. Mark the closing pieces wide. Include that change when counting rapid cuts.
4. Replace dense camera changes with wide spans.
5. Apply explicit pause/resume overrides. Reassert the closing wide shot.
   Resolve the single-piece case here.
6. Apply the camera lead once. Emit a camera command only when the angle changes,
   including an initial camera command. Keep the audio intact across picture changes.

Use the transcript before the editor replaces text with empty strings or makes
camera-only rows. Keep a source row identity for each piece. A camera-only split
must not count as another spoken acknowledgment.

### Mapping

PIAB maps 0 to `speaker_0` (Host) and 1 to `speaker_1` (Guest). Missing or
unmapped IDs fall back to `speaker_0`. Optional `--speaker-2-to-wide` and
`--speaker-3-to-wide` route those IDs to the configured `--wide-camera`
(default `wide`). A matching start trigger maps its speaker to Host and other
mapped close-up IDs to Guest, preserving other special mappings. This identifies
roles. The person who speaks first **after** trimming still gets the opener.

For a three- or four-person editor project, supply the actual camera map instead
of assuming PIAB's two default close-ups. Compare camera keys throughout. Two
different IDs may legitimately share one angle.

## 2. “Yeah” suppression for every speaker ID

This affects the picture only. Keep the acknowledgment audible and keep its
elapsed time, text and speaker label. There is no Host, Guest or producer exception.

To qualify, the complete row must last **at most 850 ms**. PIAB uses
`max(0, end - start) <= 0.85 + 1e-9` seconds to tolerate floating-point noise.

Normalize in this order using Python regular-expression syntax.

```python
t = text.strip().lower().replace("—", "-").replace("–", "-")
t = re.sub(r"[^a-z0-9\s-]+", "", t)
t = re.sub(r"\s+", " ", t).strip()
brief = duration <= 0.85 + 1e-9 and t in {
    "mm-hmm", "mhm", "uh-huh", "uh huh", "huh",
    "yeah", "yep", "right", "ok", "okay",
}
```

Match the entire normalized string. “YEAH!”, “Uh—huh” and “Right.” qualify
when short enough. “Yeah, yeah”, “yeah I think so”, “mm hmm”, empty text and
an 851 ms “Yeah” follow ordinary speaker selection. Repeated words in one row
are different from two consecutive rows.

Use two state variables, initially empty. Record one intended camera per piece.

```text
current = none
pending = none
for each piece in retained order:
    candidate = camera assigned to this speaker
    if current exists and candidate differs from current and piece is brief:
        if pending equals candidate:
            current = candidate
            pending = none
        else:
            pending = candidate
    else:
        current = candidate
        pending = none
    append current to intended cameras
```

The first piece always establishes the camera, even for “Yeah.” One short
reply from another angle holds the shot. A second consecutive brief reply
targeting that same angle allows a switch. A different suppressed angle
replaces the pending one. Returning to the current camera or speaking a
normal line clears pending. There is no elapsed-time timeout. Dense cuts,
the close and pause rules may still change these provisional decisions.

| Input in order | Intended angles before wide and pause rules |
| --- | --- |
| Host speaks, Guest “Yeah”, Host continues | H H H |
| Host speaks, Guest “Yeah”, Guest “Right” | H H G |
| Host speaks, Guest “Yeah”, Host “OK”, Guest “Yep” | H H H H |
| Host speaks, Guest “Yeah”, ID 2 “Yep”, ID 3 “Right” with both extra IDs mapped wide | H H H W |
| Guest “Yeah”, Host speaks, Guest “Yeah, yeah” | G H G |

## 3. Opening, closing and rapid exchanges

**Opening.** Use the first retained piece's mapped camera. There is no
minimum opening hold. Preserve an opening preroll on that camera.

**Closing.** With multiple pieces, compute T from the last retained piece's
effective end. Add `--final-shot-tail-sec` (default 2 s) only when no explicit
end slice or end-phrase bound already supplies the ending. The tail extends
the final shot when media permits. Do not add it again to an edited timeline.

Reserve piece zero for the opener. Find the first later piece whose effective
end is strictly greater than T − 4 and whose effective start is less than T.
Set that piece and every subsequent piece to wide. A piece ending exactly at
T − 4 is outside the closing window. A long sentence can start the close
earlier than four seconds. A short program can have less than four seconds
of wide because the opener is preserved. An existing wide shot continues
without another cut. Set `--tail-wide-sec 0` to disable the closing override.

For **one piece**, keep its speaker at the start and split to wide at T − 4.
If this falls at or before the start, split halfway through the available
interval including the tail. Skip the split if already wide, disabled, or if
either side would last less than one 24000/1001 frame. Use adjacent slices of
the same row. No lead, deleted interval or audio blend belongs at this split.

**Dense cuts.** Count changes of angle, including wide, rather than changes
of row or speaker ID. Use the original row start of each incoming piece.
Both thresholds below default to 3.0 seconds.

1. Build the ordered list of provisional changes once. Find the next adjacent
   pair less than `--cut-window-sec` apart. Exactly 3.000 s does not qualify.
2. Start wide at the first change. Choose the first later row starting at
   least `--min-wide-sec` after that change as the exclusive end, or use EOF.
3. Find the first change strictly **after** the end row. If it occurs less
   than the window after that end boundary, extend the exclusive end to the
   change and repeat. A change on the end row itself does not extend the span.
4. Merge touching or overlapping spans. Resume scanning at the first change
   outside the span. Replace all covered pieces with wide and resume the
   intended camera at the exclusive end.

Example with H at 0, G at 5, H at 6, H at 8 and G at 10 seconds, and closing
disabled. The changes at 5 and 6 trigger wide. The initial end is 8. The
change at 10 is only two seconds later, so wide extends to 10. The result
before lead is H from 0, W from 5 and G from 10. This rule does not impose
a universal three-second minimum on all close-ups.

## 4. Pauses and camera timing

For an explicit PIAB pause/resume seam, start the resumed piece on wide
when the preceding angle was a close-up. If it was wide, use the resumed
speaker's mapped camera. The entire resumed piece takes that choice. If
another switch would occur within 1.5 seconds of resume, hold the resume
angle across the subsequent pieces until that time. Split a crossing piece
at the hold boundary when necessary. The closing wide override wins. A
normal conversational silence or an editor content deletion is not a pause flag.

Ordinary camera changes lead speech by **250 ms**. For an incoming row at
10.000 s, the target picture change is 9.750 s. PIAB emits `!cut 0 0` and
sets the incoming relative slice start to the earlier of its existing start
(default 0) and −0.250. Apply this only on a camera change, including entry
to wide. Skip the first piece, explicit pause seams, hold pieces, post-hold
splits and single-piece closing splits. Skip a lead on the second event if it
would leave the opener less than one frame. `--no-camera-switch-offset`
disables the lead. PIAB formats slice seconds to three decimal places.

For the Audio Text Editor, resolve the ordinary lead in the **base plan**.
Keep explicit content-seam switches on the editor's final seam frame. Do
not move a finalized switch again or pull deleted material back into a
retained interval. Camera synchronization offsets belong to source lookup,
independently of this creative lead. Never crossfade or restart the master
solely because a camera changed.

## 5. Golden example and checks

The following input uses untrimmed seconds and default options. The last row
ends at 10, so T is 12. The row ending at 8 stays outside the closing window.

| ID | Start | End | Speaker ID | Text |
| --- | ---: | ---: | ---: | --- |
| 0 | 0 | 1 | 1 | Welcome. |
| 1 | 1 | 5 | 0 | Thanks for joining. |
| 2 | 5 | 5.4 | 1 | Yeah. |
| 3 | 5.4 | 8 | 0 | One more thing. |
| 4 | 8 | 10 | 1 | Goodbye. |

Expected PIAB DSL with comments omitted.

```text
!cut 0 0
!camera speaker_1
$segmentmain/0
!camera speaker_0
$segmentmain/1 slice(-0.250:)
$segmentmain/2
$segmentmain/3
!camera wide
$segmentmain/4 slice(-0.250:4.000)
```

The intended visible changes are at 0.750 and 7.750 seconds. Row 2 remains
audible on the Host picture. The last slice ends four seconds after row 4
starts. It does not add another four seconds to the recording.

Run the reference tests from the PIAB checkout root.

```powershell
python -m unittest discover -s scripts -p test_generate_full_dsl.py
```

See `scripts/test_generate_full_dsl.py` for fixtures with word timestamps.
Compare the editor's intended angle sequence before overrides, then the
final switch times. Row numbers may differ after export. For implementation
details see `_is_brief_interjection_row`, `_intended_camera`,
`_closing_wide_start`, `_close_single_piece`, `_find_wide_spans`,
`_apply_pause_resume_camera_hold` and `_apply_camera_switch_offset` in
`generate_full_dsl.py`. This guide covers the camera planner only. The
separate `PIAB-CONTENT-CUT.md` defines the proposed content-cut renderer contract.
