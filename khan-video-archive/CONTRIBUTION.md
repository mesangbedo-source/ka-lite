# Contribution and provenance notes

> **Status in this repository:** this is the original contribution/provenance
> note for the Khan Academy archival toolkit, preserved with the packaged
> service. The toolkit is published in the owner's KA Lite maintenance fork
> under `khan-video-archive/`; nothing here is an upstream Learning Equality
> submission. The packaged version adds the generic installer, systemd unit,
> and publish tests, so the test count below is historical (the current suite
> has 130 tests, 18 of which skip without a curriculum database).

# Contribution notes — Khan Academy archival toolkit

This file exists so the work can be handed upstream cleanly **if and when** the
owner approves a submission. Nothing has been submitted. No pull request, issue
or public branch was created by this task.

## AI generation disclosure

This toolkit was written with AI assistance.

* **Tool:** the `pi` coding agent (`PI_PROVIDER=deepseek`,
  `PI_MODEL=deepseek-v4.1-flash`), running as an autonomous agentic session.
* **What the AI did:** wrote the code in `tools/ka_archive/`, the tests, the
  documentation, and executed the download/export pipeline against this
  installation. It also diagnosed and fixed four defects it had introduced
  (invalid `yt-dlp` flag, glob-metacharacter bug in YouTube-id lookups, a
  missing explicit ffmpeg muxer for `.part` files, and state writes going to
  the read-only content connection).
* **What the AI did not do:** decide licensing, publish anything, modify the
  KA Lite application source, or alter the recovered curriculum database.
* **Human review status:** every claim in `ARCHIVE-REPORT.md` is reproducible
  from the committed scripts and the manifests; the counts were machine-checked
  against the database rather than asserted.

Per the Learning Equality organisation guidance ("DEEP": Disclose, Engage
critically, Edit, …), this disclosure is intended to be pasted verbatim into
any future issue or PR body rather than summarised.

## Upstream policy check

The owner's standing policy record is
`/opt/ka-lite/contributions/KA-LITE-UPSTREAM-POLICY-REVIEW.md` (review date
2026-10-24). Its conclusions still apply:

* Generative AI use is **permitted**, subject to explicit disclosure.
* Learning Equality requires **issue assignment before a pull request**; there
  were 0 open `help wanted` / `good first issue` issues in
  `learningequality/ka-lite` at review time.
* KA Lite is absent from the organisation's `COMMUNITY_REPOS` list, so
  automated `/assign` does not apply to it.

**Therefore:** the correct next step is a documented issue, not a PR, and only
after the owner's explicit approval. This task did neither.

Also relevant: the archival download/export utilities are *not* KA Lite
application code. They belong in the owner's reference fork or a standalone
repository, and they must never carry video payloads or credentials into Git.

## Validated runtime environment

```
host:      ryzen
uname -r:  7.3.0-ryzen5950x
uname -a:  Linux ryzen 7.3.0-ryzen5950x #1 SMP PREEMPT_DYNAMIC Wed Oct 21 20:01:44 EDT 2026 x86_64
distro:    Linux Mint 22.3 (Zena), Ubuntu 24.04 base
python:    3.13.9
yt-dlp:    2026.08.30.232658
ffmpeg:    6.1.1-3ubuntu5
ffprobe:   6.1.1-3ubuntu5
docker:    29.1.3
compose:   2.40.3
ka-lite:   0.17.5 (image ka-lite:0.17.5, python 2.7.18, django 1.5.12)
chromium:  156.0.8078.47 (headless playback validation)
```

## Tests

```bash
cd tools
python3 -m unittest discover -s tests -v     # 48 tests, all pass
```

Coverage:

| test class | what it pins down |
| --- | --- |
| `TestNaming` | no spaces / no forbidden characters, apostrophes preserved, UTF-8 byte truncation on a character boundary, `NNNNN_Title_[ID].ext` shape, index stability when a title changes, deterministic and case-insensitive folder collision handling |
| `TestExportPolicy` | the copy / remux / remux-audio / transcode decision table, high-bit-depth handling, `+faststart` and explicit `-f mp4` always present, "existing export is not kept when worse" quality gate |
| `TestGlobalIndex` | 11,235 references and 8,033 unique ids, dense index 1…8033, determinism across rebuilds, one index per video across references, exact match against the recovered tree artefact, valid YouTube ids, grammar scope uses global (non-local) numbering |
| `TestFrozenIndex` | the frozen CSV/JSON pair is internally consistent and still matches the database SHA-256 |
| `TestPriorityMapping` | every top-level branch maps to the right priority tier, Computing counts as Science, Africa detection rejects region-list topics, Africa outranks lower tiers |
| `TestCapacity` | the "greater of 5% or 100 GiB" reserve rule, owner override, merge headroom, per-filesystem independence, btrfs zero-inode handling |
| `TestUpgradeDecision` | never downgrade, starved high-resolution retention, same-resolution bitrate threshold, compatibility replacement, first export |
| `TestWorkerLock` | a second worker instance is refused while the first holds the lock |
| `TestQueueOrdering` | runnable entries are ordered `(priority, global_index)`, finished/unavailable work is excluded, the queue covers every indexed video |

