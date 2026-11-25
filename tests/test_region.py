import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from pydantic import ValidationError

from grab.app import Settings
from grab.market import Market


REGION = {"region_name": "East", "region_sign": ["east-a", "east-b"]}
CONFIG = {"account": "test", "gpu": ["GPU"], "count": 1, "image": "base:image", "interval": 30}
IMAGE = {"arch": "x86", "chip": "nvidia", "cuda": None}


class RegionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.market = Market(Path("."))
        self.market.models = AsyncMock(return_value=("test", {"GPU": {"cpu_arch": "x86", "chip_corp": "nvidia"}}))
        self.market.image_catalogs = AsyncMock(return_value={("nvidia", "x86"): {"base:image": IMAGE}})
        self.hosts = [dict(machine_id=machine, region_sign=sign, gpu_name="GPU", gpu_idle_num=1,
                           on_line=1, max_instance_num=2, binding_instance_num=0,
                           cpu_arch="x86", chip_corp="nvidia")
                      for machine, sign in [("unmarked", None), ("west", "west"), ("east", "east-b")]]
        self.market.call = AsyncMock(side_effect=self.reply)

    async def reply(self, endpoint, body, account):
        if endpoint == "user/machine/list":
            return {"data": {"list": self.hosts, "result_total": len(self.hosts)}}
        self.assertEqual(endpoint, "order/price/preview")
        return {"data": {"origin_price": 1000}}

    async def test_selected_group_filters_market_query_and_actual_hosts(self):
        config = Settings(**CONFIG, region=REGION).values()
        match = await self.market.candidate(config)
        self.assertEqual((match["machine"], match["region"]), ("east", "East"))
        calls = self.market.call.await_args_list
        self.assertEqual(calls[0].args[1]["region_sign_list"], REGION["region_sign"])
        self.assertEqual([c.args[1]["machine_id"] for c in calls[1:]], ["east"])
        self.hosts.pop()
        self.market.call.reset_mock()
        self.assertIsNone(await self.market.candidate(config))
        self.market.call.assert_awaited_once()

    async def test_legacy_task_and_clone_scope(self):
        config = Settings(**CONFIG).values()
        del config["region"]
        self.assertEqual((await self.market.candidate(config))["machine"], "unmarked")
        self.market.clone_source = AsyncMock(return_value={"regions": ["west"], "image": IMAGE,
                                                          "region_name": "West"})
        match = await self.market.candidate({**config, "mode": "clone", "region": REGION, "copy_data_disk": False})
        self.assertEqual(match["machine"], "west")

    def test_empty_filter_cannot_be_mistaken_for_any_region(self):
        for signs in ([], [""], [" "], "east"):
            with self.subTest(signs=signs), self.assertRaises(ValidationError):
                Settings(**CONFIG, region={**REGION, "region_sign": signs})
