import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from grab.engine import Engine
from grab.market import Market, Pause


CONFIG = {"mode": "clone", "source_instance_uuid": "source", "account": "test",
          "count": 1, "interval": 30}
SOURCE = {"uuid": "source", "instance_info": {}}
CANDIDATE = {"source": SOURCE, "machine": "host", "price": "1", "gpu": "GPU",
             "price_info": {"expand_data_disk": 0}}


class CloneReviewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.market = Market(Path("."))
        self.market.clone_source = AsyncMock(return_value=SOURCE)
        self.market.candidate = AsyncMock(return_value=CANDIDATE)

    async def test_explicit_target_id_and_source_only_response(self):
        for data in ("target", {"instance_uuid": "target"}):
            self.market.call = AsyncMock(return_value={"data": data})
            self.assertEqual(await self.market.submit(CONFIG, CANDIDATE, "grab-test"), "target")
        self.market.call = AsyncMock(return_value={"data": "source"})
        with self.assertRaises(Pause):
            await self.market.submit(CONFIG, CANDIDATE, "grab-test")

    async def test_uncertain_clone_recovers_target_without_submitting_again(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "tasks.db"
            engine = Engine(self.market, db)
            self.market.submit = AsyncMock(side_effect=Pause("test submission response"))
            rows = [{"name": "old clone", "uuid": "unrelated"}]

            async def listing(endpoint, query, account):
                self.assertEqual((endpoint, query["name"], account), ("instance", "", "test"))
                page = rows if query["page_index"] == 1 else targets
                return {"data": {"list": page, "result_total": 50 + len(targets)}}

            targets = []
            self.market.call = AsyncMock(side_effect=listing)
            try:
                engine.start(CONFIG)
                name = engine.state["name"]
                rows.append({"name": name, "uuid": "source"})
                await engine.worker
                self.assertEqual(engine.state["phase"], "review")
                self.assertEqual(engine.state["submit_error"], "test submission response")
                with self.assertRaises(Pause):
                    engine.clear_review("stale-task")
            finally:
                await engine.close()

            engine = Engine(self.market, db)
            try:
                engine.recover()
                await engine.worker
                self.assertEqual(engine.state["submit_error"], "test submission response")
                targets.append({"name": name, "uuid": "target"})
                engine.resume()
                await engine.worker
                self.assertEqual((engine.state["phase"], engine.state["instance"]), ("success", "target"))
                self.market.submit.assert_awaited_once()
            finally:
                await engine.close()

    async def test_target_appearing_on_second_read_finishes_without_resubmission(self):
        with tempfile.TemporaryDirectory() as directory:
            engine = Engine(self.market, Path(directory) / "tasks.db")
            self.market.submit = AsyncMock(side_effect=TimeoutError())
            self.market.reconcile = AsyncMock(side_effect=[None, "late-target"])
            try:
                engine.start(CONFIG)
                await engine.worker
                self.assertEqual(engine.state["instance"], "late-target")
                self.market.submit.assert_awaited_once()
            finally:
                await engine.close()

    async def test_explicit_balance_rejection_pauses_without_looking_for_target(self):
        self.market.page = Mock()
        self.market.page.is_closed.return_value = False
        self.market.page.evaluate = AsyncMock(return_value={"code": "InsufficientBalance", "msg": "balance low"})
        self.market.reconcile = AsyncMock()
        with tempfile.TemporaryDirectory() as directory:
            engine = Engine(self.market, Path(directory) / "tasks.db")
            try:
                engine.start(CONFIG)
                await engine.worker
                self.assertEqual((engine.state["phase"], engine.state["message"]), ("paused", "balance low"))
                self.market.reconcile.assert_not_awaited()
            finally:
                await engine.close()
