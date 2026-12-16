import unittest
from unittest import mock

from nflbet import db
from nflbet.config import Config
from nflbet.sources import social


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.reason = status, body, "x"

    def json(self):
        return self._body


POSTS = {"data": [
    {"id": "1", "text": "Bills QB Josh Allen is expected to play Sunday.", "timestamp": "2026-12-15T18:04:05+0000",
     "permalink": "https://www.threads.com/@rapsheet/post/abc", "username": "rapsheet", "media_type": "TEXT_POST"},
    {"id": "2", "text": "Reposted", "timestamp": "2026-12-15T17:00:00+0000", "media_type": "REPOST_FACADE",
     "reposted_post": "99"},
    {"id": "3", "text": "", "timestamp": "2026-12-15T16:00:00+0000"}]}


class Threads(unittest.TestCase):
    def setUp(self):
        self.saved = {k: db.get_meta(k) for k in ("threads_since", "social_accounts")}
        self.tok = Config.THREADS_ACCESS_TOKEN
        Config.THREADS_ACCESS_TOKEN = "SECRET-TOKEN-123"

    def tearDown(self):
        Config.THREADS_ACCESS_TOKEN = self.tok
        for k, v in self.saved.items():
            db.set_meta(k, v)

    def test_parse_posts(self):
        db.set_meta("threads_since", {})
        with mock.patch("nflbet.http.SESSION.get", return_value=Resp(200, POSTS)) as g:
            out = social.fetch_threads("rapsheet")
        self.assertEqual(g.call_args.kwargs["params"]["username"], "rapsheet")
        self.assertEqual([p["id"] for p in out], ["threads:1", "threads:2"])
        self.assertEqual(out[0]["platform"], "threads")
        self.assertEqual(out[0]["ts"], "2026-12-15T18:04:05+00:00")
        self.assertEqual(out[0]["repost"], 0)
        self.assertEqual(out[1]["repost"], 1)
        self.assertGreater(db.get_meta("threads_since")["rapsheet"], 0)    # next pull asks only for newer posts

    def test_errors_never_carry_the_token(self):
        body = {"error": {"message": "Invalid OAuth access token", "type": "OAuthException", "code": 190}}
        with mock.patch("nflbet.http.SESSION.get", return_value=Resp(400, body)):
            with self.assertRaises(social.ThreadsError) as cm:
                social.fetch_threads("rapsheet")
        self.assertEqual(cm.exception.code, 190)
        self.assertNotIn("SECRET-TOKEN-123", str(cm.exception))

    def test_accounts_threads_column(self):
        out = social.save_accounts("Ian Rapoport | RapSheet | rapsheet.bsky.social\nPFF | PFF | | pff_official\n"
                                   "Only Threads | | | someone")
        self.assertEqual([a["threads"] for a in out], ["rapsheet", "pff_official", "someone"])
        self.assertIn("| rapsheet", social.accounts_text())


if __name__ == "__main__":
    unittest.main()
