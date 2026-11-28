from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hymn_splitter import update
from hymn_splitter.desktop_api import DesktopApi


class UpdateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.contents = b"installer payload"
        self.digest = hashlib.sha256(self.contents).hexdigest()
        name = "GraceHymnSplitter-v1.2.4-setup-win64.exe"
        url = f"https://github.com/{update.REPOSITORY}/releases/download/v1.2.4/{name}"
        self.release = update.Release("1.2.4", name, url, len(self.contents), self.digest)

    def test_only_official_assets_are_selected(self) -> None:
        release = self.release
        payload = {
            "tag_name": "v1.2.4",
            "assets": [
                {
                    "name": release.name,
                    "browser_download_url": release.url,
                    "size": release.size,
                    "digest": f"sha256:{release.digest}",
                },
                {"name": f"{release.name}.sha256", "browser_download_url": f"{release.url}.sha256"},
            ],
        }
        with patch.object(update, "current_version", return_value="1.2.3"), patch.object(
            update.urllib.request, "urlopen"
        ) as urlopen:
            urlopen.return_value = io.BytesIO(json.dumps(payload).encode())
            response, selected = update.check_for_updates()
            self.assertTrue(response["has_update"])
            self.assertEqual(selected, release)

            payload["assets"][0]["browser_download_url"] = "https://example.org/setup.exe"
            urlopen.return_value = io.BytesIO(json.dumps(payload).encode())
            response, selected = update.check_for_updates()
            self.assertFalse(response["ok"])
            self.assertIsNone(selected)

    def test_installer_download_verifies_contents(self) -> None:
        checksum = f"{self.digest}  {self.release.name}\r\n".encode()
        for contents in (self.contents, b"x" * len(self.contents)):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory, patch.object(
                update.urllib.request, "build_opener"
            ) as build_opener:
                build_opener.return_value.open.side_effect = [io.BytesIO(checksum), io.BytesIO(contents)]
                progress = []
                report = lambda received, total: progress.append((received, total))
                if contents == self.contents:
                    path = update.download_installer(self.release, Path(directory), report)
                    self.assertEqual(path.read_bytes(), self.contents)
                    self.assertEqual(progress, [(0, self.release.size), (self.release.size, self.release.size)])
                else:
                    with self.assertRaises(ValueError):
                        update.download_installer(self.release, Path(directory), report)

    def test_failed_download_cannot_launch_or_close_app(self) -> None:
        api = DesktopApi()
        with patch("hymn_splitter.desktop_api.download_installer", side_effect=ValueError("bad hash")), patch(
            "hymn_splitter.desktop_api.launch_installer"
        ) as launch:
            api._run_update(self.release, Path.cwd(), "/CURRENTUSER")
            launch.assert_not_called()
            self.assertEqual(api.get_update_state()["update"]["status"], "failed")
