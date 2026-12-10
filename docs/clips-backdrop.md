# Your own clips (`options.backdrop = "clips"`)

Spec: `docs/specs/05-your-clips.md` in e3d-cast. The e3d-cast server turns each upload into a proxy mp4 (preset frame size, audio stripped) and the manifest carries

```json
"options": { "backdrop": "clips",
             "clips": [ { "path": "/abs/path/in/uploads/proxy.mp4", "label": "muscle-up", "durationSeconds": 12.4 } ] }
```

- 1 to 10 clips; label 1 to 60 characters with no control characters; `durationSeconds` above 0 and at most 60.
- Every `path` must be an absolute `.mp4` that resolves (symlinks followed) inside `CAST_UPLOAD_DIR`. If that variable is not set the worker falls back to `$CAST_STORAGE_DIR/uploads`; with neither set the job is refused. The error text shown to the customer never contains a path.
- Not allowed for the `music_space` preset. Revision jobs ignore it.
- `clips_backdrop.py` holds the rules. The worker validates at job start (files must exist unless `dryRun`), writes the checked list to `work/clips.json`, and runs `pod2vid.py` with `BROLL_PROVIDER=clips`, `CLIPS_MANIFEST`, `CAST_UPLOAD_DIR` and `BACKDROP_SEED`.
- Matching: `claude-haiku-5-5` gets only the labels and the script lines as JSON text inside `<clips>` and `<lines>` tags and must return a JSON array with one clip number per line. The reply is untrusted: only integers in range are kept, anything else (or any error, or no key) falls back to upload order. With at least as many lines as clips, every clip is used at least once.
- Cutting: a line shorter than its clip starts at a deterministic offset (seeded by `BACKDROP_SEED`) that keeps the whole line inside the clip; a line as long as the clip or longer starts at 0 and the clip loops. Clip audio is never used.
- Keys: needs the same OpenAI (TTS) and Claude keys as any transcript video, and AssemblyAI for audio inputs; it does not need Pexels.

Tests: `tests/test_clips_backdrop.py` (rules, matching fallbacks, cut planning, and an end-to-end render of synthetic ffmpeg clips with a stub matcher that checks which clip is on screen for each line) and `tests/test_clips_worker.py` (manifest validation, env, dry run).
