import json
import os
import subprocess
import unittest
from pathlib import Path

from test_compose import compose_command


class RaguProfileTests(unittest.TestCase):
    def test_profile(self):
        env = dict(os.environ, AUTH_JWT_SECRET="test-only", BACKEND_POSTGRES_PASSWORD="test-only",
                   BACKEND_ENV_FILE=".env.backend.example", KNOWLEDGE_DIR="/tmp/knowledge", RAGU_PRIMARY_URL="http://relay.test:9022",
                   VLLM_FALLBACK_ENDPOINTS="http://reserve.test:9020")
        args = compose_command() + ["-f", "compose.backend.yaml", "-f", "compose.ragu-production.yaml",
                                    "config", "--no-env-resolution", "--format", "json"]
        services = json.loads(subprocess.check_output(args, env=env, cwd=Path(__file__).resolve().parents[1]))["services"]
        core = services["core"]
        config = core["environment"]
        self.assertEqual(config["VLLM_ENDPOINTS"], env["RAGU_PRIMARY_URL"])
        self.assertEqual(config["VLLM_FALLBACK_ENDPOINTS"], env["VLLM_FALLBACK_ENDPOINTS"])
        self.assertEqual(config["DEFAULT_MODEL"], "gemma-4-26B-A4B-it")
        self.assertEqual(config["CHAT_RESERVE_MODEL"], "gemma-4-12B-it")
        self.assertEqual(config["ABBREVIATION_INDEX_PATH"], "/app/var/abbr-v1-20261216.bin")
        self.assertEqual(config["RERANK_CONCURRENCY"], "64")
        self.assertEqual(config["MAX_CONTEXT_CHUNKS"], "20")
        self.assertEqual(config["RERANK_PROMPT_ORDER"], "question_first")
        self.assertEqual(config["RERANK_SELECTION"], "adaptive_v1")
        self.assertEqual(config["GRAPH_MAX_ELEMENTS"], "3")
        self.assertEqual(config["RERANK_CANDIDATES_PER_PAGE"], "6")
        self.assertEqual(config["RERANK_CANDIDATES_PER_QUERY"], "40")
        self.assertEqual(config["EARLY_RERANK"], "false")
        self.assertEqual(config["EMBEDDER_URL"], "http://127.0.0.1:18001/embedding/v1")
        self.assertEqual(config["ENGINE_RERANKER_URL"], "http://127.0.0.1:18001/rerank/v1/")
        mounts = {v["target"]: v for v in core["volumes"]}
        self.assertEqual(mounts["/app/var"]["type"], "volume")
        self.assertTrue(mounts["/app/data"]["read_only"])
        self.assertTrue(services["pooling"]["volumes"][0]["read_only"])
