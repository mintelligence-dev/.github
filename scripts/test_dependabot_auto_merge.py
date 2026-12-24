import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import dependabot_auto_merge as m


def msg(name, version, kind):
    return (f"bump\n\n---\nupdated-dependencies:\n- dependency-name: {name}\n  dependency-version: {version}\n"
            f"  dependency-type: direct:development\n  update-type: version-update:semver-{kind}\n...\n")


class Rules(unittest.TestCase):
    def updates(self, *a):
        return m.check_updates(m.parse_updates(msg(*a)))

    def test_updates(self):
        self.assertEqual(self.updates("hono", "5.0.3", "patch"), [])
        self.assertEqual(self.updates('"@types/react"', "19.3.4", "patch"), [])
        self.assertTrue(self.updates("typescript", "8.0.0", "major"))
        self.assertTrue(self.updates("eve", "1.10.1", "patch"))
        self.assertTrue(self.updates("tsdown", "0.24.0", "minor"))
        self.assertEqual(self.updates("tsdown", "0.23.11", "patch"), [])
        self.assertTrue(m.check_updates(m.parse_updates("no metadata")))

    def test_published_package(self):
        old = {"name": "a", "dependencies": {"x": "^1.0.0"}, "devDependencies": {"t": "1"}}
        self.assertEqual(m.check_manifest("packages/eve/package.json", old, {**old, "devDependencies": {"t": "2"}}, []), [])
        for key in ("dependencies", "peerDependencies", "version", "scripts"):
            self.assertTrue(m.check_manifest("packages/eve/package.json", old, {**old, key: "new"}, []), key)
        self.assertTrue(m.check_manifest("package.json", old, {**old, "private": True}, []))

    def test_private_package(self):
        old = {"private": True, "dependencies": {"x": "1"}}
        new = {"private": True, "dependencies": {"x": "2"}}
        self.assertEqual(m.check_manifest("examples/a/package.json", old, new, ["examples/a"]), [])
        self.assertTrue(m.check_manifest("examples/ab/package.json", old, new, ["examples/a"]))
        self.assertTrue(m.check_manifest("examples/a/package.json", old, {**new, "scripts": {"postinstall": "x"}}, ["examples/a"]))

    def test_waits_for_mergeable(self):
        answers = [{"state": "open", "mergeable": None}, {"state": "open", "mergeable": True}]
        with mock.patch.object(m, "gh", side_effect=answers), mock.patch.object(m.time, "sleep"):
            self.assertIs(m.get_pr("o/r", 1)["mergeable"], True)
        with mock.patch.object(m, "gh", return_value=answers[0]) as gh, mock.patch.object(m.time, "sleep"):
            self.assertIsNone(m.get_pr("o/r", 1)["mergeable"])
            self.assertEqual(gh.call_count, 6)

    def test_ci(self):
        def run(name, conclusion, status="completed"):
            return {"name": name, "status": status, "conclusion": conclusion}
        for runs, ok in (
            ([run("CI", "success"), run("review", "skipped")], True),
            ([run("review", "skipped")], False),
            ([run("CI", "success"), run("qa", None, "in_progress")], False),
            ([run("CI", "failure")], False),
            ([], False),
        ):
            with mock.patch.object(m, "pages", return_value=runs):
                self.assertEqual(m.check_ci("o/r", "sha") == [], ok, runs)

    def test_main(self):
        for runs, ok in (
            ([{"status": "completed", "conclusion": "success"}], True),
            ([{"status": "completed", "conclusion": "failure"}], False),
            ([{"status": "in_progress", "conclusion": None}], False),
            ([], False),
        ):
            with mock.patch.object(m, "gh", side_effect=[{"sha": "abc"}, {"workflow_runs": runs}]):
                self.assertEqual(m.check_main("o/r", "main") == [], ok, runs)


if __name__ == "__main__":
    unittest.main()
