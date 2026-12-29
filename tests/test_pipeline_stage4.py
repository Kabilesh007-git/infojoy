"""Unit tests for Stage 4 — Resource Reference Validator."""

from __future__ import annotations

import unittest

from download_engine.errors import DownloadEngineError, DownloadErrorCode
from download_engine.pipeline.stage_4 import ResourceReferenceStage

_ALLOW = lambda url, resolve_dns=False: (True, None)


class TestStage4(unittest.TestCase):
    def test_valid_authorized_reference(self):
        stage = ResourceReferenceStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        res = stage.run("http://127.0.0.1:9000/media/sample.mp4")
        self.assertEqual(res.status, "completed")
        self.assertEqual(res.next_resource, "sample.mp4")
        self.assertEqual(res.metadata["reference_id"], "sample.mp4")

    def test_rejects_bare_numeric_id_without_authorization(self):
        stage = ResourceReferenceStage(allowed_hosts={"127.0.0.1"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run("http://127.0.0.1:9000/104773")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.INVALID_RESOURCE_REFERENCE)

    def test_rejects_disallowed_host(self):
        stage = ResourceReferenceStage(allowed_hosts={"allowed.example"}, resolve_dns=False, url_validator=_ALLOW)
        with self.assertRaises(DownloadEngineError) as ctx:
            stage.run("https://untrusted.example/video.mp4")
        self.assertEqual(ctx.exception.code, DownloadErrorCode.SSRF_BLOCKED)


if __name__ == "__main__":
    unittest.main()
