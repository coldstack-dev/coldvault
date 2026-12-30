import contextlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_github_sync as github

coldvault = github.coldvault
API = github.API
PUBLIC_LIST = github.LIST
PAGE_TWO = github.PAGE_TWO
PAGE_THREE = PUBLIC_LIST + "&page=3"
PRIVATE_LIST = API + "user/repos?per_page=100&sort=created&direction=asc&affiliation=owner&visibility=all"
SECRET = "ghp_" + "P" * 36


def repo_row(name, **extra):
    full_name = f"synthetic-user/{name}"
    return {"name": name, "full_name": full_name, "html_url": f"https://github.com/{full_name}",
            "pushed_at": "2026-11-01T10:00:00Z", "open_issues_count": 0, **extra}


class Listing(github.FakeGitHub):
    def __init__(self, pages, first=PUBLIC_LIST):
        super().__init__()
        self.pages = pages
        self.first = first
        self.once = {}
        self.login = "Synthetic-User"

    def routes(self):
        routes = {API + "user": (200, json.dumps({"login": self.login}), {})}
        urls = [self.first] + [f"{self.first}&page={number}" for number in range(2, len(self.pages) + 1)]
        for index, (url, rows) in enumerate(zip(urls, self.pages)):
            for row in rows:
                api = API + f"repos/{row['full_name']}"
                routes[api + "/readme"] = (200, f"{row['name']} README {SECRET}", {})
                routes[api + "/contents/docs"] = (200, "[]", {})
                routes[api + "/issues?state=open&per_page=100"] = (200, "[]", {})
            headers = {"Link": f'<{urls[index + 1]}>; rel="next"'} if index + 1 < len(urls) else {}
            routes[url] = (200, json.dumps(rows), headers)
        return routes

    def __call__(self, request, timeout):
        url = request.full_url
        if url in self.once:
            self.fail[url] = self.once.pop(url)
            try:
                return super().__call__(request, timeout)
            finally:
                self.fail.pop(url)
        return super().__call__(request, timeout)


class Quota(Listing):
    budget = None

    def __call__(self, request, timeout):
        if request.full_url.startswith(API + "repos/") and self.budget is not None:
            if not self.budget:
                self.requests.append(request)
                raise github.HTTPError(request.full_url, 403, "rate limit", {"X-RateLimit-Remaining": "0"}, None)
            self.budget -= 1
        return super().__call__(request, timeout)


class Harness(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=github.SCRATCH)
        self.addCleanup(temporary.cleanup)
        self.base = github.GitHubSyncTests().base(temporary.name)
        self.vault = self.base / "vault"
        self.cache = self.vault / ".coldvault" / "github.json"
        self.sleeps = []

    def sync(self, fake, *extra, expected_exit=0, token=github.TOKEN, username="synthetic-user", transcripts=True):
        argv = ["coldvault.py", "sync", *(["--username", username] if username is not None else []),
                *(["--transcripts", str(self.base / "input")] if transcripts else []), "--vault", str(self.vault), *extra]
        env = {"HOME": str(self.base), "XDG_CACHE_HOME": str(self.base / ".cache"), "GITHUB_TOKEN": token}
        out = io.StringIO()
        with patch.dict(os.environ, env), patch.object(sys, "argv", argv), \
                patch.object(coldvault, "urlopen", side_effect=fake), \
                patch.object(coldvault.time, "sleep", side_effect=self.sleeps.append), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = 0
            try:
                coldvault.main()
            except SystemExit as error:
                code = error.code
        self.assertEqual(expected_exit, code, out.getvalue())
        return out.getvalue()

    def receipt(self):
        return json.loads((self.vault / ".coldvault" / "last-run.json").read_text(encoding="utf-8"))

    def projects(self):
        index = (self.vault / "Index.md").read_text(encoding="utf-8")
        return sorted(re.findall(r"\[\[Projects/([^\]]+)\]\]", index))

    def listed(self):
        index = (self.vault / "Index.md").read_text(encoding="utf-8")
        return sorted(name for name in ("first", "second", "third", "fourth", "secret") if f"[[Projects/{name}]]" in index)

    def urls(self, fake):
        return [request.full_url for request in fake.requests]

    def listing(self):
        return json.loads(self.cache.read_text(encoding="utf-8"))["listing"]

    def lists(self, fake):
        return [url for url in self.urls(fake) if "/repos?" in url]