End-to-end validation performed on this installation (not part of the unit
tests, because it needs network and the running service):

* 48 unit tests pass.
* Upgrade path validated in a sandbox: inferior incumbent replaced, superior
  incumbent retained, verification failure rolled back byte-for-byte.
* Upgrade path validated in production on real exports: a deliberately
  downgraded 480p file was replaced by a verified 1080p export; a simulated
  verification failure rolled back byte-identically; the normal re-run then
  restored 1080p and a full decode passed.
* Worker halted cleanly on the storage reserve (exit 3) with the capacity
  report written, instead of starting a download it could not finish.
* `sha256sum -c` over 121 canonical files: clean.
* `ffmpeg -xerror` full decode of all 123 files in the KA Lite content
  directory: 0 failures.
* `ffprobe` of all 121 exports: 121/121 H.264.
* Headless Chromium playback of a sample of 8 lessons spanning every export
  method and every resolution tier: 8/8 reached `readyState=4` with
  `currentTime` advancing, at source resolution.
* KA Lite's own `videoscan` annotation: 121/121 exported lessons reported
  `available=1, files_complete=1`.

## Compatibility limitations (be honest about these)

1. **KA Lite 0.17.5 only.** The export targets the legacy player
   (MP4/H.264/AAC/`yuv420p`/faststart). Kolibri is not addressed.
2. **YouTube is a moving target.** Re-downloading any lesson later will
   generally produce a different file, so `sha256sums.txt` pins the *current*
   archive. Never overwrite a published file to "refresh" it.
3. **One lesson is unrecoverable.** `fpt4WW3EUxY` is reported unavailable by
   YouTube. Its global index `06710` is retained; the gap is intentional.
4. **Resolution is source-limited.** 3 lessons exist only at 470p and 39 at
   720p on YouTube. No upscaling is performed; a 470p lesson is 470p because
   that is all the source offers.
5. **Privileged steps assume group-level Docker access.** `/opt/ka-lite/content`
   is root-owned and the owning user has no passwordless sudo, so publishing
   exports and running `videoscan` use a throwaway `ka-lite:0.17.5` container.
   A plain `sudo` deployment should replace `export.publish()` and
   `export.scan_kalite()` with direct `mv`/`chown` and
   `kalite manage videoscan` calls.
6. **The `attribution`/licensing of the content is not settled by this
   toolkit.** See `Khan-Academy-Archive/metadata/TORRENT-PREPARATION.md`.
7. **Helper containers must not use the service image.** KA Lite is supervised
   by `docker compose up --abort-on-container-exit`; a throw-away container
   from the same `ka-lite:0.17.5` image is multiplexed into that compose stream,
   so its exit aborts and removes the whole KA Lite stack. This was observed
   twice (2026-10-25 01:24 and 02:41 UTC) while publishing exports. The pipeline
   now defaults `KA_HELPER_IMAGE` to `alpine:latest` and refuses `ka-lite:*`
   images outright. Anyone extending this toolkit must keep that separation.
8. **Privileged steps still assume Docker access.** Any deployment with plain
   `sudo` should replace `export.publish()`, `export.backup_legacy_exports()`
   and `upgrade._docker()` with direct `mv`/`chown` calls.
9. **Duplicate-reference materialisation is untested in production.** The
   English Grammar scope contains zero duplicated YouTube ids (0 of 122), so
   the "one canonical download, one global index" mechanism was never
   exercised on a real duplicate. It is covered by design and by the
   `TestGlobalIndex` single-index assertion, not by a live case.

## Suggested issue text (for later, with approval)

> **Proposal: reusable archival toolkit for KA Lite content libraries**
>
> KA Lite installations with recovered `content_khan_en.sqlite` databases
> currently have no supported way to rebuild a curriculum-organised,
> highest-quality video archive, or to regenerate legacy-compatible MP4s from
> it. I have written a small, subject-agnostic toolkit (`yt-dlp` + `ffmpeg`)
> that:
>
> * derives a permanent five-digit global index from the database's own
>   `sort_order` traversal, so numbering never changes between runs;
> * selects a subject by authoritative topic classification and records every
>   exclusion instead of broadening scope;
> * downloads best-available source media without a resolution cap, preserving
>   the container `yt-dlp` produces;
> * exports H.264/AAC MP4s for the legacy player with a
>   copy/remux/transcode decision table, and validates them with `ffprobe`;
> * emits VLC playlists, manifests and checksums.
>
> It is tested on Linux Mint 22.3, kernel `7.3.0-ryzen5950x`, Python 3.13.9,
> yt-dlp 2026.08.30.232658, FFmpeg 6.1.1, against KA Lite 0.17.5.
> AI-generated: yes — see the disclosure below.
>
> I am not opening a pull request; I would like to know whether this belongs
> in the KA Lite docs, in `ka-lite-static` tooling, or elsewhere.
