"""裝置 token 表落地權限(技術債 1-3)。

`~/.pocket/device-tokens.json` 每一列都是可直接操作 bridge 的長效憑證(等同
shell 權限)。原版用預設 umask 落地 = 0644,同機任何使用者讀得到;實機確認
過現場就是 0644。守門:寫入一律 0600,舊的寬鬆檔案在下一次寫入時被收緊。
"""
import _isolation  # noqa: F401
import json
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bridge  # noqa: E402


class DeviceTokenStorePermsTest(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.mkdtemp(prefix="devtok-perms-")
        self._orig_dir = bridge._POCKET_DIR
        self._orig_path = bridge._DEVICE_TOKENS_PATH
        bridge._POCKET_DIR = self._dir
        bridge._DEVICE_TOKENS_PATH = os.path.join(self._dir, "device-tokens.json")

    def tearDown(self):
        bridge._POCKET_DIR = self._orig_dir
        bridge._DEVICE_TOKENS_PATH = self._orig_path

    def _mode(self):
        return stat.S_IMODE(os.stat(bridge._DEVICE_TOKENS_PATH).st_mode)

    def test_fresh_write_is_owner_only(self):
        bridge._save_device_tokens({"tok-a": {"name": "iPhone"}})
        self.assertEqual(self._mode(), 0o600)

    def test_existing_loose_file_gets_tightened(self):
        # 現場狀態重現:已經存在一個 0644 的舊檔。
        with open(bridge._DEVICE_TOKENS_PATH, "w", encoding="utf-8") as f:
            json.dump({"tok-old": {}}, f)
        os.chmod(bridge._DEVICE_TOKENS_PATH, 0o644)
        bridge._save_device_tokens({"tok-new": {"name": "iPhone"}})
        self.assertEqual(self._mode(), 0o600)

    def test_contents_still_round_trip(self):
        payload = {"tok-a": {"name": "iPhone", "platform": "ios"}}
        bridge._save_device_tokens(payload)
        with open(bridge._DEVICE_TOKENS_PATH, encoding="utf-8") as f:
            self.assertEqual(json.load(f), payload)

    def test_no_stray_tmp_file_left(self):
        bridge._save_device_tokens({"tok-a": {}})
        self.assertFalse(os.path.exists(bridge._DEVICE_TOKENS_PATH + ".tmp"))


class PairScriptHasNoMasterTokenFallbackTest(unittest.TestCase):
    """pocket-pair.py 不得再把 master token 編進 QR(降級路徑已拔除)。

    純文本斷言:那段降級是「bridge 沒回應」就會走到的最常見路徑,一旦有人
    手癢加回來,這條會紅。
    """

    def test_script_never_embeds_master_token(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "pocket-pair.py")
        with open(path, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn("&token=%s", src,
                         "pocket-pair.py 又把 master token 編進 QR payload 了")
        self.assertIn("不出 QR", src, "拿不到一次性碼時必須拒絕出 QR")


if __name__ == "__main__":
    unittest.main()
