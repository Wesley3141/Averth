"""Report missing or incompatible oracle dependencies before running the suite."""

import contextlib
import io
from importlib.metadata import PackageNotFoundError
import unittest
from unittest import mock

from averth.grader import ggate


class TestSelftestSetup(unittest.TestCase):
    def test_missing_pytest_explains_install(self):
        stderr = io.StringIO()
        with mock.patch("importlib.metadata.version", side_effect=PackageNotFoundError), \
                contextlib.redirect_stderr(stderr), \
                mock.patch("unittest.TestLoader.discover") as discover:
            self.assertEqual(ggate.main(["selftest"]), 2)
        discover.assert_not_called()
        self.assertIn("found none", stderr.getvalue())
        self.assertIn("-m pip install pytest==8.4.1", stderr.getvalue())

    def test_incompatible_pytest_explains_pin(self):
        stderr = io.StringIO()
        with mock.patch("importlib.metadata.version", return_value="9.1.1"), \
                contextlib.redirect_stderr(stderr), \
                mock.patch("unittest.TestLoader.discover") as discover:
            self.assertEqual(ggate.main(["selftest"]), 2)
        discover.assert_not_called()
        self.assertIn("found 9.1.1", stderr.getvalue())
        self.assertIn("-m pip install pytest==8.4.1", stderr.getvalue())
