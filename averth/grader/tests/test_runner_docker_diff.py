"""Regression tests for separating added and changed Docker paths."""

import unittest

from averth.grader.runner import _parse_docker_diff


class TestParseDockerDiff(unittest.TestCase):
    def test_changed_starter_files_are_stubbed_but_not_expected_absent(self):
        touched, added = _parse_docker_diff(
            "C /app\n"
            "C /app/starter.py\n"
            "A /app/generated.py\n"
            "A /app/generated-dir\n"
            "A /app/__pycache__/starter.cpython-312.pyc\n"
            "A /ggate-task/solution.sh\n"
            "C /usr/local/lib/python3.12/unittest\n"
        )

        self.assertEqual(
            touched,
            ["/app", "/app/generated-dir", "/app/generated.py",
             "/app/starter.py", "/usr/local/lib/python3.12/unittest"],
        )
        self.assertEqual(
            added, ["/app/generated-dir", "/app/generated.py"])

    def test_empty_or_malformed_diff_is_empty(self):
        self.assertEqual(_parse_docker_diff(""), ([], []))
        self.assertEqual(_parse_docker_diff("garbage\n? /app/file\n"),
                         ([], []))


if __name__ == "__main__":
    unittest.main()
