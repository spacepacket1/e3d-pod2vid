# music_space preset

Music-synced space journey: nebula -> through it -> wormhole -> nebula -> black hole (fall in, speed up, rotate) -> new dimension -> repeat.

- **No AI model.** Audio features (STFT energy, spectral flux, centroid) drive cues; a spring-damper camera sim, procedural wormhole and ray-traced Schwarzschild black hole do the rest. Deterministic per job (seed derived from jobId).
- Entry: `pod2vid_worker.render_music_space` -> `music_space.py AUDIO OUTDIR --plates DIR --res 720 --seed N`.
- Input: `upload` or `url` audio, up to 300 s. Cost ~4x realtime on CPU (720p). Cast worker timeout is raised to 1 h for this preset.
- Deps: numpy, opencv-python-headless, ffmpeg/ffprobe (drawtext needed for the free-tier watermark).
- **Plate pack** (`assets/music_space_plates/`, gitignored, or `MUSIC_SPACE_PLATES_DIR`): >=12 nebula photos. Install it on the server out-of-band. Images are NASA/ESA Hubble and Webb (public domain / not copyrighted by NASA; see SOURCES.txt in the pack). Do not imply NASA endorsement.
- Artifacts: video (mp4), thumbnail, metadata, social_copy, job_manifest. No captions.
