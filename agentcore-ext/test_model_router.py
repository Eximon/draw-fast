import unittest
from model_router import ModelRouter


class RouterTests(unittest.TestCase):
    def test_simple_task_prefers_local_when_ram_allows(self):
        self.assertEqual(ModelRouter().pick(1, free_ram_mb=4000), "llama-local-3b-q4")

    def test_low_ram_skips_local(self):
        self.assertEqual(ModelRouter().pick(1, free_ram_mb=800), "gemini-free")

    def test_complex_task_goes_to_strongest(self):
        self.assertEqual(ModelRouter().pick(3, free_ram_mb=4000), "gemini-free")

    def test_quota_error_benches_provider(self):
        r = ModelRouter()
        r.report_quota_error("gemini-free", now=100.0)
        self.assertNotEqual(r.pick(3, free_ram_mb=4000, now=200.0), "gemini-free")
        self.assertEqual(r.pick(3, free_ram_mb=4000, now=2000.0), "gemini-free")

    def test_offline_only_local(self):
        self.assertEqual(ModelRouter().pick(1, free_ram_mb=800, offline=True), None)


if __name__ == "__main__":
    unittest.main()
