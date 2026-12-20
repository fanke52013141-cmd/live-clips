"""The root pytest bootstrap must preserve an explicitly isolated CI data directory."""
import os
import runpy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TestPytestDataEnvironment(unittest.TestCase):
    def test_explicit_and_default_database_paths(self):
        bootstrap = Path(__file__).resolve().parents[2] / "conftest.py"
        for explicit_dir in (True, False):
            for explicit_db in (False, True):
                with self.subTest(explicit_dir=explicit_dir, explicit_db=explicit_db):
                    with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ), \
                            patch.object(tempfile, "tempdir", tmp), patch.object(sys, "path", sys.path[:]):
                        root = Path(tmp) / ("media tests" if explicit_dir else "autoclip-pytest-data")
                        os.environ.pop("AUTOCLIP_DATA_DIR", None)
                        os.environ.pop("DATABASE_URL", None)
                        if explicit_dir:
                            os.environ["AUTOCLIP_DATA_DIR"] = str(root)
                        if explicit_db:
                            os.environ["DATABASE_URL"] = "sqlite:///:memory:"

                        runpy.run_path(str(bootstrap))

                        self.assertEqual(Path(os.environ["AUTOCLIP_DATA_DIR"]), root)
                        db = root / "data" / "autoclip.db"
                        expected = "sqlite:///:memory:" if explicit_db else f"sqlite:///{db.as_posix()}"
                        self.assertEqual(os.environ["DATABASE_URL"], expected)
                        self.assertEqual(db.parent.exists(), not explicit_db)
