import os
import tempfile
import unittest

from resource_guard import Snapshot, Limits, may_start, must_stop
from task_store import TaskStore


class GuardTests(unittest.TestCase):
    def test_healthy_device_may_start(self):
        ok, _ = may_start(Snapshot(4000, 1.0, 80, False, 35.0))
        self.assertTrue(ok)

    def test_low_ram_blocks_start(self):
        ok, reason = may_start(Snapshot(900, 1.0, 80, False, 35.0))
        self.assertFalse(ok)
        self.assertIn("RAM", reason)

    def test_hot_blocks_start_and_critical_stops(self):
        self.assertFalse(may_start(Snapshot(4000, 1.0, 80, False, 43.0))[0])
        self.assertTrue(must_stop(Snapshot(4000, 1.0, 80, False, 47.0))[0])

    def test_low_battery_ok_when_charging(self):
        self.assertTrue(may_start(Snapshot(4000, 1.0, 10, True, 30.0))[0])
        self.assertFalse(may_start(Snapshot(4000, 1.0, 10, False, 30.0))[0])

    def test_unknown_readings_do_not_block(self):
        self.assertTrue(may_start(Snapshot(None, None, None, None, None))[0])
        self.assertFalse(must_stop(Snapshot(None, None, None, None, None))[0])


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "tasks.db")

    def test_resume_after_restart(self):
        s = TaskStore(self.path)
        tid = s.add("build apk", {"steps": 3})
        s.start(tid)
        s.checkpoint(tid, 2)
        s.close()
        # simulate reboot: a fresh store recovers the interrupted task
        s2 = TaskStore(self.path)
        nxt = s2.next_pending()
        self.assertEqual(nxt["id"], tid)
        self.assertEqual(nxt["step"], 2)
        self.assertEqual(nxt["payload"], {"steps": 3})
        s2.finish(tid, ok=True, result="apk built")
        self.assertIsNone(s2.next_pending())
        self.assertEqual(s2.get(tid)["status"], "done")
        s2.close()


if __name__ == "__main__":
    unittest.main()
