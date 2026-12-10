"""Verify the public gag page renders without authentication or database access."""

from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from streamlit.testing.v1 import AppTest


class AuctionPageTests(TestCase):
    """Keep the direct public page independent of private application services."""

    def test_public_page_renders_without_private_services(self):
        """Anonymous visitors get the image with no account controls or queries."""
        page = Path(__file__).resolve().parents[1] / "pages" / "auction.py"
        with patch("pages.streamlit_auth.current_identity") as identity, \
             patch("database.db.get_engine") as engine:
            app = AppTest.from_file(str(page)).run()
        self.assertFalse(app.exception)
        self.assertEqual(len(app.get("image")), 1)
        self.assertEqual(len(app.sidebar), 0)
        self.assertEqual(len(app.button), 0)
        identity.assert_not_called()
        engine.assert_not_called()
        with Image.open(page.parent / "assets" / "auction.jpg") as image:
            image.verify()
