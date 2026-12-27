# coding: utf-8

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.software_update import (
    CHECKSUM_ASSET,
    INSTALLER_ASSET,
    ReleaseInfo,
    UpdateCheckError,
    check_for_update,
    is_installed,
    load_release_info,
)


class FakeResponse:
    def __init__(self, final_url: str):
        self.final_url = final_url

    def geturl(self):
        return self.final_url

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class SoftwareUpdateTests(unittest.TestCase):
    def test_source_checkout_does_not_opt_into_self_update(self):
        with tempfile.TemporaryDirectory() as directory:
            info = load_release_info(Path(directory))
        self.assertEqual(info.source, "source")
        self.assertFalse(info.update_enabled)

    def test_release_manifest_and_installed_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "release.json").write_text('{"repository":"owner/repo","tag":"v2.6.4"}', encoding="utf-8")
            (root / "installation.json").write_text("{}", encoding="utf-8")
            info = load_release_info(root)
            self.assertEqual(info.repository, "owner/repo")
            self.assertEqual(info.tag, "v2.6.4")
            self.assertTrue(is_installed(root))

    def test_same_tag_reports_no_update(self):
        response = FakeResponse("https://github.com/owner/repo/releases/tag/v2.6.4")
        with patch("core.software_update.urlopen", return_value=response):
            self.assertIsNone(check_for_update(ReleaseInfo("owner/repo", "v2.6.4", "release")))

    def test_new_release_uses_web_redirect_and_fixed_asset_names(self):
        response = FakeResponse("https://github.com/owner/repo/releases/tag/v2.6.5")
        with patch("core.software_update.urlopen", return_value=response) as mocked:
            candidate = check_for_update(ReleaseInfo("owner/repo", "v2.6.4", "release"))
        requested = mocked.call_args.args[0].full_url
        self.assertEqual(requested, "https://github.com/owner/repo/releases/latest")
        self.assertNotIn("api.github.com", requested)
        self.assertEqual(candidate.tag, "v2.6.5")
        self.assertEqual(
            candidate.installer_url,
            f"https://github.com/owner/repo/releases/download/v2.6.5/{INSTALLER_ASSET}",
        )
        self.assertEqual(
            candidate.checksum_url,
            f"https://github.com/owner/repo/releases/download/v2.6.5/{CHECKSUM_ASSET}",
        )
        self.assertEqual(candidate.release_url, "https://github.com/owner/repo/releases/tag/v2.6.5")

    def test_invalid_redirect_is_rejected(self):
        response = FakeResponse("https://github.com/owner/repo/releases/latest")
        with patch("core.software_update.urlopen", return_value=response):
            with self.assertRaisesRegex(UpdateCheckError, "跳转地址无效"):
                check_for_update(ReleaseInfo("owner/repo", "v2.6.4", "release"))
