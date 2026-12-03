"""gh --paginate prints one JSON array per page, back to back, on gh versions without --slurp."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from factory.github import CommandResult, GitHubClient, is_lgtm  # noqa: E402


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


class TestEditPrBase(unittest.TestCase):
    def test_retargets_through_rest_not_pr_edit(self) -> None:
        gh = FakeGh("")
        gh.edit_pr_base("o/r", 7, "dev")
        self.assertEqual(gh.calls[0][:4], ["api", "-X", "PATCH", "repos/o/r/pulls/7"])
        self.assertIn("base=dev", gh.calls[0])


class TestIsLgtm(unittest.TestCase):
    def test_accepts_lgtm_and_letter_order_typos(self) -> None:
        for body in ("LGTM", "lgtm!", " Lgtm. ", "LTGM", "lgmt", "LGTM!!"):
            self.assertTrue(is_lgtm(body), body)

    def test_rejects_anything_else(self) -> None:
        for body in ("", "LGTM but rename x", "lgtmm", "lgt", "looks good", "🏭 LGTM"):
            self.assertFalse(is_lgtm(body), body)


if __name__ == "__main__":
    unittest.main()
