from __future__ import annotations

# (__future__ 依語法必須排最前;隔離閂緊跟在後,仍在任何 repo 模組之前)
import _isolation  # noqa: F401  # 測試隔離閂(2026-08-15 事故防線,見 tests/_isolation.py)

import asyncio
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import _requires

# 這支需要兩樣**機器上的東西**,缺了就誠實跳過(不是紅、也不是假裝通過):
#  · PyYAML —— 用來讀寫 Hermes 的 config.yaml
#  · Hermes agent 安裝 —— bridge 的匯入鏈會拉到 hermes_constants
yaml = _requires.module("yaml", "讀寫 Hermes 的 config.yaml 要用它")
_requires.module("hermes_constants", "本檔驗的是 Hermes 媒體路徑,需要 Hermes 安裝")

from fastapi import HTTPException  # noqa: E402
from starlette.datastructures import Headers, UploadFile  # noqa: E402
from starlette.requests import Request  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))
_TMP = tempfile.mkdtemp(prefix="hermes-media-canon-")
os.environ["HOME"] = _TMP
os.environ.setdefault("POCKET_CANON_DB", os.path.join(_TMP, "canonical.db"))

import bridge  # noqa: E402
import hermes_media  # noqa: E402


def _write_profile(home: Path, *, stt_provider: str = "local") -> None:
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "plugins": {"enabled": [], "disabled": []},
                "stt": {
                    "enabled": True,
                    "provider": stt_provider,
                    "local": {"model": "base"},
                },
                "ocr": {"enabled": False, "provider": "none"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )


class TestHermesMediaSettings(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="hermes-media-profile-"))
        self.home = self.root / "home"
        _write_profile(self.home)

    def test_update_writes_only_hermes_profile_config(self):
        result = hermes_media.update_settings(
            self.home,
            {
                "stt": {
                    "provider": "siege",
                    "siege": {
                        "base_url": "http://siege.test:8081/v1",
                        "model": "whisper-1",
                    },
                },
                "ocr": {
                    "enabled": True,
                    "provider": "siege",
                    "siege": {"base_url": "http://siege.test:8083"},
                },
            },
        )

        raw = yaml.safe_load((self.home / "config.yaml").read_text())
        self.assertEqual(raw["stt"]["provider"], "siege")
        self.assertEqual(raw["ocr"]["provider"], "siege")
        self.assertIn("hermes-siege", raw["plugins"]["enabled"])
        self.assertEqual(result["stt"]["provider"], "siege")
        self.assertEqual(result["ocr"]["provider"], "siege")
        self.assertNotIn("api_key", str(result))

    def test_invalid_endpoint_is_rejected_without_writing(self):
        before = (self.home / "config.yaml").read_text()
        with self.assertRaises(hermes_media.HermesMediaError):
            hermes_media.update_settings(
                self.home,
                {
                    "stt": {
                        "provider": "siege",
                        "siege": {"base_url": "file:///etc/passwd"},
                    }
                },
            )
        self.assertEqual((self.home / "config.yaml").read_text(), before)

    def test_profile_settings_are_isolated(self):
        other = self.root / "other"
        _write_profile(other)
        hermes_media.update_settings(
            self.home,
            {"stt": {"provider": "siege"}},
        )

        other_raw = yaml.safe_load((other / "config.yaml").read_text())
        self.assertEqual(other_raw["stt"]["provider"], "local")

    def test_load_plugin_uses_hermes_directory_plugin_manager(self):
        api = types.SimpleNamespace(
            ensure_stt_registered=lambda: None,
            request_options=lambda **_kwargs: None,
            ocr_document=lambda *_args, **_kwargs: {},
            get_media_capabilities=lambda **_kwargs: {},
        )
        loaded = types.SimpleNamespace(
            enabled=True,
            module=types.SimpleNamespace(hermes_siege=api),
        )

        class FakeManager:
            _plugins = {"hermes-siege": loaded}

            def discover_and_load(self, force=False):
                return None

        plugins_module = types.ModuleType("hermes_cli.plugins")
        plugins_module.get_plugin_manager = lambda: FakeManager()
        hermes_media._load_plugin.cache_clear()
        try:
            with mock.patch.dict(
                sys.modules,
                {
                    "hermes_siege": None,
                    "hermes_cli.plugins": plugins_module,
                },
            ):
                self.assertIs(hermes_media._load_plugin(), api)
        finally:
            hermes_media._load_plugin.cache_clear()


class TestBridgeHermesDelegation(unittest.TestCase):
    def test_voice_transcription_delegates_to_hermes(self):
        with mock.patch.object(
            bridge.hermes_media,
            "transcribe_audio",
            return_value={
                "success": True,
                "provider": "siege",
                "transcript": "delegated transcript",
            },
        ) as call:
            result = bridge._transcribe(
                "/tmp/voice.m4a", "/tmp/profile", "zh-Hant"
            )

        self.assertEqual(result, "delegated transcript")
        call.assert_called_once_with(
            "/tmp/profile", "/tmp/voice.m4a", locale="zh-Hant"
        )

    def test_image_ocr_delegates_to_hermes(self):
        with mock.patch.object(
            bridge.hermes_media,
            "ocr_document",
            return_value={
                "success": True,
                "provider": "siege",
                "text": "receipt total 42",
            },
        ) as call:
            result = asyncio.run(
                bridge._ocr_image("/tmp/receipt.png", "/tmp/profile")
            )

        self.assertEqual(result, "receipt total 42")
        call.assert_called_once_with("/tmp/profile", "/tmp/receipt.png")

    def test_media_routes_are_registered(self):
        paths = {route.path for route in bridge.app.routes}
        self.assertIn("/app/v2/hermes/media-capabilities", paths)
        self.assertIn("/app/v2/hermes/media-settings", paths)
        self.assertIn("/v1/audio/transcriptions", paths)


