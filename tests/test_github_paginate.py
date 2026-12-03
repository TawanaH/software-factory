"""gh --paginate prints one JSON array per page, back to back, on gh versions without --slurp."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.github import CommandResult, GitHubClient  # noqa: E402


class FakeGh(GitHubClient):
    def __init__(self, stdout: str) -> None:
        super().__init__()
        self.stdout = stdout
        self.calls: list[list[str]] = []

    def _run(self, args: list[str], check: bool = True) -> CommandResult:
        self.calls.append(args)
        return CommandResult(0, self.stdout, "")


class TestPaginate(unittest.TestCase):
    def test_joins_concatenated_pages_without_slurp(self) -> None:
        gh = FakeGh('[{"id":1},{"id":2}][{"id":3}]\n')
        self.assertEqual([c["id"] for c in gh.list_pr_issue_comments("o/r", 7)], [1, 2, 3])
        self.assertNotIn("--slurp", gh.calls[0])

    def test_empty_output_is_an_empty_list(self) -> None:
        self.assertEqual(FakeGh("").list_pr_reviews("o/r", 7), [])

    def test_non_list_response_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            FakeGh('{"message":"Not Found"}').list_issue_comments("o/r", 7)


if __name__ == "__main__":
    unittest.main()
