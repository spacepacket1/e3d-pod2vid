import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pod2vid_worker import (  # noqa: E402
    SCHEMA_VERSION,
    WorkerError,
    backdrop_mode,
    resolve_required_env,
    run_job_manifest,
    validate_manifest,
)


class ClipsWorkerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.storage = self.base / "storage"
        self.uploads = self.base / "uploads"
        self.uploads.mkdir()
        patcher = mock.patch.dict(os.environ, {"POD2VID_STORAGE_DIR": str(self.storage), "CAST_UPLOAD_DIR": str(self.uploads)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clip_path = self.uploads / "cast_upload_abc.mp4"
        self.clip_path.write_bytes(b"x")

    def manifest(self, **options):
        m = {
            "kind": "cast_job", "version": SCHEMA_VERSION, "jobId": "pod2vid_job_clips", "mode": "render",
            "preset": "short", "tier": "starter", "retentionHours": 6, "dryRun": True,
            "input": {"kind": "transcript", "text": "Host: Hello world.\nGuest: Testing clips."},
            "options": {"subtitleStyle": "bold_mobile", "generateThumbnail": False, "brandEndCard": True, "archiveToIpfs": False,
                        "backdrop": "clips", "clips": [{"path": str(self.clip_path), "label": "muscle-up", "durationSeconds": 12.0}]},
            "brandKit": {"endCard": True, "watermarkMode": "tier_default"},
            "platformMetadata": {"platforms": ["youtube"]},
        }
        m["options"].update(options)
        return m

    def rejected(self, manifest):
        with self.assertRaises(WorkerError) as ctx:
            validate_manifest(manifest)
        self.assertEqual(ctx.exception.code, "ERR_MANIFEST_VALIDATION")
        return ctx.exception

    def test_backdrop_mode_knows_clips(self):
        self.assertEqual(backdrop_mode(self.manifest()), "clips")

    def test_valid_clips_manifest_passes(self):
        validate_manifest(self.manifest())

    def test_clips_are_required_when_backdrop_is_clips(self):
        for bad in (None, [], "x"):
            self.assertIn("clips", self.rejected(self.manifest(clips=bad)).safe_message.lower())

    def test_other_backdrops_ignore_a_clips_field(self):
        validate_manifest(self.manifest(backdrop="stock", clips="junk"))

    def test_path_outside_uploads_is_refused_with_a_customer_message(self):
        outside = self.base / "elsewhere.mp4"
        outside.write_bytes(b"x")
        error = self.rejected(self.manifest(clips=[{"path": str(outside), "label": "x", "durationSeconds": 5}]))
        self.assertIn("outside the uploads directory", error.safe_message)
        self.assertNotIn(str(self.base), error.safe_message)

    def test_no_uploads_directory_fails_closed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CAST_UPLOAD_DIR", None)
            os.environ.pop("CAST_STORAGE_DIR", None)
            self.rejected(self.manifest())

    def test_storage_dir_default_matches_the_cast_worker_layout(self):
        os.environ.pop("CAST_UPLOAD_DIR", None)
        with mock.patch.dict(os.environ, {"CAST_STORAGE_DIR": str(self.base)}):
            validate_manifest(self.manifest())

    def test_music_preset_refuses_clips(self):
        manifest = self.manifest()
        manifest["preset"] = "music_space"
        self.assertIn("music video", self.rejected(manifest).safe_message)

    def test_revision_jobs_are_not_checked_for_clips(self):
        manifest = self.manifest(clips=None)
        manifest["mode"] = "revision"
        manifest["parentJobId"] = "cast_job_parent"
        manifest["revision"] = {"type": "subtitle_style"}
        try:
            validate_manifest(manifest)
        except WorkerError as error:
            self.assertNotIn("clips", str(error).lower())

    def test_required_env_drops_pexels_but_keeps_the_ai_keys(self):
        manifest = self.manifest()
        manifest["dryRun"] = False
        needed = resolve_required_env(manifest)
        self.assertNotIn("PEXELS_API_KEY", needed)
        self.assertIn("OPENAI_API_KEY", needed)
        self.assertIn("CLAUDE_API_KEY", needed)
        manifest["options"]["backdrop"] = "stock"
        self.assertIn("PEXELS_API_KEY", resolve_required_env(manifest))

    def test_dry_run_completes_and_does_not_need_the_clip_files(self):
        gone = self.uploads / "cast_upload_gone.mp4"
        manifest = self.manifest(clips=[{"path": str(gone), "label": "sled push", "durationSeconds": 8}])
        path = self.base / "m.json"
        path.write_text(json.dumps(manifest))
        run_job_manifest(str(path))
        result = json.loads((self.storage / "jobs" / manifest["jobId"] / "result.json").read_text())
        self.assertEqual(result["status"], "succeeded")

    def test_real_render_hands_the_clips_to_the_pipeline_by_file(self):
        audio = self.base / "input.mp3"
        audio.write_bytes(b"audio")
        manifest = self.manifest()
        manifest["dryRun"] = False
        manifest["preset"] = "youtube"
        manifest["input"] = {"kind": "upload", "path": str(audio)}
        out = self.storage / "jobs" / manifest["jobId"] / "work"
        out.mkdir(parents=True, exist_ok=True)
        (out / "pipeline-output.mp4").write_bytes(b"video")
        (out / "pipeline-output.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nTest\n")
        path = self.base / "m.json"
        path.write_text(json.dumps(manifest))
        with mock.patch("pod2vid_worker.validate_environment"), mock.patch("pod2vid_worker.run_subprocess") as run_subprocess, \
                mock.patch("pod2vid_worker.apply_branding", side_effect=lambda m, source, paths: source):
            run_job_manifest(str(path))
        env = run_subprocess.call_args_list[0].kwargs["env"]
        self.assertEqual(env["BROLL_PROVIDER"], "clips")
        self.assertEqual(env["CAST_UPLOAD_DIR"], str(self.uploads))
        self.assertIn("BACKDROP_SEED", env)
        handed = json.loads(Path(env["CLIPS_MANIFEST"]).read_text())
        self.assertEqual(handed, [{"path": str(self.clip_path), "label": "muscle-up", "durationSeconds": 12.0}])
        self.assertTrue(Path(env["CLIPS_MANIFEST"]).resolve().is_relative_to(self.storage.resolve()))


if __name__ == "__main__":
    unittest.main()
