import unittest

from agentkit.router import RouterError, StaticRouter, static_router_from_env


class StaticRouterTests(unittest.TestCase):
    def test_returns_the_fixed_model_for_every_step(self):
        r = StaticRouter("model-a")
        self.assertEqual(r.choose("migrate", {"item": "x"}), "model-a")
        self.assertEqual(r.choose("characterize", {}), "model-a")

    def test_rejects_empty_or_non_string_model(self):
        for bad in ("", "   ", None, 3):
            with self.assertRaises(RouterError):
                StaticRouter(bad)

    def test_from_env_reads_agent_model_only(self):
        self.assertEqual(static_router_from_env({"AGENT_MODEL": "m-1"}).choose("k", {}), "m-1")
        with self.assertRaises(RouterError):
            static_router_from_env({})
        with self.assertRaises(RouterError):
            static_router_from_env({"MODEL": "m-1"})

    def test_from_env_strips_whitespace(self):
        self.assertEqual(static_router_from_env({"AGENT_MODEL": " m-2 \n"}).choose("k", {}), "m-2")


if __name__ == "__main__":
    unittest.main()
