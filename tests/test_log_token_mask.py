"""Token 遮罩 log filter(技術債 1-1)。

uvicorn access log 會照抄整條 request line(含 ?token=<bearer> query)進
bridge.err.log —— 現場已有數百條明文 shell 級 token。bridge 在 uvicorn 的
logger/handler 掛 `_SecretMaskFilter`,token-ish query 值與 Bearer/
Authorization 值一律遮成 ****。這裡用合成 LogRecord 驗遮罩本體與安裝冪等。
"""
import _isolation  # noqa: F401
import logging
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


def _record(msg, args=None):
    return logging.LogRecord(
        name="uvicorn.access", level=logging.INFO, pathname=__file__,
        lineno=1, msg=msg, args=args, exc_info=None)


class SecretMaskTextTest(unittest.TestCase):
    def test_token_query_param(self):
        out = bridge._mask_secrets_text(
            'GET /app/v1/terminal?token=sk-abc123DEF456 HTTP/1.1')
        self.assertNotIn("sk-abc123DEF456", out)
        self.assertIn("token=****", out)

    def test_prefixed_token_keys(self):
        out = bridge._mask_secrets_text(
            "/pair/claim?device_token=aaaa1111&access_token=bbbb2222&x=1")
        self.assertNotIn("aaaa1111", out)
        self.assertNotIn("bbbb2222", out)
        self.assertIn("device_token=****", out)
        self.assertIn("access_token=****", out)
        self.assertIn("x=1", out, "非 token 的 query 不准被遮")

    def test_bearer_value(self):
        out = bridge._mask_secrets_text("Authorization: Bearer sk-live-XYZ.789")
        self.assertNotIn("sk-live-XYZ.789", out)
        self.assertIn("****", out)

    def test_authorization_non_bearer(self):
        out = bridge._mask_secrets_text('authorization="rawsecretvalue"')
        self.assertNotIn("rawsecretvalue", out)

    def test_plain_text_untouched(self):
        s = 'GET /app/v1/sessions HTTP/1.1 200'
        self.assertEqual(bridge._mask_secrets_text(s), s)


class SecretMaskFilterTest(unittest.TestCase):
    def test_uvicorn_access_style_record_args(self):
        """uvicorn.access 的 request line 放在 args,formatter 才拼進訊息。"""
        rec = _record('%s - "%s %s HTTP/%s" %d',
                      ("1.2.3.4:5", "GET", "/terminal?token=SeCrEtToKeN123",
                       "1.1", 101))
        self.assertTrue(bridge._SECRET_MASK_FILTER.filter(rec))
        rendered = logging.Formatter("%(message)s").format(rec)
        self.assertNotIn("SeCrEtToKeN123", rendered)
        self.assertIn("token=****", rendered)
        self.assertIn("GET", rendered)
        self.assertIn("101", rendered)

    def test_msg_string_masked(self):
        rec = _record("WS handshake url=/pty?token=tok_abcdef propagated")
        bridge._SECRET_MASK_FILTER.filter(rec)
        self.assertNotIn("tok_abcdef", rec.getMessage())
        self.assertIn("token=****", rec.getMessage())

    def test_dict_args_masked(self):
        # LogRecord 慣例:mapping args 包成 1-tuple 傳入,init 會拆回 dict。
        rec = _record("auth %(hdr)s", ({"hdr": "Bearer deadbeefcafe1234"},))
        bridge._SECRET_MASK_FILTER.filter(rec)
        self.assertNotIn("deadbeefcafe1234", rec.getMessage())

    def test_never_drops_records(self):
        rec = _record(12345, None)   # 非字串 msg:遮罩跳過,照樣放行
        self.assertTrue(bridge._SECRET_MASK_FILTER.filter(rec))


class FilterInstallTest(unittest.TestCase):
    def test_installed_on_uvicorn_loggers(self):
        for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
            self.assertIn(bridge._SECRET_MASK_FILTER,
                          logging.getLogger(name).filters, name)

    def test_install_idempotent(self):
        bridge._install_secret_mask_filters()
        bridge._install_secret_mask_filters()
        for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
            lg = logging.getLogger(name)
            self.assertEqual(
                sum(1 for f in lg.filters if f is bridge._SECRET_MASK_FILTER),
                1, name)


if __name__ == "__main__":
    unittest.main()
