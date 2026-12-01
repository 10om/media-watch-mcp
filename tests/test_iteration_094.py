from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import anyio
import httpx
from pydantic import ValidationError

from media_watch import collect, data_web, tags
from media_watch.__main__ import Target, poll
from media_watch.models import Batch
from media_watch.server import make_server
from media_watch.store import Store


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = Store(self.root / "index.db")

    def save(self, source="social", title="ferry test", source_kind=None):
        batch = Batch.model_validate({"source": source, "items": [{
            "id": "ferry", "title": title, "url": "https://example.com/ferry",
            "sections": {"body": [{"id": "b", "text": "Local ferry runs on Sundays.", "origin": "source"}]},
            "coverage": {"body": {"state": "complete"}},
        }]})
        return self.store.ingest(batch, query="ferry", source_kind=source_kind, candidate_limit=1)["candidates"][0]

    def test_non_social_sources_require_poll_opt_in_and_search_scope(self):
        cfg = self.root / "poll.json"
        vendor = {"source": "vendor", "kind": "feed", "url": "https://example.com/feed"}
        with self.assertRaises(ValidationError):
            Target.model_validate(vendor)
        cfg.write_text(json.dumps({"targets": [{**vendor, "source_kind": "vendor_blog"}]}), encoding="utf-8")
        with patch("media_watch.__main__.https_get") as network:
            self.assertEqual(poll(self.store, cfg, True), 0)
            network.assert_not_called()
        row, = self.store.sources()
        self.assertEqual(row["source_kind"], "vendor_blog")
        self.assertFalse(row["has_items"])
        self.save()
        self.save("vendor", source_kind="vendor_blog")
        args = ("ferry", [], ["title"], None, 20, None)
        self.assertEqual({i["source"] for i in self.store.search(*args)["items"]}, {"social"})
        self.assertEqual({i["source"] for i in self.store.search(*args, include_non_social=True)["items"]},
                         {"social", "vendor"})

    def test_backfill_stale_and_idempotent_and_visible_in_read_only_console(self):
        self.save()
        self.save("edited")
        exported = tags.backfill(self.store, "quality-v1", "judge", 20, None)
        self.save("edited", title="ferry changed")
        raw = json.dumps([{"item_ref": i["item_ref"], "content_hash": i["content_hash"],
                           "relevance": "high", "value": "medium"} for i in exported["items"]]).encode()
        with patch.dict("os.environ", {"MEDIA_WATCH_TAG_DAILY_LIMIT": "1"}):
            result = tags.backfill(self.store, "quality-v1", "judge", 20, None, raw)
            self.assertEqual({item["status"] for item in result["results"]}, {"written", "stale_content"})
            self.assertEqual(result["daily_writes_remaining"], 0)
            again = tags.backfill(self.store, "quality-v1", "judge", 20, None, raw)
            self.assertEqual({item["status"] for item in again["results"]}, {"unchanged", "stale_content"})
        with closing(data_web.connect(self.store.path)) as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM items")
        with data_web.Server(self.store.path, 0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = "http://" + server.host
                def read(path):
                    with urlopen(base + path, timeout=5) as response:
                        self.assertEqual(response.headers["Cache-Control"], "no-store")
                        return json.load(response)
                overview = read("/api/summary?rubric=quality-v1")
                self.assertEqual((overview["items"], overview["tagged"], overview["untagged"]), (2, 1, 1))
                tagged, = read("/api/items?tagged=yes")["items"]
                detail = read("/api/item?ref=" + tagged["item_ref"])
                self.assertEqual(detail["evidence"]["body"][0]["text"], "Local ferry runs on Sundays.")
                self.assertEqual(detail["queries"][0]["query"], "ferry")
                self.assertEqual(detail["tags"]["quality-v1"]["value"]["value"], "medium")
                with self.assertRaises(HTTPError) as invalid_host:
                    urlopen(Request(base + "/api/summary", headers={"Host": "external.example"}), timeout=5)
                self.assertEqual(invalid_host.exception.code, 403)
                with self.assertRaises(HTTPError) as refused:
                    urlopen(Request(base + "/api/summary", method="POST"), timeout=5)
                self.assertEqual(refused.exception.code, 405)
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_incompatible_profile_is_preserved_without_a_network_attempt(self):
        root = self.root / "MediaCrawler"
        root.mkdir()
        (root / "main.py").touch()
        cfg = collect.Config(checkout=str(root), python=sys.executable, live_search_platforms=["tieba"])
        profile = collect.profile_path(cfg, "tieba")
        profile.mkdir(parents=True)
        marker = "linux" if sys.platform != "linux" else "win32"
        (profile / ".platform").write_text(marker, encoding="ascii")
        with patch.object(collect, "_run") as worker:
            out = collect.login(self.store, cfg, "tieba", observer=lambda *args: None)
            worker.assert_not_called()
        self.assertEqual(out["reason"], "relogin_required")
        saved, = profile.parent.glob(profile.name + ".incompatible-*")
        self.assertEqual((saved / ".platform").read_text(encoding="ascii"), marker)
        self.assertFalse(profile.exists())

    def test_http_queue_requires_bearer_on_every_request(self):
        cfg = collect.Config(checkout=str(self.root), python=sys.executable, live_search_platforms=["bili"])
        token = "unit-test-token-" + "a" * 32

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=make_server(self.store, cfg, http=True)),
                                         base_url="http://127.0.0.1:8000") as client:
                auth = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}

                rejected = await client.post("/mcp", headers={"Accept": auth["Accept"]}, json={})
                self.assertEqual(rejected.status_code, 401)
                rejected = await client.get("/mcp", headers={"Authorization": "Bearer wrong"})
                self.assertEqual(rejected.status_code, 401)

        with patch.dict("os.environ", {"MEDIA_WATCH_QUEUE_TOKEN": token}):
            anyio.run(exercise)