class GitHubResilienceTests(Harness):
    def test_outage_mid_pagination_resumes_from_the_saved_page(self):
        fake = Listing([[repo_row("first")], [repo_row("second")], [repo_row("third")]])
        fake.fail[PAGE_THREE] = (503, {})
        self.sync(fake, expected_exit=1)
        self.assertEqual(["first", "second"], self.listed())
        listing = self.listing()
        self.assertEqual(2, listing["page"])
        self.assertEqual(["first", "second"], [repo["name"] for repo in listing["repos"]])
        self.assertIn("incomplete repository listing", self.receipt()["sources"]["github"]["reason"])

        fake.fail.clear()
        fake.requests.clear()
        self.sync(fake)
        urls = self.urls(fake)
        self.assertEqual([PAGE_TWO, PAGE_THREE], [url for url in urls if "/repos?" in url])
        self.assertNotIn(API + "repos/synthetic-user/first/readme", urls)
        self.assertEqual(["first", "second", "third"], self.listed())
        self.assertEqual(["demo", "first", "second", "third"], sorted(path.stem for path in (self.vault / "Projects").glob("*.md")))
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertNotIn("listing", saved)
        self.assertEqual(["first", "second", "third"], sorted(repo["name"] for repo in saved["inventory"]))
        self.assertTrue(self.receipt()["ok"])

        fake.requests.clear()
        self.sync(fake)
        self.assertEqual(PUBLIC_LIST, self.urls(fake)[0])

    def test_checkpoint_is_written_after_each_page_before_the_run_ends(self):
        fake = Listing([[repo_row("first")], [repo_row("second")]])
        seen = []

        def interrupt(request, timeout):
            if request.full_url == PAGE_TWO:
                seen.append(json.loads(self.cache.read_text(encoding="utf-8"))["listing"])
                raise KeyboardInterrupt
            return fake(request, timeout)

        with self.assertRaises(KeyboardInterrupt):
            self.sync(interrupt)
        self.assertEqual(1, seen[0]["page"])
        self.assertEqual(["first"], [repo["name"] for repo in self.listing()["repos"]])
        self.assertEqual(0o600, self.cache.stat().st_mode & 0o777)

        fake.requests.clear()
        self.sync(fake)
        self.assertEqual([PUBLIC_LIST, PAGE_TWO], [url for url in self.urls(fake) if "/repos?" in url])
        self.assertEqual(["first", "second"], self.listed())

    def test_short_retry_after_waits_and_continues(self):
        fake = Listing([[repo_row("first")], [repo_row("second")]])
        fake.once[PAGE_TWO] = (403, {"Retry-After": "2"})
        self.sync(fake)
        self.assertEqual([2], self.sleeps)
        self.assertEqual([PUBLIC_LIST, PAGE_TWO, PAGE_TWO], [url for url in self.urls(fake) if "/repos?" in url])
        self.assertEqual(["first", "second"], self.listed())
        self.assertNotIn("listing", json.loads(self.cache.read_text(encoding="utf-8")))

    def test_long_rate_limit_fails_closed_and_keeps_the_checkpoint(self):
        for headers in ({"Retry-After": "3600"}, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "4102444800"}):
            with self.subTest(headers=headers):
                self.cache.unlink(missing_ok=True)
                fake = Listing([[repo_row("first")], [repo_row("second")]])
                fake.fail[PAGE_TWO] = (403, headers)
                self.sync(fake, expected_exit=1)
                self.assertEqual([], self.sleeps)
                self.assertEqual(1, self.urls(fake).count(PAGE_TWO))
                self.assertEqual(1, self.listing()["page"])
                self.assertEqual("failed", self.receipt()["sources"]["github"]["state"])

    def test_retries_are_bounded(self):
        fake = Listing([[repo_row("first")]])
        fake.fail[PUBLIC_LIST] = (429, {"Retry-After": "1"})
        self.sync(fake, expected_exit=1)
        self.assertEqual([1, 1], self.sleeps)
        self.assertEqual(coldvault._GITHUB_RETRIES + 1, self.urls(fake).count(PUBLIC_LIST))

    def test_rate_limit_on_content_with_retry_after_is_reported_as_rate_limit(self):
        fake = Listing([[repo_row("first")]])
        fake.fail[API + "repos/synthetic-user/first/readme"] = (403, {"Retry-After": "600"})
        output = self.sync(fake, expected_exit=1)
        self.assertIn("GitHub rate limit reached", output)

    def test_oversized_rate_limit_headers_stop_content_fetches(self):
        huge = "9" * 5000
        for code, headers in ((429, {"Retry-After": huge}), (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": huge})):
            with self.subTest(code=code, headers=list(headers)):
                self.cache.unlink(missing_ok=True)
                fake = Listing([[repo_row("first"), repo_row("second")]])
                fake.fail[API + "repos/synthetic-user/first/readme"] = (code, headers)
                fake.fail[API + "repos/synthetic-user/second/readme"] = (code, headers)
                output = self.sync(fake, expected_exit=1)
                self.assertIn("GitHub rate limit reached", output)
                self.assertEqual([], self.sleeps)
                self.assertEqual(1, len([url for url in self.urls(fake) if "/readme" in url]))

    def test_invalid_stale_or_foreign_checkpoint_restarts_from_the_first_page(self):
        fake = Listing([[repo_row("first")], [repo_row("second")], [repo_row("third")]])
        fake.fail[PAGE_THREE] = (503, {})
        self.sync(fake, expected_exit=1)
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        listing = saved["listing"]
        self.assertEqual(2, listing["page"])
        broken = [
            "{not json",
            json.dumps({**saved, "listing": {**listing, "next": "https://example.invalid/steal?page=2"}}),
            json.dumps({**saved, "listing": {**listing, "page": "2"}}),
            json.dumps({**saved, "listing": {**listing, "started-at": int(time.time()) - 2 * 24 * 60 * 60}}),
            json.dumps({**saved, "listing": {**listing, "started-at": int(time.time()) + 3600}}),
            json.dumps({**saved, "listing": {**listing, "repos": listing["repos"] + [{"name": "../escape"}]}}),
            json.dumps({**saved, "listing": {**listing, "private": True}}),
            json.dumps({**saved, "username": "someone-else"}),
        ]
        fake.fail.clear()
        fake.requests.clear()
        self.sync(fake)
        self.assertEqual(PAGE_TWO, self.urls(fake)[0])
        for text in broken:
            with self.subTest(text=text[-80:]):
                self.cache.write_text(text, encoding="utf-8")
                fake.requests.clear()
                self.sync(fake)
                self.assertEqual(PUBLIC_LIST, self.urls(fake)[0])
                self.assertFalse([url for url in self.urls(fake) if not url.startswith(API)])
                self.assertEqual(["first", "second", "third"], self.listed())
                self.assertNotIn("listing", json.loads(self.cache.read_text(encoding="utf-8")))

    def test_shifted_pages_restart_the_listing_instead_of_skipping_repositories(self):
        fake = Listing([[repo_row("first")], [repo_row("second")], [repo_row("third")], [repo_row("fourth")]])
        fake.fail[PAGE_THREE] = (503, {})
        self.sync(fake, expected_exit=1)
        self.assertEqual(2, self.listing()["page"])
        fake.pages = [[repo_row("second")], [repo_row("third")], [repo_row("fourth")]]
        fake.fail.clear()
        fake.requests.clear()
        self.sync(fake)
        self.assertEqual([PAGE_TWO, PUBLIC_LIST, PAGE_TWO, PAGE_THREE], [url for url in self.urls(fake) if "/repos?" in url])
        self.assertEqual(["fourth", "second", "third"], self.listed())

    def test_a_second_outage_on_the_boundary_refetch_keeps_the_checkpoint(self):
        fake = Listing([[repo_row("first")], [repo_row("second")], [repo_row("third")]])
        fake.fail[PAGE_THREE] = (503, {})
        self.sync(fake, expected_exit=1)
        saved = self.listing()
        self.assertEqual(2, saved["page"])
        fake.fail = {PAGE_TWO: (503, {})}
        fake.requests.clear()
        self.sync(fake, expected_exit=1)
        self.assertEqual([PAGE_TWO], self.lists(fake))
        self.assertEqual(saved, self.listing())
        fake.fail.clear()
        fake.requests.clear()
        self.sync(fake)
        self.assertEqual([PAGE_TWO, PAGE_THREE], self.lists(fake))
        self.assertEqual(["first", "second", "third"], self.listed())

    def test_outage_recovery_skips_saved_notes_with_credential_shaped_names(self):
        leaked = "ghp_" + "R" * 36
        self.sync(Listing([[repo_row("first")]]))
        projects = self.vault / "Projects"
        planted = (projects / "first.md").read_text(encoding="utf-8").replace("first", leaked)
        (projects / f"{leaked}.md").write_text(rehash(planted), encoding="utf-8")
        index = self.vault / "Index.md"
        text = index.read_text(encoding="utf-8").replace("- [[Projects/first]]", f"- [[Projects/first]]\n- [[Projects/{leaked}]]")
        index.write_text(rehash(text), encoding="utf-8")
        self.cache.unlink()
        outage = Listing([[repo_row("first")]])
        outage.fail[PUBLIC_LIST] = (503, {})
        self.sync(outage, expected_exit=1)
        self.assertEqual(["demo", "first"], self.projects())
        self.assertNotIn(leaked, (self.vault / "Index.md").read_text(encoding="utf-8"))

    def test_new_repositories_and_stale_issue_lists_are_not_starved_by_the_rate_limit(self):
        rows = [repo_row(name, open_issues_count=1) for name in ("a", "b", "c")]
        fake = Quota([rows])
        self.sync(fake)
        fake.pages = [rows + [repo_row("d")]]
        issues = lambda: [url.split("/")[5] for url in self.urls(fake) if "/issues?" in url]
        for budget, first in ((2, None), (1, "a"), (1, "b"), (1, "c")):
            with self.subTest(budget=budget, first=first):
                fake.budget = budget
                fake.requests.clear()
                self.sync(fake, expected_exit=1)
                if first is None:
                    self.assertEqual([API + "repos/synthetic-user/d/readme", API + "repos/synthetic-user/d/contents/docs"],
                                     [url for url in self.urls(fake) if "/repos/" in url][:2])
                    self.assertIn("d README", (self.vault / "Projects" / "d.md").read_text(encoding="utf-8"))
                else:
                    self.assertEqual(first, issues()[0])

    def test_cached_docs_with_a_credential_shaped_heading_are_redacted(self):
        leaked = "ghp_" + "Q" * 36
        fake = Listing([[repo_row("first")]])
        self.sync(fake)
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        saved["repos"]["synthetic-user/first"]["docs"] = f"## docs/{leaked}.md\n\nGuide text"
        self.cache.write_text(json.dumps(saved), encoding="utf-8")
        fake.requests.clear()
        self.sync(fake)
        self.assertNotIn(API + "repos/synthetic-user/first/readme", self.urls(fake))
        note = (self.vault / "Projects" / "first.md").read_text(encoding="utf-8")
        self.assertIn("Guide text", note)
        self.assertNotIn("ghp_" + "Q" * 8, note)
        self.assertNotIn("ghp_" + "Q" * 8, self.cache.read_text(encoding="utf-8"))

    def test_outage_recovery_redacts_credential_shaped_doc_headings_in_saved_notes(self):
        leaked = "ghp_" + "Q" * 36
        self.sync(Listing([[repo_row("first")]]))
        path = self.vault / "Projects" / "first.md"
        link = "GitHub: [https://github.com/synthetic-user/first](https://github.com/synthetic-user/first)\n\n"
        text = path.read_text(encoding="utf-8")
        self.assertIn(link, text)
        path.write_text(rehash(text.replace(link, link + f"## docs/{leaked}.md\n\nGuide text\n\n")), encoding="utf-8")
        outage = Listing([[repo_row("first")]])
        outage.fail[PUBLIC_LIST] = (503, {})
        self.sync(outage, expected_exit=1)
        note = path.read_text(encoding="utf-8")
        self.assertIn("Guide text", note)
        self.assertNotIn("ghp_" + "Q" * 8, note)

    def test_a_failed_sync_for_another_username_keeps_the_saved_cache(self):
        self.sync(Listing([[repo_row("first")]]))
        before = self.cache.read_bytes()
        fake = Listing([[repo_row("first")]])
        fake.fail[API + "users/other-user/repos?per_page=100&sort=created&direction=asc"] = (503, {})
        self.sync(fake, expected_exit=1, username="other-user")
        self.assertEqual(before, self.cache.read_bytes())

    def test_symlinked_checkpoint_is_never_followed(self):
        fake = Listing([[repo_row("first")], [repo_row("second")]])
        self.sync(fake)
        outside = self.base / "outside.json"
        planted = json.dumps({"version": 1, "username": "synthetic-user", "repos": {}, "inventory": [],
                              "listing": {"private": False, "page": 2, "started-at": int(time.time()), "repos": []}})
        outside.write_text(planted, encoding="utf-8")
        self.cache.unlink()
        self.cache.symlink_to(outside)
        fake.requests.clear()
        output = self.sync(fake, expected_exit=2)
        self.assertIn("github.json is a symlink", output)
        self.assertEqual(PUBLIC_LIST, self.urls(fake)[0])
        self.assertTrue(self.cache.is_symlink())
        self.assertEqual(planted, outside.read_text(encoding="utf-8"))


    def test_a_repository_revealed_on_an_earlier_page_restarts_the_listing(self):
        names = lambda *groups: [[repo_row(name) for name in group] for group in groups]
        fake = Listing(names(("a", "c"), ("d", "e"), ("f", "g")))
        fake.fail[PAGE_THREE] = (503, {})
        self.sync(fake, expected_exit=1)
        fake.pages = names(("a", "b"), ("c", "d"), ("e", "f"), ("g",))
        fake.fail.clear()
        fake.requests.clear()
        self.sync(fake)
        self.assertEqual([PAGE_TWO, PUBLIC_LIST, PAGE_TWO, PAGE_THREE, PUBLIC_LIST + "&page=4"],
                         [url for url in self.urls(fake) if "/repos?" in url])
        self.assertEqual(["a", "b", "c", "d", "demo", "e", "f", "g"], self.projects())

    def test_a_saved_repository_made_private_before_resume_is_not_imported(self):
        names = lambda *groups: [[repo_row(name) for name in group] for group in groups]
        hidden_readme = API + "repos/synthetic-user/b/readme"
        fake = Listing(names(("a", "b"), ("c", "d"), ("e", "f")))
        fake.fail.update({PAGE_THREE: (503, {}), hidden_readme: (503, {})})
        self.sync(fake, expected_exit=1)

        class Hidden(Listing):
            def routes(self):
                return {**super().routes(), hidden_readme: (200, "b private README", {})}

        hidden = Hidden(names(("a", "c"), ("d", "e"), ("f",)))
        self.sync(hidden)
        self.assertNotIn(hidden_readme, self.urls(hidden))
        self.assertEqual(["a", "c", "d", "demo", "e", "f"], self.projects())
        self.assertFalse([path for path in self.vault.rglob("*") if path.is_file() and "b private README" in path.read_text(errors="replace")])

    def test_credential_shaped_repository_names_are_skipped(self):
        leaked = "ghp_" + "R" * 36
        fake = Listing([[repo_row("first"), repo_row(leaked)]])
        self.sync(fake)
        self.assertEqual(["demo", "first"], self.projects())
        self.assertFalse([url for url in self.urls(fake) if leaked in url])
        self.assertFalse([path for path in self.vault.rglob("*") if path.is_file() and "ghp_" + "R" * 8 in path.read_text(errors="replace")])


class PrivateRepoTests(Harness):
    def rows(self):
        return [repo_row("first", description=f"Public {SECRET}"),
                repo_row("secret", private=True, visibility="private", description=f"Private {SECRET}")]

    def vault_text(self):
        return "\n".join(path.read_text(encoding="utf-8", errors="replace")
                         for path in self.vault.rglob("*") if path.is_file() and path.suffix in (".md", ".json"))

    def test_private_repositories_stay_out_by_default(self):
        fake = Listing([self.rows()])
        self.sync(fake)
        self.assertEqual(["first"], self.listed())
        self.assertFalse((self.vault / "Projects" / "secret.md").exists())
        self.assertFalse([url for url in self.urls(fake) if "/secret" in url])
        self.assertNotIn("secret", self.cache.read_text(encoding="utf-8"))
        self.assertNotIn("visibility:", (self.vault / "Projects" / "first.md").read_text(encoding="utf-8"))

    def test_opt_in_lists_private_repositories_tagged_and_redacted(self):
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        self.sync(fake, "--include-private")
        self.assertEqual([API + "user", PRIVATE_LIST], self.urls(fake)[:2])
        self.assertEqual(["first", "secret"], self.listed())
        note = (self.vault / "Projects" / "secret.md").read_text(encoding="utf-8")
        front = note.split("\n---\n", 1)[0]
        self.assertIn("visibility: private", front)
        self.assertIn("untrusted: true", front)
        self.assertIn("secret README", note)
        self.assertIn("Private", note)
        self.assertNotIn("visibility:", (self.vault / "Projects" / "first.md").read_text(encoding="utf-8"))
        self.assertNotIn(SECRET, self.vault_text())
        self.assertNotIn(github.TOKEN, self.vault_text())

    def test_turning_the_opt_in_off_removes_private_notes_even_during_an_outage(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        outage = Listing([self.rows()])
        outage.fail[PUBLIC_LIST] = (503, {})
        self.sync(outage, expected_exit=1)
        self.assertEqual(["first"], self.listed())
        self.assertNotIn("secret README", self.vault_text())
        self.sync(Listing([self.rows()]))
        self.assertEqual(["first"], self.listed())
        self.assertFalse((self.vault / "Projects" / "secret.md").exists())
        self.assertNotIn("secret", self.cache.read_text(encoding="utf-8"))

    def test_opt_in_without_a_token_fails_closed_without_network(self):
        self.sync(Listing([self.rows()]))
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        self.sync(fake, "--include-private", expected_exit=1, token="")
        self.assertEqual([], fake.requests)
        self.assertIn("private repositories need GITHUB_TOKEN", self.receipt()["sources"]["github"]["reason"])
        self.assertEqual(["first"], self.listed())

    def test_cached_private_content_is_not_reused_for_a_public_replacement(self):
        readme = API + "repos/synthetic-user/solo/readme"
        newer = "2026-11-02T10:00:00Z"
        self.sync(Listing([[repo_row("solo", private=True, visibility="private")]], first=PRIVATE_LIST), "--include-private")
        self.assertIn("solo README", (self.vault / "Projects" / "solo.md").read_text(encoding="utf-8"))
        replaced = Listing([[repo_row("solo", pushed_at=newer)]], first=PRIVATE_LIST)
        replaced.fail[readme] = (503, {})
        self.sync(replaced, "--include-private", expected_exit=1)
        note = (self.vault / "Projects" / "solo.md").read_text(encoding="utf-8")
        self.assertTrue("solo README" not in note or "visibility: private" in note.split("\n---\n", 1)[0])
        public = Listing([[repo_row("solo", pushed_at=newer)]])
        public.fail[readme] = (503, {})
        self.sync(public, expected_exit=1)
        self.assertNotIn("solo README", self.vault_text())

    def test_private_checkpoint_without_a_token_makes_no_requests(self):
        rows = self.rows()
        fake = Listing([[rows[0]], [rows[1]], [repo_row("third", private=True)]], first=PRIVATE_LIST)
        fake.fail[PRIVATE_LIST + "&page=3"] = (503, {})
        self.sync(fake, "--include-private", expected_exit=1)
        self.assertEqual(2, self.listing()["page"])
        saved = self.listing()
        fake.requests.clear()
        self.sync(fake, "--include-private", expected_exit=1, token="")
        self.assertEqual([], fake.requests)
        self.assertIn("private repositories need GITHUB_TOKEN", self.receipt()["sources"]["github"]["reason"])
        self.assertEqual(saved, self.listing())
        fake.fail.clear()
        self.sync(fake, "--include-private")
        self.assertEqual([PRIVATE_LIST + "&page=2", PRIVATE_LIST + "&page=3"], self.lists(fake))

    def test_a_token_for_another_account_fails_closed_and_keeps_the_inventory(self):
        fake = Listing([[self.rows()[0]], [self.rows()[1]], [repo_row("third")]], first=PRIVATE_LIST)
        fake.fail[PRIVATE_LIST + "&page=3"] = (503, {})
        self.sync(fake, "--include-private", expected_exit=1)
        before = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(["first", "secret"], self.listed())
        for login, fail, reason in (("someone-else", {}, "another GitHub account"), ("Synthetic-User", {API + "user": (503, {})}, "503")):
            with self.subTest(reason):
                fake.login, fake.fail = login, fail
                fake.requests.clear()
                self.sync(fake, "--include-private", expected_exit=1)
                self.assertEqual([API + "user"], self.urls(fake))
                self.assertEqual(["first", "secret"], self.listed())
                self.assertEqual(before, json.loads(self.cache.read_text(encoding="utf-8")))
                self.assertIn(reason, self.receipt()["sources"]["github"]["reason"])

    def test_a_blocked_private_sync_never_writes_a_private_note(self):
        for name, login, token, fail, reason in (("missing token", "Synthetic-User", "", {}, "need GITHUB_TOKEN"),
                                                 ("wrong account", "someone-else", github.TOKEN, {}, "another GitHub account"),
                                                 ("failed check", "Synthetic-User", github.TOKEN, {API + "user": (503, {})}, "503")):
            for local in (False, True):
                for change in ("none", "note deleted", "folder renamed"):
                    with self.subTest(name, local=local, change=change):
                        self.vault = self.base / f"{name} {local} {change}"
                        self.cache = self.vault / ".coldvault" / "github.json"
                        config_path = self.setup_opt_in()
                        source = self.base / "input" / "secret.jsonl"
                        source.unlink(missing_ok=True)
                        if local:
                            record = {"type": "user", "cwd": "/work/secret", "message": {"role": "user", "content": "Local work"}}
                            source.write_text(json.dumps(record), encoding="utf-8")
                        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                        note = self.vault / "Projects" / "secret.md"
                        private, cached = note.read_bytes(), self.cache.read_bytes()
                        self.assertIn(b"secret README", private)
                        folder = "Projects"
                        if change == "note deleted":
                            note.unlink()
                        elif change == "folder renamed":
                            folder = "Work"
                            config = json.loads(config_path.read_text(encoding="utf-8"))
                            config_path.write_text(json.dumps({**config, "folders": {**coldvault.FOLDERS, "projects": folder}}), encoding="utf-8")
                        fake = Listing([self.rows()], first=PRIVATE_LIST)
                        fake.login, fake.fail = login, fail
                        for _ in range(2):
                            self.sync(fake, expected_exit=1, token=token)
                            self.assertIn(reason, self.receipt()["sources"]["github"]["reason"])
                            self.assertEqual(cached, self.cache.read_bytes())
                            self.assertIn("first README", (self.vault / folder / "first.md").read_text(encoding="utf-8"))
                            if change != "note deleted":
                                self.assertEqual(private, note.read_bytes())
                            written = self.vault / folder / "secret.md"
                            if change != "none":
                                self.assertEqual(local, written.exists())
                                text = written.read_text(encoding="utf-8") if local else ""
                                self.assertNotIn("README", text)
                                self.assertNotIn("visibility:", text)
                                self.assertNotIn("https://github.com/", text)
                            index = (self.vault / "Index.md").read_text(encoding="utf-8")
                            self.assertEqual(local or change == "none", f"[[{folder}/secret]]" in index)
                        self.assertFalse([url for url in self.urls(fake) if url != API + "user"])
                        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                        self.assertIn("secret README", (self.vault / folder / "secret.md").read_text(encoding="utf-8"))

    def test_a_blocked_sync_keeps_a_private_note_already_in_the_new_projects_folder(self):
        source = self.base / "input" / "secret.jsonl"
        for local in (False, True):
            with self.subTest(local=local):
                self.vault = self.base / f"pending {local}"
                self.cache = self.vault / ".coldvault" / "github.json"
                state = self.cache.with_name("folders.json")
                config_path = self.setup_opt_in()
                if local:
                    record = {"type": "user", "cwd": "/work/secret", "message": {"role": "user", "content": "Local work"}}
                    source.write_text(json.dumps(record), encoding="utf-8")
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                folders = {**coldvault.FOLDERS, "projects": "Work"}
                config = json.loads(config_path.read_text(encoding="utf-8"))
                config_path.write_text(json.dumps({**config, "folders": folders}), encoding="utf-8")
                fake = Listing([self.rows()], first=PRIVATE_LIST)
                fake.fail[API + "repos/synthetic-user/first/readme"] = (503, {})
                rows = self.rows()
                rows[0]["pushed_at"] = "2026-11-02T10:00:00Z"
                fake.pages = [rows]
                self.sync(fake, expected_exit=1)
                self.assertEqual({**coldvault.FOLDERS, "pending": folders}, json.loads(state.read_text(encoding="utf-8")))
                note = self.vault / "Work" / "secret.md"
                private, cached = note.read_bytes(), self.cache.read_bytes()
                self.assertIn(b"secret README", private)
                self.assertEqual(local, b"[[Sessions/" in private)
                for _ in range(2):
                    fake = Listing([])
                    self.sync(fake, expected_exit=1, token="")
                    self.assertEqual([], fake.requests)
                    self.assertEqual(private, note.read_bytes())
                    self.assertEqual(cached, self.cache.read_bytes())
                    self.assertIn("[[Work/secret]]", (self.vault / "Index.md").read_text(encoding="utf-8"))
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                self.assertEqual([note], list(self.vault.rglob("secret.md")))
                self.assertEqual(folders, json.loads(state.read_text(encoding="utf-8")))
                source.unlink(missing_ok=True)

    def test_restored_note_of_a_repository_made_private_is_tagged_and_removed_on_opt_out(self):
        note = self.vault / "Projects" / "solo.md"
        self.sync(Listing([[repo_row("solo")]], first=PRIVATE_LIST), "--include-private")
        self.assertNotIn("visibility:", note.read_text(encoding="utf-8"))
        hidden = Listing([[repo_row("solo", private=True, visibility="private", pushed_at="2026-11-02T10:00:00Z")]], first=PRIVATE_LIST)
        hidden.fail[API + "repos/synthetic-user/solo/readme"] = (503, {})
        self.sync(hidden, "--include-private", expected_exit=1)
        self.assertIn("visibility: private", note.read_text(encoding="utf-8").split("\n---\n", 1)[0])
        self.sync(Listing([[repo_row("first")]]))
        self.assertFalse(note.exists())

    def test_an_anonymous_rate_limit_does_not_stop_private_content(self):
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        fake.fail[API + "repos/synthetic-user/first/readme"] = (403, {"X-RateLimit-Remaining": "0"})
        output = self.sync(fake, "--include-private", expected_exit=1)
        self.assertIn("GitHub rate limit reached", output)
        readme = [request for request in fake.requests if request.full_url == API + "repos/synthetic-user/secret/readme"]
        self.assertEqual(f"Bearer {github.TOKEN}", readme[0].get_header("Authorization"))
        self.assertIn("secret README", (self.vault / "Projects" / "secret.md").read_text(encoding="utf-8"))

    def test_repositories_listed_as_public_are_fetched_without_the_token(self):
        api = API + "repos/synthetic-user/first"

        class Flipped(Listing):
            def __call__(self, request, timeout):
                if request.full_url.startswith(api) and request.get_header("Authorization"):
                    self.requests.append(request)
                    body = io.BytesIO(b"first private README")
                    body.headers = {}
                    return body
                return super().__call__(request, timeout)

        for first, rows, extra in ((PUBLIC_LIST, [], ()), (PRIVATE_LIST, [self.rows()[1]], ("--include-private",))):
            with self.subTest(extra=extra):
                self.cache.unlink(missing_ok=True)
                fake = Flipped([[repo_row("first", open_issues_count=1), *rows]], first=first)
                fake.fail.update({api + "/readme": (404, {}), api + "/contents/docs": (404, {}),
                                  api + "/issues?state=open&per_page=100": (404, {})})
                self.sync(fake, *extra)
                content = [request for request in fake.requests if request.full_url.startswith(api)]
                self.assertEqual(3, len(content))
                self.assertFalse([request.full_url for request in content if request.get_header("Authorization")])
                listing = [request for request in fake.requests if request.full_url == first]
                self.assertEqual(f"Bearer {github.TOKEN}", listing[0].get_header("Authorization"))
                self.assertNotIn("first private README", self.vault_text())
                for request in fake.requests:
                    if "/secret/" in request.full_url:
                        self.assertEqual(f"Bearer {github.TOKEN}", request.get_header("Authorization"))

    def test_opt_out_with_the_username_cleared_purges_the_cache(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        self.assertIn("secret", self.cache.read_text(encoding="utf-8"))
        fake = Listing([self.rows()])
        self.sync(fake, username="")
        self.assertEqual([], fake.requests)
        self.assertNotIn("secret", self.cache.read_text(encoding="utf-8"))
        self.assertFalse((self.vault / "Projects" / "secret.md").exists())

    def test_a_token_for_another_account_never_promotes_checkpoint_rows(self):
        self.sync(Listing([[self.rows()[0]]], first=PRIVATE_LIST), "--include-private")
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        saved["listing"] = {"private": True, "page": 1, "started-at": int(time.time()), "boundary": "0" * 64,
                            "repos": [repo_row("secret", private=True)]}
        self.cache.write_text(json.dumps(saved), encoding="utf-8")
        before = self.cache.read_bytes()
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        fake.login = "someone-else"
        self.sync(fake, "--include-private", expected_exit=1)
        self.assertEqual([API + "user"], self.urls(fake))
        self.assertEqual(["first"], self.listed())
        self.assertFalse((self.vault / "Projects" / "secret.md").exists())
        self.assertEqual(before, self.cache.read_bytes())

    def test_opt_out_fails_when_the_cache_cannot_be_purged(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        write = coldvault._write_receipt

        def refuse(path, text):
            if Path(path).name == "github.json":
                raise PermissionError("denied")
            return write(path, text)

        with patch.object(coldvault, "_write_receipt", side_effect=refuse):
            self.sync(Listing([self.rows()]), username="", expected_exit=1)
        source = self.receipt()["sources"]["github"]
        self.assertEqual("failed", source["state"])
        self.assertIn("could not remove private repositories", source["reason"])

    def refuse_unlink(self, refused):
        unlink = Path.unlink

        def refuse(path, *args, **kwargs):
            if refused(path):
                raise PermissionError("denied")
            return unlink(path, *args, **kwargs)

        return patch.object(Path, "unlink", refuse)

    def assert_opt_out_fails(self, reason):
        self.sync(Listing([self.rows()]), username="", expected_exit=1)
        source = self.receipt()["sources"]["github"]
        self.assertEqual("failed", source["state"])
        self.assertIn(reason, source["reason"])

    def test_opt_out_removes_a_damaged_cache_or_fails(self):
        def legacy(text):
            saved = json.loads(text)
            saved.pop("version")
            return json.dumps(saved).encode()

        for name, spoil in (("corrupt", lambda text: b"{not json" + text), ("not utf-8", lambda text: b"\xff\xfe" + text),
                            ("damaged version", lambda text: json.dumps({**json.loads(text), "version": 2}).encode()),
                            ("version true", lambda text: json.dumps({**json.loads(text), "version": True}).encode()),
                            ("version 1.0", lambda text: json.dumps({**json.loads(text), "version": 1.0}).encode()),
                            ("not an object", lambda text: b"[" + text + b"]"), ("legacy with private rows", legacy)):
            with self.subTest(name):
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                self.cache.write_bytes(spoil(self.cache.read_bytes()))
                with self.refuse_unlink(lambda path: path.name == "github.json"):
                    self.assert_opt_out_fails("could not remove private repositories")
                self.assertTrue(self.cache.exists())
                self.sync(Listing([self.rows()]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertFalse(self.cache.exists())

    def test_opt_out_strips_private_cache_entries_however_they_are_marked(self):
        entry = {"pushed-at": "2026-01-01T00:00:00Z", "docs": f"Private {SECRET}", "issues": "", "etag": ""}
        for name, extra in (("invalid", {"private": True, "docs": 5}), ("visibility private", {"visibility": "private"}),
                            ("visibility internal", {"visibility": "internal"})):
            with self.subTest(name):
                self.sync(Listing([self.rows()]))
                saved = json.loads(self.cache.read_text(encoding="utf-8"))
                saved["repos"]["synthetic-user/hidden-copy"] = {**entry, **extra}
                self.cache.write_text(json.dumps(saved), encoding="utf-8")
                self.sync(Listing([self.rows()]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertNotIn("hidden-copy", self.cache.read_text(encoding="utf-8"))
                self.assertFalse((self.vault / ".coldvault" / "private-purge-pending").exists())

    def search_index(self, folder=None, note="Projects/secret.md"):
        with patch.dict(os.environ, {"HOME": str(self.base), "XDG_CACHE_HOME": str(self.base / ".cache")}):
            self.assertEqual([note], coldvault._ranked(self.vault, ["secret", "readme"]))
        index = (folder or self.vault / ".coldvault") / "search.sqlite"
        self.assertIn(b"secret readme", index.read_bytes().lower())
        return index

    def assert_no_private_index(self, *folders):
        for folder in folders:
            for name in ("search.sqlite", "search.sqlite-journal", "search.sqlite-wal", "search.sqlite-shm"):
                path = folder / name
                self.assertFalse(path.exists() and b"secret readme" in path.read_bytes().lower(), path)

    def test_opt_out_removes_private_notes_from_the_search_index(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        self.search_index()
        self.sync(Listing([self.rows()]), username="")
        self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
        for name in ("search.sqlite", "search.sqlite-journal", "search.sqlite-wal", "search.sqlite-shm"):
            self.assertFalse((self.vault / ".coldvault" / name).exists(), name)
        with patch.dict(os.environ, {"HOME": str(self.base), "XDG_CACHE_HOME": str(self.base / ".cache")}):
            self.assertEqual([], coldvault._ranked(self.vault, ["secret", "readme"]))

    def test_opt_out_purges_the_index_after_the_last_private_repository_is_gone(self):
        class Replaced(Listing):
            def routes(self):
                return {**super().routes(), API + "repos/synthetic-user/secret/readme": (200, "public readme", {})}

        private = [repo_row("secret", private=True, visibility="private")]
        for change in ("made public", "deleted"):
            for username in ("", "synthetic-user"):
                with self.subTest(change=change, username=username):
                    self.sync(Listing([private], first=PRIVATE_LIST), "--include-private")
                    index = self.search_index()
                    rows = [repo_row("secret", pushed_at="2026-11-02T10:00:00Z")] if change == "made public" else []
                    self.sync(Replaced([rows], first=PRIVATE_LIST), "--include-private")
                    note = self.vault / "Projects" / "secret.md"
                    if change == "deleted":
                        note.unlink()
                    else:
                        self.assertIn("public readme", note.read_text(encoding="utf-8"))
                    self.assertNotIn("visibility: private", self.vault_text())
                    self.assertFalse(coldvault._mentions_private(json.loads(self.cache.read_text(encoding="utf-8"))))
                    self.assertIn(b"secret readme", index.read_bytes().lower())
                    self.sync(Replaced([rows]), username=username)
                    self.assert_no_private_index(index.parent)
                    self.assertFalse(index.exists())
                    self.assertFalse((index.parent / "private-purge-pending").exists())
                    self.assertNotIn("secret README", self.vault_text())

    def test_an_opted_in_sync_writes_the_marker_before_listing_or_imports_nothing_private(self):
        marker = self.vault / ".coldvault" / "private-purge-pending"
        self.sync(Listing([self.rows()]))
        self.assertFalse(marker.exists())
        before = self.cache.read_bytes()
        marker.mkdir()
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        self.sync(fake, "--include-private", expected_exit=1)
        self.assertEqual([API + "user"], self.urls(fake))
        self.assertIn("could not write .coldvault/private-purge-pending", self.receipt()["sources"]["github"]["reason"])
        self.assertEqual(["first"], self.listed())
        self.assertFalse((self.vault / "Projects" / "secret.md").exists())
        self.assertEqual(before, self.cache.read_bytes())
        marker.rmdir()
        seen = []

        def observe(request, timeout):
            if request.full_url == PRIVATE_LIST:
                seen.append(marker.is_file() and marker.stat().st_mode & 0o777)
            return fake(request, timeout)

        for _ in range(2):
            self.sync(observe, "--include-private")
            self.assertTrue(marker.exists())
        self.assertEqual([0o600, 0o600], seen)

    def test_opt_out_of_a_github_only_vault_runs_without_any_source(self):
        marker = self.vault / ".coldvault" / "private-purge-pending"
        for name, username, extra in (("cleared username", "", ()), ("no username", None, ("--json",)),
                                      ("only the note", "", ()), ("only a damaged cache", "", ()), ("only the marker", "", ())):
            with self.subTest(name):
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private", transcripts=False)
                index = self.search_index()
                note = self.vault / "Projects" / "secret.md"
                if name.startswith("only"):
                    marker.unlink()
                if name == "only the note":
                    self.cache.unlink()
                elif name.startswith("only"):
                    note.unlink()
                    self.cache.unlink()
                    (self.cache if "cache" in name else marker).write_text("{not json", encoding="utf-8")
                refused = self.sync(Listing([]), "--include-private", expected_exit=2, username="", transcripts=False)
                self.assertIn("no transcripts found in ~/.claude/projects", refused)
                self.assertTrue(index.exists())
                fake = Listing([])
                self.sync(fake, *extra, username=username, transcripts=False)
                self.assertEqual([], fake.requests)
                self.assertEqual({"skipped"}, {source["state"] for source in self.receipt()["sources"].values()})
                self.assertFalse(note.exists())
                self.assertFalse(self.cache.exists() and "secret" in self.cache.read_text(encoding="utf-8"))
                self.assertFalse(index.exists())
                self.assertFalse(marker.exists())
                self.assertEqual([], self.listed())
                again = self.sync(Listing([]), expected_exit=2, username="", transcripts=False)
                self.assertIn("no transcripts found in ~/.claude/projects", again)

    def test_a_vault_without_sources_or_private_state_still_exits_2(self):
        for name in ("missing", "empty", "public"):
            with self.subTest(name):
                if name == "empty":
                    self.vault.mkdir()
                elif name == "public":
                    self.sync(Listing([self.rows()[:1]]), transcripts=False)
                refused = self.sync(Listing([]), expected_exit=2, username="", transcripts=False)
                self.assertIn("no transcripts found in ~/.claude/projects", refused)
                self.assertEqual(name != "missing", self.vault.exists())
                self.assertEqual(name == "public", (self.vault / "Index.md").exists())

    def test_opt_out_without_any_source_keeps_sessions_and_imported_notes(self):
        imports = self.base / "notes"
        imports.mkdir()
        (imports / "kept.md").write_text("Imported text", encoding="utf-8")
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private", "--notes", str(imports))
        stored = {path: path.read_bytes() for folder in ("Sessions", "Imported") for path in (self.vault / folder).rglob("*.md")}
        self.assertIn("kept.md", {path.name for path in stored})
        self.assertGreater(len(stored), 1)
        self.sync(Listing([]), username="", transcripts=False)
        self.assertFalse((self.vault / "Projects" / "secret.md").exists())
        self.assertEqual(["demo"], self.projects())
        for path in stored:
            self.assertTrue(path.exists(), path)
        self.assertIn("Synthetic", self.vault_text())
        self.assertIn("Imported text", self.vault_text())

    @contextlib.contextmanager
    def unreadable(self, path, denied=0):
        mode = path.stat().st_mode & 0o777
        path.chmod(denied)
        try:
            yield
        finally:
            path.chmod(mode)

    def test_opt_out_fails_while_a_project_note_cannot_be_checked_or_deleted(self):
        unchecked = "could not check project notes for private repositories"
        for name, reason in (("unreadable note", unchecked), ("unreadable note is the only trace", unchecked),
                             ("unreadable folder", unchecked), ("unreadable locked folder", unchecked),
                             ("undeletable note", "could not remove private notes from the vault")):
            if name.startswith("unreadable") and os.geteuid() == 0:
                continue
            for transcripts in (True, False):
                self.vault = self.base / f"{name} {transcripts}"
                self.cache = self.vault / ".coldvault" / "github.json"
                marker = self.cache.with_name("private-purge-pending")
                note = self.vault / "Projects" / "secret.md"
                with self.subTest(name, transcripts=transcripts):
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private", transcripts=transcripts)
                    index = self.search_index()
                    if name == "unreadable note is the only trace":
                        self.cache.unlink()
                        marker.unlink()
                    if name == "undeletable note":
                        refusal = self.refuse_unlink(lambda path: path == note)
                    elif name == "unreadable folder":
                        refusal = self.unreadable(note.parent, 0o300)
                    else:
                        refusal = self.unreadable(note.parent if name == "unreadable locked folder" else note)
                    with refusal:
                        unwritable = name == "unreadable locked folder" and transcripts
                        self.sync(Listing([]), expected_exit=2 if unwritable else 1, username="", transcripts=transcripts)
                        if not unwritable:
                            source = self.receipt()["sources"]["github"]
                            self.assertEqual(("failed", reason), (source["state"], source["reason"]))
                        self.assertTrue(marker.exists())
                    self.assertIn("visibility: private", note.read_text(encoding="utf-8"))
                    self.assertTrue(index.exists())
                    self.sync(Listing([]), username="", transcripts=transcripts)
                    self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                    self.assertFalse(note.exists())
                    self.assertFalse(self.cache.exists() and "secret" in self.cache.read_text(encoding="utf-8"))
                    self.assertFalse(index.exists())
                    self.assertFalse(marker.exists())

    def test_opt_out_ignores_entries_that_are_not_readable_generated_notes(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        projects = self.vault / "Projects"
        private = (projects / "secret.md").read_bytes()
        outside = self.base / "outside.md"
        outside.write_bytes(private)
        (projects / "linked.md").symlink_to(outside)
        (projects / "dangling.md").symlink_to(self.base / "missing.md")
        (projects / "folder.md").mkdir()
        (projects / "binary.md").write_bytes(b"\xff\xfe" + private)
        os.mkfifo(projects / "pipe.md")
        self.sync(Listing([self.rows()]), username="")
        self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
        self.assertFalse((projects / "secret.md").exists())
        self.assertEqual(private, outside.read_bytes())
        for name in ("linked", "dangling", "folder", "binary", "pipe"):
            self.assertTrue(os.path.lexists(projects / f"{name}.md"), name)
        self.assertFalse((self.vault / ".coldvault" / "private-purge-pending").exists())

    def test_a_failed_index_removal_is_retried_from_a_durable_marker(self):
        marker = self.vault / ".coldvault" / "private-purge-pending"
        for name in ("saved cache", "no cache", "unreadable cache", "local project with the same name"):
            with self.subTest(name):
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                index = self.search_index()
                if name == "no cache":
                    self.cache.unlink()
                elif name == "unreadable cache":
                    self.cache.write_bytes(b"{not json" + self.cache.read_bytes())
                elif name == "local project with the same name":
                    record = {"type": "user", "cwd": "/work/secret", "message": {"role": "user", "content": "Local work"}}
                    (self.base / "input" / "secret.jsonl").write_text(json.dumps(record), encoding="utf-8")
                with self.refuse_unlink(lambda path: path.name == "search.sqlite"):
                    self.assert_opt_out_fails("could not remove private notes from the search index")
                self.assertTrue(marker.exists())
                self.assertIn(b"secret readme", index.read_bytes().lower())
                self.assertFalse(self.cache.exists() and "secret" in self.cache.read_text(encoding="utf-8", errors="replace"))
                note = self.vault / "Projects" / "secret.md"
                self.assertFalse(note.exists() and "visibility: private" in note.read_text(encoding="utf-8"))
                self.sync(Listing([self.rows()]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertFalse(index.exists())
                self.assertFalse(marker.exists())
                (self.base / "input" / "secret.jsonl").unlink(missing_ok=True)

    def test_a_surviving_sidecar_keeps_the_marker_until_it_is_removed(self):
        marker = self.vault / ".coldvault" / "private-purge-pending"
        wal = self.vault / ".coldvault" / "search.sqlite-wal"
        for name in ("sidecar delete refused", "index already gone"):
            with self.subTest(name):
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                index = self.search_index()
                wal.write_bytes(b"secret readme")
                if name == "sidecar delete refused":
                    with self.refuse_unlink(lambda path: path == wal):
                        self.assert_opt_out_fails("could not remove private notes from the search index")
                    self.assertTrue(index.exists())
                else:
                    index.unlink()
                    marker.write_text("", encoding="utf-8")
                    self.assertTrue(wal.exists())
                self.assertTrue(marker.exists())
                self.sync(Listing([self.rows()]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertFalse(wal.exists())
                self.assertFalse(index.exists())
                self.assertFalse(marker.exists())

    def test_the_index_is_purged_after_the_notes_and_under_the_search_lock(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        index = self.search_index()
        seen = []
        unlink = Path.unlink

        def observe(path, *args, **kwargs):
            if path == index:
                other = sqlite3.connect(index, timeout=0, isolation_level=None)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    locked = False
                except sqlite3.OperationalError:
                    locked = True
                finally:
                    other.close()
                seen.append(((self.vault / "Projects" / "secret.md").exists(), locked))
            return unlink(path, *args, **kwargs)

        with patch.object(Path, "unlink", observe):
            self.sync(Listing([self.rows()]), username="")
        self.assertEqual([(False, True)], seen)
        self.assertFalse(index.exists())

    def test_opt_out_removes_the_fallback_search_index(self):
        fallback = self.base / ".cache" / "coldvault" / "fallback-v1"
        for refused in (False, True):
            with self.subTest(refused=refused):
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                foreign = sqlite3.connect(self.vault / ".coldvault" / "search.sqlite")
                foreign.execute("CREATE TABLE IF NOT EXISTS other(x)")
                foreign.commit()
                foreign.close()
                self.search_index(fallback)
                if refused:
                    with self.refuse_unlink(lambda path: path.parent.name == "fallback-v1" and path.name == "search.sqlite"):
                        self.assert_opt_out_fails("could not remove private notes from the search index")
                    self.assertTrue((self.vault / ".coldvault" / "private-purge-pending").exists())
                self.sync(Listing([self.rows()]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assert_no_private_index(self.vault / ".coldvault", fallback)
                self.assertFalse((fallback / "search.sqlite").exists())
                foreign = sqlite3.connect(self.vault / ".coldvault" / "search.sqlite")
                self.assertEqual([("other",)], foreign.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall())
                foreign.close()

    def test_search_and_opt_out_leave_a_foreign_database_alone(self):
        fallback = self.base / ".cache" / "coldvault" / "fallback-v1"
        index = self.vault / ".coldvault" / "search.sqlite"
        bookings = "CREATE TABLE bookings(guest TEXT); INSERT INTO bookings VALUES ('irreplaceable synthetic record');"
        notes = "CREATE TABLE notes(body TEXT); INSERT INTO notes VALUES ('irreplaceable synthetic record');"
        lookalike = (
            "CREATE TABLE meta(tag TEXT NOT NULL);"
            "CREATE TABLE files(id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, stamp TEXT NOT NULL);"
            "CREATE VIRTUAL TABLE notes USING fts5(path UNINDEXED, body);"
        )
        tag = "INSERT INTO meta VALUES ('1 16.0.0 /vault');"
        for schema in (
            "CREATE TABLE meta(tag TEXT);" + notes,
            "CREATE TABLE meta(tag TEXT NOT NULL);" + notes,
            "CREATE TABLE sqlitedata(body TEXT); INSERT INTO sqlitedata VALUES ('irreplaceable synthetic record');",
            "CREATE VIEW totals AS SELECT 1 AS total;",
            lookalike,
            lookalike + "INSERT INTO meta VALUES ('my own label');",
            lookalike + tag + tag,
            lookalike + tag + "CREATE VIEW totals AS SELECT count(*) AS total FROM files;",
            lookalike + tag + "CREATE TRIGGER audit AFTER DELETE ON files BEGIN SELECT 1; END;",
            "CREATE TABLE meta(key TEXT, value TEXT);" + bookings,
            "CREATE TABLE meta(key TEXT, value TEXT);",
            "CREATE TABLE meta(tag TEXT NOT NULL);" + bookings,
        ):
            with self.subTest(schema=schema):
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                index.unlink(missing_ok=True)
                foreign = sqlite3.connect(index)
                foreign.executescript(schema)
                foreign.close()
                before = index.read_bytes()
                self.search_index(fallback)
                self.assertEqual(before, index.read_bytes())
                self.sync(Listing([self.rows()]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertFalse((fallback / "search.sqlite").exists())
                self.assert_no_private_index(self.vault / ".coldvault", fallback)
                self.assertTrue(index.exists())
                self.assertEqual(before, index.read_bytes())
                self.assertFalse((self.vault / ".coldvault" / "private-purge-pending").exists())

    def test_opt_out_without_sqlite_fails_only_while_an_index_file_exists(self):
        marker = self.vault / ".coldvault" / "private-purge-pending"
        fallback = self.base / ".cache" / "coldvault" / "fallback-v1"
        fallback.mkdir(parents=True)
        outside = self.base / "outside.sqlite"
        outside.write_bytes(b"outside")
        for folder in (self.vault / ".coldvault", fallback):
            for name in ("search.sqlite", "search.sqlite-journal", "search.sqlite-wal", "search.sqlite-shm"):
                with self.subTest(folder=folder.name, name=name):
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                    left = folder / name
                    left.write_bytes(b"secret readme")
                    with patch.object(coldvault, "sqlite3", None):
                        self.assert_opt_out_fails("could not remove private notes from the search index")
                        self.assertTrue(marker.exists())
                        self.assertEqual(b"secret readme", left.read_bytes())
                        left.unlink()
                        self.sync(Listing([self.rows()]), username="")
                    self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                    self.assertFalse(marker.exists())
        with self.subTest("unreadable folder"):
            self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
            lstat = Path.lstat

            def refuse(path):
                if path == fallback / "search.sqlite":
                    raise PermissionError("denied")
                return lstat(path)

            with patch.object(coldvault, "sqlite3", None), patch.object(Path, "lstat", refuse):
                self.assert_opt_out_fails("could not remove private notes from the search index")
            self.assertTrue(marker.exists())
        with self.subTest("symlink"):
            (fallback / "search.sqlite").symlink_to(outside)
            with patch.object(coldvault, "sqlite3", None):
                self.sync(Listing([self.rows()]), username="")
            self.assertFalse(marker.exists())
            self.assertEqual(b"outside", outside.read_bytes())

    def test_opt_out_fails_on_a_damaged_index_and_ignores_other_files(self):
        marker = self.vault / ".coldvault" / "private-purge-pending"
        fallback = self.base / ".cache" / "coldvault" / "fallback-v1"
        damage = {
            "bad header": lambda data: data[:16] + b"secret readme" * 100,
            "bad schema page": lambda data: data[:100] + b"\xff" * 3996 + data[4096:],
            "not sqlite": lambda data: b"not sqlite",
            "long text": lambda data: b"not sqlite" * 1000,
        }
        for folder in (self.vault / ".coldvault", fallback):
            for name, change in damage.items():
                with self.subTest(folder=folder.name, name=name):
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                    index = self.vault / ".coldvault" / "search.sqlite"
                    index.unlink(missing_ok=True)
                    data = change(self.search_index().read_bytes())
                    index.unlink()
                    index = folder / "search.sqlite"
                    index.parent.mkdir(parents=True, exist_ok=True)
                    index.write_bytes(data)
                    if name.startswith("bad"):
                        self.assert_opt_out_fails("could not remove private notes from the search index")
                        self.assertTrue(marker.exists())
                        self.assertEqual(data, index.read_bytes())
                        index.unlink()
                    self.sync(Listing([self.rows()]), username="")
                    self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                    self.assertFalse(marker.exists())
                    if not name.startswith("bad"):
                        self.assertEqual(data, index.read_bytes())
                        index.unlink()

    def test_opt_out_rolls_back_an_interrupted_first_index_build(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        index = self.vault / ".coldvault" / "search.sqlite"
        journal = index.with_name("search.sqlite-journal")
        database = coldvault._open_index((self.vault, (".coldvault",)), "1 1.0.0 /vault")
        database.execute("PRAGMA cache_size = 5")
        for number in range(200):
            database.execute("INSERT INTO notes(path, body) VALUES (?, ?)", (f"{number}.md", "secret readme " * 2000))
        crashed = {path: path.read_bytes() for path in (index, journal)}
        database.close()
        for path, data in crashed.items():
            path.write_bytes(data)
        self.assertNotEqual(b"SQLite format 3\0", crashed[index][:16])
        self.assertIn(b"secret readme", crashed[index])
        self.sync(Listing([self.rows()]), username="")
        self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
        self.assert_no_private_index(index.parent)
        self.assertFalse((index.parent / "private-purge-pending").exists())

    def test_opt_out_removes_an_index_built_for_another_vault_path_or_unicode_version(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        index = self.search_index()
        database = sqlite3.connect(index)
        database.execute("UPDATE meta SET tag = '1 1.0.0 /moved\nvault'")
        database.commit()
        database.close()
        self.sync(Listing([self.rows()]), username="")
        self.assertFalse(index.exists())

    def test_opt_out_removes_an_expired_private_checkpoint_from_disk(self):
        rows = self.rows()
        fake = Listing([[rows[0]], [rows[1]], [repo_row("third")]], first=PRIVATE_LIST)
        fake.fail[PRIVATE_LIST + "&page=3"] = (503, {})
        self.sync(fake, "--include-private", expected_exit=1)
        saved = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertIn("secret", [repo["name"] for repo in saved["listing"]["repos"]])
        saved.update(inventory=[], repos={}, listing={**saved["listing"], "started-at": int(time.time()) - 2 * 24 * 60 * 60})
        self.cache.write_text(json.dumps(saved), encoding="utf-8")
        fake = Listing([rows])
        self.sync(fake, username="")
        self.assertEqual([], fake.requests)
        text = self.cache.read_text(encoding="utf-8")
        self.assertNotIn("secret", text)
        self.assertNotIn("Private", text)

    def test_first_public_checkpoint_after_opt_out_carries_no_private_data(self):
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
        fake = Listing([[self.rows()[0]], [repo_row("second")]])
        seen = []

        def interrupt(request, timeout):
            if request.full_url == PAGE_TWO:
                seen.append(self.cache.read_text(encoding="utf-8"))
                raise KeyboardInterrupt
            return fake(request, timeout)

        with self.assertRaises(KeyboardInterrupt):
            self.sync(interrupt)
        self.assertIn('"listing"', seen[0])
        self.assertNotIn("secret", seen[0])
        self.assertNotIn("secret", self.cache.read_text(encoding="utf-8"))

    def test_opt_out_removes_private_notes_from_the_new_projects_folder(self):
        config_path = self.setup_opt_in()
        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
        note = self.vault / "Projects" / "secret.md"
        (self.vault / "Repos").mkdir()
        (self.vault / "Repos" / "secret.md").write_bytes(note.read_bytes())
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config_path.write_text(json.dumps({**config, "include_private": False, "folders": {**coldvault.FOLDERS, "projects": "Repos"}}),
                               encoding="utf-8")
        self.sync(Listing([self.rows()]))
        self.assertFalse(note.exists())
        self.assertFalse((self.vault / "Repos" / "secret.md").exists())
        self.assertTrue((self.vault / "Repos" / "first.md").exists())

    def test_opt_out_fails_until_damaged_folder_names_are_restored(self):
        old, new = ({**coldvault.FOLDERS, "projects": name} for name in ("Repos", "Work"))
        linked = self.base / "linked.json"
        linked.write_text(json.dumps(old), encoding="utf-8")
        for name, damage in (("unreadable", lambda state: state.chmod(0)),
                             ("corrupt", lambda state: state.write_bytes(b"{not json")),
                             ("not utf-8", lambda state: state.write_bytes(b"\xff\xfe")),
                             ("not an object", lambda state: state.write_bytes(b"[]")),
                             ("missing names", lambda state: state.write_bytes(b'{"projects": "Repos"}')),
                             ("damaged pending", lambda state: state.write_text(json.dumps({**old, "pending": []}), encoding="utf-8")),
                             ("symlink", lambda state: (state.unlink(), state.symlink_to(linked)))):
            if name == "unreadable" and os.geteuid() == 0:
                continue
            for opted_in_after_damage, final in ((False, new), (True, new), (True, old)):
                with self.subTest(name, opted_in_after_damage=opted_in_after_damage, final=final["projects"]):
                    self.vault = self.base / f"{name} {opted_in_after_damage} {final['projects']}"
                    self.cache = self.vault / ".coldvault" / "github.json"
                    marker = self.cache.with_name("private-purge-pending")
                    state = self.cache.with_name("folders.json")
                    config_path = self.setup_opt_in()
                    config = json.loads(config_path.read_text(encoding="utf-8"))

                    def configure(folders, private):
                        config_path.write_text(json.dumps({**config, "folders": folders, "include_private": private}), encoding="utf-8")

                    configure(old, True)
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                    note = self.vault / "Repos" / "secret.md"
                    index = self.search_index(note="Repos/secret.md")
                    saved = state.read_bytes()
                    self.assertEqual(old, json.loads(saved))
                    damage(state)
                    before = os.lstat(state)
                    if opted_in_after_damage:
                        marker.unlink()
                        configure(new, True)
                        fake = Listing([self.rows()], first=PRIVATE_LIST)
                        self.sync(fake, expected_exit=1)
                        self.assertEqual([API + "user"], self.urls(fake))
                        self.assertEqual("could not read .coldvault/folders.json", self.receipt()["sources"]["github"]["reason"])
                        self.assertEqual([note], list(self.vault.rglob("secret.md")))
                        self.assertIn("first README", (self.vault / "Work" / "first.md").read_text(encoding="utf-8"))
                        after = os.lstat(state)
                        self.assertEqual((before.st_ino, before.st_mode, before.st_mtime_ns), (after.st_ino, after.st_mode, after.st_mtime_ns))
                    configure(new, False)
                    for _ in range(2):
                        self.assert_opt_out_fails("could not check project notes for private repositories")
                        self.assertTrue(marker.exists())
                        self.assertIn("visibility: private", note.read_text(encoding="utf-8"))
                        self.assertTrue(index.exists())
                        after = os.lstat(state)
                        self.assertEqual((before.st_ino, before.st_mode, before.st_mtime_ns), (after.st_ino, after.st_mode, after.st_mtime_ns))
                    state.unlink()
                    state.write_bytes(saved)
                    configure(final, False)
                    self.sync(Listing([]), username="")
                    self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                    self.assertEqual([], list(self.vault.rglob("secret.md")))
                    self.assertNotIn("secret", self.cache.read_text(encoding="utf-8"))
                    self.assertFalse(index.exists())
                    self.assertFalse(marker.exists())
                    self.assertEqual(final, json.loads(state.read_text(encoding="utf-8")))

    def test_opt_out_fails_until_a_symlinked_projects_folder_is_replaced(self):
        for linked, configured in (("Projects", "Projects"), ("Projects", "Work"), ("Work", "Work")):
            for before in ("opt-out only", "only trace", "opted-in sync", "opted-in sync without a username"):
                with self.subTest(linked=linked, configured=configured, before=before):
                    self.vault = self.base / f"{linked} {configured} {before}"
                    self.cache = self.vault / ".coldvault" / "github.json"
                    marker = self.cache.with_name("private-purge-pending")
                    config_path = self.setup_opt_in()
                    config = json.loads(config_path.read_text(encoding="utf-8"))

                    def configure(private):
                        folders = {**coldvault.FOLDERS, "projects": configured}
                        config_path.write_text(json.dumps({**config, "folders": folders, "include_private": private}), encoding="utf-8")

                    self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                    link, store = self.vault / linked, self.vault / "Store"
                    note = self.vault / "Projects" / "secret.md"
                    if linked == "Projects":
                        link.rename(store)
                        note = store / "secret.md"
                    else:
                        store.mkdir()
                    link.symlink_to(store, target_is_directory=True)
                    private, cached = note.read_bytes(), self.cache.read_bytes()
                    index = self.search_index(note=note.relative_to(self.vault).as_posix())
                    configure(True)
                    if before == "only trace":
                        self.cache.unlink()
                        marker.unlink()
                    elif before == "opted-in sync":
                        fake = Listing([self.rows()], first=PRIVATE_LIST)
                        self.sync(fake, expected_exit=1)
                        self.assertEqual([API + "user"], self.urls(fake))
                        self.assertEqual("the projects folder is a symlink", self.receipt()["sources"]["github"]["reason"])
                        self.assertEqual(cached, self.cache.read_bytes())
                    elif before == "opted-in sync without a username":
                        self.sync(Listing([]), username="")
                        self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                    configure(False)
                    for _ in range(2):
                        self.assertEqual([note], list(self.vault.rglob("secret.md")))
                        self.assertEqual(private, note.read_bytes())
                        self.assert_opt_out_fails("could not check project notes for private repositories")
                        self.assertTrue(marker.exists())
                        self.assertTrue(index.exists())
                    self.assertEqual(private, note.read_bytes())
                    link.unlink()
                    if linked == "Projects":
                        store.rename(link)
                    self.sync(Listing([]), username="")
                    self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                    self.assertEqual([], list(self.vault.rglob("secret.md")))
                    self.assertFalse(self.cache.exists() and "secret" in self.cache.read_text(encoding="utf-8"))
                    self.assertFalse(index.exists())
                    self.assertFalse(marker.exists())
                    self.assertEqual(configured, coldvault._folder_state(self.vault)[0]["projects"])

    def test_no_sync_replaces_a_private_note_through_a_symlinked_projects_folder(self):
        source = self.base / "input" / "secret.jsonl"
        for link_name, store_name in (("Projects", "Store"), ("Work", "Projects")):
            for clash in ("local session", "public repository"):
                for mode, token, username, private_mode in (("symlink", github.TOKEN, "synthetic-user", True),
                                                            ("missing token", "", "synthetic-user", True),
                                                            ("no username", github.TOKEN, "", True),
                                                            ("opt-out", github.TOKEN, "", False)):
                    with self.subTest(link=link_name, clash=clash, mode=mode):
                        self.vault = self.base / f"{link_name} {clash} {mode}"
                        for name in ("secret", "other"):
                            source.with_stem(name).unlink(missing_ok=True)
                        config_path = self.setup_opt_in()
                        rows = [*self.rows(), repo_row("secret.")] if clash == "public repository" else self.rows()
                        self.sync(Listing([rows], first=PRIVATE_LIST))
                        link, store = self.vault / link_name, self.vault / store_name
                        if link_name == "Projects":
                            link.rename(store)
                        link.symlink_to(store, target_is_directory=True)
                        note = store / "secret.md"
                        private = note.read_bytes()
                        self.assertIn(b"secret README", private)
                        self.assertIn(b"visibility: private", private)
                        config = json.loads(config_path.read_text(encoding="utf-8"))
                        folders = {**coldvault.FOLDERS, "projects": link_name}
                        config_path.write_text(json.dumps({**config, "folders": folders, "include_private": private_mode}), encoding="utf-8")
                        if clash == "local session":
                            for name in ("secret", "other"):
                                record = {"type": "user", "cwd": f"/work/{name}", "message": {"role": "user", "content": "Local work"}}
                                source.with_stem(name).write_text(json.dumps(record), encoding="utf-8")
                        for _ in range(2):
                            self.sync(Listing([rows], first=PRIVATE_LIST), expected_exit=0 if mode == "no username" else 1,
                                      token=token, username=username)
                            self.assertEqual(private, note.read_bytes())
                            self.assertEqual([note], list(self.vault.rglob("secret.md")))
                            if clash == "local session":
                                self.assertIn("[[Sessions/", (store / "other.md").read_text(encoding="utf-8"))

    def local_sessions(self, *names):
        for name in ("secret", "other"):
            path = self.base / "input" / f"{name}.jsonl"
            path.unlink(missing_ok=True)
            if name in names:
                record = {"type": "user", "cwd": f"/work/{name}", "message": {"role": "user", "content": "Local work"}}
                path.write_text(json.dumps(record), encoding="utf-8")

    def test_only_a_verified_sync_replaces_a_private_note_in_a_normal_projects_folder(self):
        modes = (("no username", github.TOKEN, "", "Synthetic-User", 0),
                 ("mismatched username", github.TOKEN, "someone-else", "Synthetic-User", 1),
                 ("switched account", github.TOKEN, "someone-else", "someone-else", 0),
                 ("missing token", "", "synthetic-user", "Synthetic-User", 1))
        for mode, token, username, login, expected_exit in modes:
            for index_deleted in (False, True):
                with self.subTest(mode=mode, index_deleted=index_deleted):
                    self.vault = self.base / f"{mode} {index_deleted}"
                    self.local_sessions()
                    self.setup_opt_in()
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                    note = self.vault / "Projects" / "secret.md"
                    private = note.read_bytes()
                    self.assertIn(b"secret README", private)
                    self.assertIn(b"visibility: private", private)
                    self.local_sessions("secret", "other")
                    for _ in range(2):
                        if index_deleted:
                            (self.vault / "Index.md").unlink()
                        fake = Listing([[]], first=PRIVATE_LIST)
                        fake.login = login
                        self.sync(fake, expected_exit=expected_exit, token=token, username=username)
                        self.assertEqual(private, note.read_bytes())
                        self.assertIn("[[Sessions/", (note.with_name("other.md")).read_text(encoding="utf-8"))
                        if mode in ("no username", "missing token"):
                            self.assertEqual([], fake.requests)

    def test_a_blocked_sync_never_replaces_a_private_note_with_a_public_repository(self):
        self.local_sessions()
        self.setup_opt_in()
        rows = [*self.rows(), repo_row("secret.")]
        self.sync(Listing([rows], first=PRIVATE_LIST))
        note = self.vault / "Projects" / "secret.md"
        private = note.read_bytes()
        self.assertIn(b"visibility: private", private)
        for _ in range(2):
            (self.vault / "Index.md").unlink()
            self.sync(Listing([rows], first=PRIVATE_LIST), expected_exit=1, token="")
            self.assertEqual(private, note.read_bytes())

    def test_a_failed_opt_out_keeps_a_private_note_in_a_normal_projects_folder(self):
        self.local_sessions()
        config_path = self.setup_opt_in()
        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["folders"] = {**coldvault.FOLDERS, "projects": "Work"}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        fake.fail[PRIVATE_LIST] = (503, {})
        self.sync(fake, expected_exit=1)
        old, store = self.vault / "Projects", self.vault / "Store"
        note = self.vault / "Work" / "secret.md"
        private = note.read_bytes()
        self.assertIn(b"secret README", private)
        self.assertIn(b"visibility: private", private)
        old.rename(store)
        old.symlink_to(store, target_is_directory=True)
        config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
        self.local_sessions("secret", "other")
        for username in ("", "synthetic-user"):
            for _ in range(2):
                fake = Listing([self.rows()])
                self.sync(fake, expected_exit=1, username=username)
                self.assertEqual([], fake.requests)
                self.assertEqual(private, note.read_bytes())
                self.assertIn("[[Sessions/", note.with_name("other.md").read_text(encoding="utf-8"))

    def test_a_folder_rename_keeps_the_private_note_over_a_session_only_note(self):
        self.local_sessions()
        config_path = self.setup_opt_in()
        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
        old, new = self.vault / "Projects" / "secret.md", self.vault / "Work" / "secret.md"
        private = old.read_bytes()
        self.assertIn(b"secret README", private)
        self.assertIn(b"visibility: private", private)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["folders"] = {**coldvault.FOLDERS, "projects": "Work"}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        self.local_sessions("secret")
        self.sync(Listing([self.rows()], first=PRIVATE_LIST), expected_exit=1, token="")
        self.assertEqual(private, old.read_bytes())
        self.assertNotIn("visibility:", new.read_text(encoding="utf-8"))
        for _ in range(2):
            fake = Listing([self.rows()], first=PRIVATE_LIST)
            self.sync(fake, username="")
            self.assertEqual([], fake.requests)
            self.assertFalse(old.exists())
            self.assertEqual(private, new.read_bytes())
        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
        text = new.read_text(encoding="utf-8")
        self.assertIn("secret README", text)
        self.assertIn("[[Sessions/", text)

    def test_opt_out_removes_leftover_staging_files_or_fails(self):
        reason = "could not remove leftover temporary files from the vault"
        for pending in (False, True):
            with self.subTest(pending=pending):
                self.vault = self.base / f"staged {pending}"
                self.cache = self.vault / ".coldvault" / "github.json"
                marker = self.cache.with_name("private-purge-pending")
                projects = self.vault / "Projects"
                config_path = self.setup_opt_in()
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                private, cached = (projects / "secret.md").read_bytes(), self.cache.read_bytes()
                self.assertIn(b"secret README", private)
                self.assertIn(b"secret README", cached)
                staged = {projects / f".coldvault-staging-{'a1' * 16}.tmp": private, self.cache.with_name(".coldvault-staging-ab_12xyz.tmp"): cached,
                          self.vault / f".coldvault-staging-{'b2' * 16}.tmp": (self.vault / "Index.md").read_bytes()}
                config = json.loads(config_path.read_text(encoding="utf-8"))
                if pending:
                    config["folders"] = {**coldvault.FOLDERS, "projects": "Work"}
                    config_path.write_text(json.dumps(config), encoding="utf-8")
                    fake = Listing([self.rows()], first=PRIVATE_LIST)
                    fake.fail[PRIVATE_LIST] = (503, {})
                    self.sync(fake, expected_exit=1)
                    self.assertIn("pending", json.loads(self.cache.with_name("folders.json").read_text(encoding="utf-8")))
                    staged[self.vault / "Work" / f".coldvault-staging-{'c3' * 16}.tmp"] = private
                for path, text in staged.items():
                    path.write_bytes(text)
                outside = self.base / f"outside {pending}"
                outside.write_bytes(private)
                linked, folder = (projects / f".coldvault-staging-{part * 16}.tmp" for part in ("d4", "e5"))
                linked.symlink_to(outside)
                folder.mkdir()
                other = projects / ".other"
                other.write_bytes(b"kept")
                config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
                for path in staged:
                    path.write_bytes(staged[path])
                    with self.refuse_unlink(lambda candidate, path=path: candidate.name == path.name):
                        self.assert_opt_out_fails(reason)
                    self.assertEqual(staged[path], path.read_bytes())
                    self.assertTrue(marker.exists())
                listdir = os.listdir

                def refuse(path="."):
                    if str(path).endswith(".coldvault"):
                        raise PermissionError("denied")
                    return listdir(path)

                leftover = self.cache.with_name(".coldvault-staging-ab_12xyz.tmp")
                leftover.write_bytes(cached)
                with patch.object(os, "listdir", refuse):
                    self.assert_opt_out_fails(reason)
                self.assertTrue(leftover.exists())
                self.assertTrue(marker.exists())
                for path, text in staged.items():
                    path.write_bytes(text)
                self.sync(Listing([]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertEqual([], [path for path in staged if path.exists()])
                self.assertFalse(marker.exists())
                self.assertTrue(linked.is_symlink())
                self.assertEqual(private, outside.read_bytes())
                self.assertTrue(folder.is_dir())
                self.assertEqual(b"kept", other.read_bytes())

    def test_opt_out_removes_staging_files_under_the_names_the_writers_use(self):
        config_path = self.setup_opt_in()
        replace, left = os.replace, []

        def interrupted(source, target, **kwargs):
            replace(source, target, **kwargs)
            directory = kwargs.get("src_dir_fd")
            with os.fdopen(os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory), "wb") as stream:
                stream.write(b"secret README")
            left.append(Path(source).name)

        with patch.object(os, "replace", interrupted):
            self.sync(Listing([self.rows()], first=PRIVATE_LIST))
        folders = (self.vault, self.vault / ".coldvault", self.vault / "Projects")
        for folder in folders:
            self.assertTrue([path for path in folder.iterdir() if path.name in left], folder)
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
        self.sync(Listing([]), username="")
        self.assertEqual([], [path for folder in folders for path in folder.iterdir() if path.name in left])

    def test_opt_out_and_renames_keep_user_files_named_like_staging_files(self):
        names = (".coldvault-maintenance.md", ".coldvault-notes", ".coldvault-staging-notes.md", ".coldvault-staging-plan.tmp",
                 f".coldvault-staging-{'a1' * 16}.tmp.md", f".coldvault-{'a1' * 16}")
        for change in ("opt-out", "opted-in rename"):
            with self.subTest(change):
                self.vault = self.base / change
                config_path = self.setup_opt_in()
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                projects = self.vault / "Projects"
                archive = projects / "Archive"
                archive.mkdir()
                mine = [folder / name for folder in (self.vault, self.vault / ".coldvault", projects, archive) for name in names]
                for path in mine:
                    path.write_bytes(b"My own file\n")
                config = json.loads(config_path.read_text(encoding="utf-8"))
                if change == "opt-out":
                    config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
                    self.sync(Listing([]), username="")
                    self.assertFalse((self.vault / ".coldvault" / "private-purge-pending").exists())
                else:
                    config_path.write_text(json.dumps({**config, "folders": {**coldvault.FOLDERS, "projects": "Work"}}), encoding="utf-8")
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                    self.assertTrue((self.vault / "Work" / "secret.md").exists())
                self.assertFalse((projects / "secret.md").exists())
                for path in mine:
                    self.assertEqual(b"My own file\n", path.read_bytes())

    def private_copies(self):
        return [path for path in self.vault.rglob("*") if path.is_file() and b"secret README" in path.read_bytes()]

    def test_opt_out_removes_private_notes_and_staging_files_in_project_subfolders(self):
        for only_trace in (False, True):
            with self.subTest(only_trace=only_trace):
                self.vault = self.base / f"nested {only_trace}"
                self.cache = self.vault / ".coldvault" / "github.json"
                marker = self.cache.with_name("private-purge-pending")
                self.sync(Listing([self.rows()], first=PRIVATE_LIST), "--include-private")
                projects = self.vault / "Projects"
                note, deep = projects / "Archive" / "secret.md", projects / "Archive" / "2026" / "secret.md"
                deep.parent.mkdir(parents=True)
                private = (projects / "secret.md").read_bytes()
                (projects / "secret.md").rename(note)
                deep.write_bytes(private)
                staged = deep.with_name(f".coldvault-staging-{'a1' * 16}.tmp")
                staged.write_bytes(private)
                outside = self.base / f"outside {only_trace}"
                outside.mkdir()
                for name in ("secret.md", staged.name):
                    (outside / name).write_bytes(private)
                (projects / "Linked").symlink_to(outside, target_is_directory=True)
                (note.parent / "linked.md").symlink_to(outside / "secret.md")
                if only_trace:
                    self.cache.unlink()
                    marker.unlink()
                if os.geteuid():
                    for denied in (0, 0o300):
                        with self.unreadable(deep.parent, denied):
                            self.assert_opt_out_fails("could not check project notes for private repositories")
                            self.assertTrue(marker.exists())
                        self.assertEqual([private] * 3, [path.read_bytes() for path in (note, deep, staged)])
                with self.refuse_unlink(lambda path: path.name == "secret.md" and path.parent.name == "Archive"):
                    self.assert_opt_out_fails("could not remove private notes from the vault")
                self.assertEqual(private, note.read_bytes())
                self.assertTrue(marker.exists())
                self.sync(Listing([]), username="")
                self.assertEqual("skipped", self.receipt()["sources"]["github"]["state"])
                self.assertFalse(note.exists() or deep.exists() or staged.exists())
                self.assertFalse(marker.exists())
                self.assertTrue((projects / "Linked").is_symlink() and (note.parent / "linked.md").is_symlink())
                for name in ("secret.md", staged.name):
                    self.assertEqual(private, (outside / name).read_bytes())

    def test_a_rename_keeps_private_notes_in_subfolders_where_opt_out_finds_them(self):
        for blocker in ("none", "symlinked subfolder", "unreadable subfolder"):
            if blocker == "unreadable subfolder" and os.geteuid() == 0:
                continue
            with self.subTest(blocker):
                self.vault = self.base / blocker
                state = self.vault / ".coldvault" / "folders.json"
                config_path = self.setup_opt_in()
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                note = self.vault / "Projects" / "Archive" / "secret.md"
                note.parent.mkdir()
                (self.vault / "Projects" / "secret.md").rename(note)
                private = note.read_bytes()
                store = self.vault / "Store"
                store.mkdir()
                if blocker == "symlinked subfolder":
                    (self.vault / "Work").mkdir()
                    (self.vault / "Work" / "Archive").symlink_to(store, target_is_directory=True)
                config = {**json.loads(config_path.read_text(encoding="utf-8")), "folders": {**coldvault.FOLDERS, "projects": "Work"}}
                config_path.write_text(json.dumps(config), encoding="utf-8")
                with self.unreadable(note.parent) if blocker == "unreadable subfolder" else contextlib.nullcontext():
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                self.assertEqual([], list(store.iterdir()))
                kept = note if blocker != "none" else self.vault / "Work" / "Archive" / "secret.md"
                self.assertEqual(private, kept.read_bytes())
                self.assertEqual(blocker != "none", "pending" in json.loads(state.read_text(encoding="utf-8")))
                config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
                self.sync(Listing([]), username="")
                self.assertEqual([], self.private_copies())
                self.assertFalse(state.with_name("private-purge-pending").exists())

    def test_a_rename_waits_until_every_project_note_can_be_read(self):
        if os.geteuid() == 0:
            return
        state = self.vault / ".coldvault" / "folders.json"
        marker = state.with_name("private-purge-pending")
        config_path = self.setup_opt_in()
        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
        note = self.vault / "Projects" / "Archive" / "secret.md"
        note.parent.mkdir()
        (self.vault / "Projects" / "secret.md").rename(note)
        private = note.read_bytes()
        config = {**json.loads(config_path.read_text(encoding="utf-8")), "folders": {**coldvault.FOLDERS, "projects": "Work"}}
        config_path.write_text(json.dumps(config), encoding="utf-8")
        with self.unreadable(note):
            self.assertEqual([note], list(note.parent.iterdir()))
            self.sync(Listing([self.rows()], first=PRIVATE_LIST))
            self.assertIn("pending", json.loads(state.read_text(encoding="utf-8")))
            config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
            self.assert_opt_out_fails("could not check project notes for private repositories")
            self.assertTrue(marker.exists())
            self.assertIn("pending", json.loads(state.read_text(encoding="utf-8")))
        self.assertEqual(private, note.read_bytes())
        self.sync(Listing([]), username="")
        self.assertFalse(note.exists())
        self.assertEqual([], self.private_copies())
        self.assertFalse(marker.exists())

    def test_a_folder_rename_never_leaves_staging_files_behind_for_opt_out(self):
        for refused in (False, True):
            with self.subTest(refused=refused):
                self.vault = self.base / f"renamed {refused}"
                self.cache = self.vault / ".coldvault" / "github.json"
                marker, state = self.cache.with_name("private-purge-pending"), self.cache.with_name("folders.json")
                config_path = self.setup_opt_in()
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                staged = self.vault / "Projects" / f".coldvault-staging-{'a1' * 16}.tmp"
                private = (self.vault / "Projects" / "secret.md").read_bytes()
                staged.write_bytes(private)
                config = {**json.loads(config_path.read_text(encoding="utf-8")), "folders": {**coldvault.FOLDERS, "projects": "Work"}}
                config_path.write_text(json.dumps(config), encoding="utf-8")
                opted_out = json.dumps({**config, "include_private": False})
                if refused:
                    with self.refuse_unlink(lambda path: path.name == staged.name):
                        self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                        self.assertIn("pending", json.loads(state.read_text(encoding="utf-8")))
                        config_path.write_text(opted_out, encoding="utf-8")
                        self.assert_opt_out_fails("could not remove leftover temporary files from the vault")
                    self.assertEqual(private, staged.read_bytes())
                    self.assertTrue(marker.exists())
                else:
                    self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                    self.assertFalse(staged.exists())
                    self.assertNotIn("pending", json.loads(state.read_text(encoding="utf-8")))
                    config_path.write_text(opted_out, encoding="utf-8")
                self.sync(Listing([]), username="")
                self.assertFalse(staged.exists())
                self.assertFalse(marker.exists())
                self.assertEqual([], self.private_copies())

    def test_verified_syncs_and_a_clean_opt_out_still_replace_private_notes(self):
        private_row = self.rows()[1]
        public_row = repo_row("secret", description="Now public")
        for change, rows in (("updated", [{**private_row, "description": "Updated text"}]), ("made public", [public_row]),
                             ("deleted", []), ("opt-out", [])):
            with self.subTest(change):
                self.vault = self.base / change
                self.cache = self.vault / ".coldvault" / "github.json"
                self.local_sessions()
                config_path = self.setup_opt_in()
                self.sync(Listing([self.rows()], first=PRIVATE_LIST))
                note = self.vault / "Projects" / "secret.md"
                self.assertIn("visibility: private", note.read_text(encoding="utf-8"))
                self.local_sessions("secret")
                if change == "opt-out":
                    index = self.search_index()
                    config = json.loads(config_path.read_text(encoding="utf-8"))
                    config_path.write_text(json.dumps({**config, "include_private": False}), encoding="utf-8")
                    self.sync(Listing([[]]))
                    self.assert_no_private_index(index.parent)
                    self.assertNotIn("secret", self.cache.read_text(encoding="utf-8"))
                    self.assertFalse(self.cache.with_name("private-purge-pending").exists())
                else:
                    self.sync(Listing([rows], first=PRIVATE_LIST))
                text = note.read_text(encoding="utf-8")
                self.assertIn("[[Sessions/", text)
                self.assertEqual(change == "updated", "visibility: private" in text)
                self.assertEqual(change == "updated", "Updated text" in text)
                self.assertEqual(change == "made public", "Now public" in text)
                self.assertEqual(change in ("updated", "made public"), "secret README" in text)

    def test_a_first_opted_in_sync_never_writes_through_a_symlinked_projects_folder(self):
        self.setup_opt_in()
        projects, store = self.vault / "Projects", self.vault / "Store"
        if projects.exists():
            projects.rename(store)
        else:
            store.mkdir()
        projects.symlink_to(store, target_is_directory=True)
        fake = Listing([self.rows()], first=PRIVATE_LIST)
        self.sync(fake, expected_exit=1)
        self.assertEqual([API + "user"], self.urls(fake))
        self.assertEqual("the projects folder is a symlink", self.receipt()["sources"]["github"]["reason"])
        self.assertEqual([], list(self.vault.rglob("secret.md")))
        self.assertFalse(self.cache.exists() and "secret" in self.cache.read_text(encoding="utf-8"))

    def test_credential_shaped_doc_filenames_are_skipped(self):
        leaked = "ghp_" + "Q" * 36 + ".md"
        api = API + "repos/synthetic-user/secret"

        class Docs(Listing):
            def routes(self):
                routes = super().routes()
                routes[api + "/contents/docs"] = (200, json.dumps([{"name": leaked, "type": "file"}, {"name": "guide.md", "type": "file"}]), {})
                routes[api + "/contents/docs/guide.md"] = (200, "Guide text", {})
                return routes

        fake = Docs([self.rows()], first=PRIVATE_LIST)
        self.sync(fake, "--include-private")
        self.assertIn("## docs/guide.md\n\nGuide text", (self.vault / "Projects" / "secret.md").read_text(encoding="utf-8"))
        self.assertFalse([url for url in self.urls(fake) if "ghp_" in url])
        self.assertNotIn("ghp_" + "Q" * 8, self.vault_text())
        self.assertFalse(coldvault._valid_pending_docs({"revision": "2026-11-01T10:00:00Z", "names": [leaked], "sections": []}))

    def setup_opt_in(self):
        with patch.object(Path, "home", return_value=self.base), patch.object(coldvault, "github_repos", return_value=[]), \
                patch.object(coldvault, "_github_account"), patch.dict(os.environ, {"GITHUB_TOKEN": github.TOKEN}), \
                patch("builtins.input", side_effect=AssertionError("setup --yes must not prompt")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(0, coldvault.setup_main(["--yes", "--vault", str(self.vault), "--username", "synthetic-user", "--include-private"]))
        return self.vault / ".coldvault" / "config.json"

    def test_saved_config_opt_in_and_validation(self):
        config_path = self.setup_opt_in()
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertIs(True, config["include_private"])

        fake = Listing([self.rows()], first=PRIVATE_LIST)
        argv = ["coldvault.py", "sync", "--vault", str(self.vault)]
        with patch.dict(os.environ, {"HOME": str(self.base), "GITHUB_TOKEN": github.TOKEN}), patch.object(sys, "argv", argv), \
                patch.object(coldvault, "urlopen", side_effect=fake), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            coldvault.main()
        self.assertEqual([API + "user", PRIVATE_LIST], self.urls(fake)[:2])

        config_path.write_text(json.dumps({**config, "include_private": "yes"}), encoding="utf-8")
        err = io.StringIO()
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err), \
                self.assertRaises(SystemExit) as raised:
            coldvault.main()
        self.assertEqual(2, raised.exception.code)
        self.assertIn("is not a Coldvault config", err.getvalue())


def rehash(text):
    lines = text.split("\n")
    for marker, field in coldvault._MARKERS.items():
        if marker in lines[:3]:
            index = next(number for number, line in enumerate(lines[:3]) if line.startswith(field))
            lines.pop(index)
            lines.insert(index, field + coldvault._digest("\n".join(lines)))
            return "\n".join(lines)
    raise AssertionError("not a managed note")


if __name__ == "__main__":
    unittest.main()
