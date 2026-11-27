import asyncio
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from grab.app import Settings, app, options
from grab.market import MODEL_CACHE_TTL, Market, SoldOut


CONFIG = {
    "account": "test",
    "gpu": ["GPU"],
    "count": 1,
    "image": "base:image",
    "interval": 30,
}
MODEL = {"cpu_arch": "x86", "chip_corp": "nvidia", "gpu_series_type": "NVIDIA-Ampere"}
IMAGE = {"arch": "x86", "chip": "nvidia", "cuda": None}


def host(machine):
    return {
        "machine_id": machine, "gpu_name": "GPU", "gpu_idle_num": 1,
        "on_line": 1, "max_instance_num": 2, "binding_instance_num": 0,
        "cpu_arch": "x86", "chip_corp": "nvidia", "region_sign": "east",
    }


class CatalogCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.market = Market(Path("."))

    async def test_models_are_cached_but_explicit_refresh_bypasses_cache(self):
        self.market.call = AsyncMock(return_value={"account": "test", "data": [{"gpu_name": "GPU"}]})

        first = await self.market.models()
        second = await self.market.models()
        self.assertEqual(first, second)
        self.market.call.assert_awaited_once_with("machine/gpu_type")

        self.market._models_cache = (time.monotonic() - MODEL_CACHE_TTL - 1, *first)
        await self.market.models()
        self.assertEqual(self.market.call.await_count, 2)

        await self.market.models(refresh=True)
        self.assertEqual(self.market.call.await_count, 3)

    async def test_image_cache_is_scoped_to_account_and_architecture(self):
        self.market.call = AsyncMock(return_value={"data": []})
        gpu = {"cpu_arch": "x86", "chip_corp": "nvidia"}

        await self.market.images(gpu, "account-a")
        await self.market.images(gpu, "account-a")
        self.assertEqual(self.market.call.await_count, 2)

        await self.market.images(gpu, "account-b")
        self.assertEqual(self.market.call.await_count, 4)

    async def test_explicit_model_refresh_invalidates_image_cache(self):
        self.market.call = AsyncMock(side_effect=[
            {"data": []}, {"data": []},
            {"account": "test", "data": [{"gpu_name": "GPU"}]},
            {"data": []}, {"data": []},
        ])
        gpu = {"cpu_arch": "x86", "chip_corp": "nvidia"}
        await self.market.images(gpu, "test")
        await self.market.models(refresh=True)
        await self.market.images(gpu, "test")
        self.assertEqual(self.market.call.await_count, 5)

    async def test_options_load_forces_a_fresh_model_list(self):
        market = type("FakeMarket", (), {"models": AsyncMock(return_value=("test", {"GPU": MODEL}))})()
        previous = getattr(app.state, "market", None)
        app.state.market = market
        try:
            result = await options(gpu=None)
        finally:
            if previous is None:
                del app.state.market
            else:
                app.state.market = previous
        market.models.assert_awaited_once_with(refresh=True)
        self.assertEqual(result["gpus"], ["GPU"])


class CandidateQuoteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.market = Market(Path("."))
        self.market.models = AsyncMock(return_value=("test", {"GPU": MODEL}))
        self.market.image_catalogs = AsyncMock(return_value={("nvidia", "x86"): {"base:image": IMAGE}})

    async def test_stock_change_during_quote_skips_that_host(self):
        async def call(endpoint, body=None, account=None, params=None):
            if endpoint == "user/machine/list":
                return {"data": {"list": [host("sold"), host("available")], "result_total": 2}}
            if body["machine_id"] == "sold":
                raise SoldOut()
            return {"data": {"origin_price": 1000}}

        self.market.call = AsyncMock(side_effect=call)
        result = await self.market.candidate(Settings(**CONFIG).values())
        self.assertEqual(result["machine"], "available")

    async def test_budget_quotes_use_two_requests_and_preserve_market_order(self):
        active = 0
        maximum = 0

        async def call(endpoint, body=None, account=None, params=None):
            nonlocal active, maximum
            if endpoint == "user/machine/list":
                return {"data": {"list": [host("over-budget"), host("first-match"), host("second-match")],
                                 "result_total": 3}}
            active += 1
            maximum = max(maximum, active)
            try:
                if body["machine_id"] == "first-match":
                    await asyncio.sleep(0.03)
                elif body["machine_id"] == "second-match":
                    await asyncio.sleep(0.005)
                return {"data": {"origin_price": 5000 if body["machine_id"] == "over-budget" else 1000}}
            finally:
                active -= 1

        self.market.call = AsyncMock(side_effect=call)
        result = await self.market.candidate(Settings(**CONFIG, limit=1.5).values())
        self.assertEqual(result["machine"], "first-match")
        self.assertEqual(maximum, 2)

    async def test_extension_preview_keeps_quote_requests_serial(self):
        active = 0
        maximum = 0

        async def call(endpoint, body=None, account=None, params=None):
            nonlocal active, maximum
            if endpoint == "user/machine/list":
                return {"data": {"list": [host("over-budget"), host("available")], "result_total": 2}}
            active += 1
            maximum = max(maximum, active)
            try:
                await asyncio.sleep(0.005)
                return {"data": {"origin_price": 5000 if body["machine_id"] == "over-budget" else 1000}}
            finally:
                active -= 1

        self.market.bridge = object()
        self.market.call = AsyncMock(side_effect=call)
        result = await self.market.candidate(Settings(**CONFIG, limit=1.5).values())
        self.assertEqual(result["machine"], "available")
        self.assertEqual(maximum, 1)


if __name__ == "__main__":
    unittest.main()
