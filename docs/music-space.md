# music_space preset

Music-synced space journey: nebula -> through it -> wormhole -> nebula -> black hole (fall in, speed up, rotate) -> new dimension -> repeat.

- **No AI model.** Audio features (STFT energy, spectral flux, centroid) drive cues; a spring-damper camera sim, procedural wormhole and ray-traced Schwarzschild black hole do the rest. Deterministic per job (seed derived from jobId).
- Entry: `pod2vid_worker.render_music_space` -> `music_space.py AUDIO OUTDIR --plates DIR --res 720 --seed N`.
- Input: `upload` or `url` audio, up to `CAST_MUSIC_MAX_SECONDS` (default 60 s; set the same value for the Cast API and this worker). Cost ~4x realtime on a fast desktop core and ~35x on the shared production box, so keep the cap low until there is dedicated capacity. Cast worker timeout is raised to 1 h for this preset.
- Deps: numpy, opencv-python-headless, ffmpeg/ffprobe (drawtext needed for the free-tier watermark).
- **Plate pack** (`assets/music_space_plates/`, gitignored, or `MUSIC_SPACE_PLATES_DIR`): >=12 nebula photos. Install it on the server out-of-band. Images are NASA/ESA Hubble and Webb (public domain / not copyrighted by NASA; see SOURCES.txt in the pack). Do not imply NASA endorsement.
- Artifacts: video (mp4), thumbnail, metadata, social_copy, job_manifest. No captions.

## Transcript videos with the same images (`options.backdrop = "nasa"`)

`pod2vid.py` accepts `BROLL_PROVIDER=nasa`: instead of Claude-written Pexels queries, each segment gets one image from the plate pack (seeded order, no repeats until the pack is used up) as a slow push-in clip, slightly darkened so captions stay readable. The worker sets this when the job manifest has `options.backdrop == "nasa"` (Cast API option `backdrop: "stock" | "nasa"`), passes `NASA_PLATES_DIR` (= `MUSIC_SPACE_PLATES_DIR` or the default pack) and a per-job `BACKDROP_SEED`, and then only needs OpenAI (TTS) and, for audio inputs, AssemblyAI keys, not Pexels or Claude.
