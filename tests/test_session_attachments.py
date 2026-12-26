import _isolation  # noqa: F401
import io
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bridge
import media_artifacts
from fastapi.testclient import TestClient


class SessionAttachmentsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.media = media_artifacts.MediaArtifactStore(root / "archive", safe_roots=[str(root)])
        self.path = root / "campaign.zip"
        with zipfile.ZipFile(self.path, "w") as archive:
            archive.writestr("CAPTIONS.md", "# Pocket campaign")
        self.data = self.path.read_bytes()
        self.item = self.media.capture_path("codex:a", str(self.path))
        self.other = self.media.capture_path("codex:b", str(self.path))
        hidden = root / "tool-only.zip"
        hidden.write_bytes(self.data)
        self.hidden = self.media.capture_path("codex:a", str(hidden))
        self.cards = {"a": {"role": "agent", "kind": "text", "body": {
            "text": "Download campaign", "attachments": [self.item]}}}
        self.store = SimpleNamespace(cards=self.cards)
        self.token = "test-attachment-browser"
        self.h = {"Authorization": "Bearer " + self.token}
        values = {
            "_DEVICE_TOKENS": {self.token: {"scope": bridge.CONSOLE_REMOTE_SCOPE,
                "expires": time.time() + 600, "created": time.time(), "last_seen": time.time()}},
            "_CONSOLE_GRANTS": {bridge._console_grant_key(self.token): (time.monotonic(), {
                "codex:a": ({"replay"}, None, {}, False, None)})},
            "_media_store": lambda: self.media,
            "_v2_card_store": AsyncMock(return_value=self.store),
            "_console_uses_relay_policy": lambda: False,
            "_save_device_tokens": lambda *_: None,
        }
        for key, value in values.items():
            p = patch.object(bridge, key, value)
            p.start()
            self.addCleanup(p.stop)
        self.web = TestClient(bridge.app)
        self.addCleanup(self.web.close)

    def get(self, mid=None, sid="codex:a", headers=None):
        return self.web.get("/app/v2/sessions/" + sid + "/attachments",
                            params={"media_id": mid or self.item["media_id"]},
                            headers=self.h if headers is None else headers)

    def test_download_exact_archived_zip_after_original_removed(self):
        self.path.unlink()
        r = self.get()
        self.assertEqual(r.status_code, 200, r.text[:100])
        self.assertEqual(r.content, self.data)
        self.assertIsNone(zipfile.ZipFile(io.BytesIO(r.content)).testzip())
        self.assertEqual(r.headers["content-type"], "application/zip")
        self.assertIn('attachment; filename="campaign.zip"', r.headers["content-disposition"])
        self.assertEqual(r.headers["cache-control"], "no-store")
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")

    def test_global_artifact_and_raw_inventory_still_forbidden(self):
        for url in ("/app/v2/artifacts/" + self.item["media_id"], "/app/v2/sessions/codex:a/media"):
            self.assertEqual(self.web.get(url, headers=self.h).status_code, 403)

    def test_cross_session_and_undelivered_inventory_denied(self):
        self.assertEqual(self.get(sid="codex:b").status_code, 403)
        self.assertEqual(self.get(self.other["media_id"]).status_code, 404)
        self.assertEqual(self.get(self.hidden["media_id"]).status_code, 404)

    def test_forged_attachment_cannot_cross_archive_session(self):
        self.cards["a"]["body"]["attachments"].append(self.other)
        self.assertEqual(self.get(self.other["media_id"]).status_code, 404)

    def test_removed_card_revokes_access(self):
        self.cards.clear()
        self.assertEqual(self.get().status_code, 404)

    def test_path_or_url_cannot_trigger_capture(self):
        with patch.object(self.media, "capture_path", side_effect=AssertionError("must not capture")):
            for value in (str(self.path), "../../etc/passwd", "https://example.test/private.zip"):
                self.assertEqual(self.get(value).status_code, 404)

    def test_no_auth_expired_token_and_revoked_device(self):
        self.assertEqual(self.get(headers={}).status_code, 401)
        bridge._DEVICE_TOKENS[self.token]["expires"] = 0
        self.assertEqual(self.get().status_code, 401)
        bridge._DEVICE_TOKENS.clear()
        self.assertEqual(self.get().status_code, 401)

    def test_expired_grant_and_missing_replay_capability(self):
        key = bridge._console_grant_key(self.token)
        bridge._CONSOLE_GRANTS[key] = (0, {"codex:a": ({"replay"},)})
        self.assertEqual(self.get().status_code, 403)
        bridge._CONSOLE_GRANTS[key] = (time.monotonic(), {"codex:a": ({"input"},)})
        self.assertEqual(self.get().status_code, 403)

    def test_wrong_relay_host_denied(self):
        bridge._DEVICE_TOKENS[self.token]["relay_host"] = "owner.example.test"
        with patch.object(bridge, "_console_relay_request_ok", return_value=False):
            self.assertEqual(self.get().status_code, 403)

    def test_unavailable_archive_denied(self):
        Path(self.media.open_media(self.item["media_id"])[0]).unlink()
        self.assertEqual(self.get().status_code, 404)

    def test_non_remote_client_uses_same_route(self):
        self.assertEqual(self.get(headers={"Authorization": "Bearer " + bridge.BRIDGE_TOKEN}).status_code, 200)

    def test_delegation_uses_store_media_session_identity(self):
        self.store.media_session_id = "codex:a"
        bridge._CONSOLE_GRANTS[bridge._console_grant_key(self.token)] = (time.monotonic(), {
            "delegation:work": ({"replay"}, None, {}, False, None)})
        self.assertEqual(self.get(sid="delegation:work").status_code, 200)


if __name__ == "__main__":
    unittest.main()
