"""启动探测的离线测试：冷启动时本机服务可能短暂无响应，探测需要重试。"""
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import start  # noqa: E402


class ServiceProbeTests(unittest.TestCase):
    def test_retries_before_declaring_port_free(self):
        # 第一次探测的两个路径都无响应，第二次才拿到 Grab 的任务状态。
        responses = [None, None, None, {"phase": "idle", "attempts": 0}]
        with patch.object(start, "probe", side_effect=responses) as probe, \
             patch.object(start.time, "sleep", return_value=None):
            self.assertEqual(start.running_service(retries=2), "grab")
        self.assertEqual(probe.call_count, 4)

    def test_toolkit_is_detected_on_first_probe(self):
        with patch.object(start, "probe", return_value={"service": "autodl-toolkit"}) as probe:
            self.assertEqual(start.running_service(retries=2), "toolkit")
        self.assertEqual(probe.call_count, 1)

    def test_probe_timeout_is_more_forgiving_than_half_a_second(self):
        self.assertGreaterEqual(start.probe.__defaults__[0], 1.0)


if __name__ == "__main__":
    unittest.main()