class TestOpenAIAudioTranscriptions(unittest.TestCase):
    """OpenAI 相容 STT 口(/v1/audio/transcriptions,Open WebUI 的語音輸入)。

    契約源自 2026-07-24 的 feat/openai-audio-transcriptions 分支:端點只選
    Hermes profile,provider/模型/憑證全留在 profile 的 config 與 secret
    scope;限流、格式與錯誤碼照 docs/APP_BRIDGE_CONTRACT.md。
    """

    @staticmethod
    def _request():
        token = f"Bearer {bridge.BRIDGE_TOKEN}".encode()
        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/v1/audio/transcriptions",
                "headers": [(b"authorization", token)],
            }
        )

    @staticmethod
    def _upload(data: bytes = b"voice-bytes", filename: str = "voice.ogg",
                content_type: str = "audio/ogg"):
        return UploadFile(
            io.BytesIO(data),
            filename=filename,
            headers=Headers({"content-type": content_type}),
        )

    def _call(self, upload, *, model="main", language="", response_format="json"):
        return asyncio.run(
            bridge.audio_transcriptions(
                self._request(),
                upload,
                model=model,
                language=language,
                response_format=response_format,
            )
        )

    def test_capabilities_advertise_endpoint(self):
        capabilities = asyncio.run(bridge.capabilities(self._request()))
        self.assertIn("openai_audio_transcriptions", capabilities["features"])
        self.assertIn("/v1/audio/transcriptions", capabilities["endpoints"])

    def test_language_hints_are_forwarded_to_stt_provider(self):
        # ISO-639-1 hint 從端點原樣進 hermes_media;不在表上的 locale 會被
        # 映成 "" 而安靜地變自動偵測,所以常用語言必須在表上。
        self.assertEqual(hermes_media._LOCALE_LANGUAGE["th"], "th")
        self.assertEqual(hermes_media._LOCALE_LANGUAGE["ja"], "ja")
        self.assertEqual(hermes_media._LOCALE_LANGUAGE["ar"], "ar")

    def test_transcription_uses_selected_hermes_profile(self):
        with mock.patch.object(
            bridge,
            "_transcribe",
            return_value="delegated transcript",
        ) as call:
            response = self._call(self._upload(), model="main", language="zh")

        self.assertEqual(json.loads(response.body), {"text": "delegated transcript"})
        path, home, language = call.call_args.args
        self.assertEqual(home, bridge.home_for("main"))
        self.assertEqual(language, "zh")
        self.assertFalse(Path(path).exists())  # 轉完即刪,不留音檔

    def test_text_response_format_returns_plain_text(self):
        with mock.patch.object(bridge, "_transcribe", return_value="plain words"):
            response = self._call(self._upload(), response_format="text")
        self.assertEqual(response.body.decode(), "plain words")
        self.assertTrue(response.media_type.startswith("text/plain"))

    def test_rejects_unknown_profile(self):
        with self.assertRaises(HTTPException) as raised:
            self._call(self._upload(), model="no-such-profile")
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.code, "UNKNOWN_HERMES_PROFILE")

    def test_rejects_unsupported_response_format(self):
        with self.assertRaises(HTTPException) as raised:
            self._call(self._upload(), response_format="verbose_json")
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.code, "UNSUPPORTED_RESPONSE_FORMAT")

    def test_rejects_unsupported_audio_format(self):
        upload = self._upload(filename="notes.txt", content_type="text/plain")
        with self.assertRaises(HTTPException) as raised:
            self._call(upload)
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.code, "UNSUPPORTED_AUDIO_FORMAT")

    def test_rejects_empty_audio(self):
        with self.assertRaises(HTTPException) as raised:
            self._call(self._upload(data=b""))
        self.assertEqual(raised.exception.status_code, 400)
        self.assertEqual(raised.exception.code, "EMPTY_AUDIO")

    def test_enforces_streamed_size_limit(self):
        upload = self._upload(data=b"12345")
        with (
            mock.patch.object(bridge, "_STT_UPLOAD_MAX_BYTES", 4),
            self.assertRaises(HTTPException) as raised,
        ):
            self._call(upload)
        self.assertEqual(raised.exception.status_code, 413)
        self.assertEqual(raised.exception.code, "STT_FILE_TOO_LARGE")

    def test_failed_transcription_returns_502(self):
        with (
            mock.patch.object(bridge, "_transcribe", return_value=""),
            self.assertRaises(HTTPException) as raised,
        ):
            self._call(self._upload())
        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(raised.exception.code, "HERMES_STT_FAILED")

    def test_flag_off_returns_403_and_drops_capability(self):
        with mock.patch.dict(os.environ, {"POCKET_OPENAI_STT_ENABLED": "0"}):
            with self.assertRaises(HTTPException) as raised:
                self._call(self._upload())
            self.assertEqual(raised.exception.status_code, 403)
            self.assertEqual(raised.exception.code, "OPENAI_STT_DISABLED")
            capabilities = asyncio.run(bridge.capabilities(self._request()))
            self.assertNotIn("openai_audio_transcriptions",
                             capabilities["features"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
