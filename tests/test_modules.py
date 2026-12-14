"""Checks that also run when all optional dependencies are installed together."""

import ast
import json
import tomllib
import unittest
from importlib.resources import files
from pathlib import Path

from urag import RAG, Error, Identity, Knowledge, Options, Query, Text, client, types
from urag_models.local import Local
from urag_models.sidecar import app as model_app
from urag_server.api import create_app


class ModuleBoundaries(unittest.TestCase):
    def test_release_versions(self):
        root = Path(__file__).resolve().parents[1]
        contract = json.loads((root / "docs/openapi.json").read_text(encoding="utf-8"))
        version = contract["info"]["version"]
        for module in ("sdk", "model-service", "server"):
            with (root / module / "pyproject.toml").open("rb") as config:
                self.assertEqual(tomllib.load(config)["project"]["version"], version, module)
        self.assertEqual(create_app(identities={}).version, version)
        self.assertEqual(model_app.version, version)

    def test_public_api(self):
        self.assertIs(RAG, client.RAG)
        for model in (Error, Identity, Knowledge, Options, Query, Text):
            self.assertIs(model, getattr(types, model.__name__))

    def test_model_contract(self):
        self.assertEqual((types.GTE, types.BGE), (Local.embedding, Local.reranker))
        self.assertEqual(Local.dimension, 768)

    def test_import_boundaries(self):
        inference = {"torch", "transformers", "onnx", "onnxruntime", "urag_models"}
        forbidden = {
            "urag": inference | {"fastapi", "uvicorn", "urag_server"},
            "urag_models": {"urag", "urag_server", "psycopg", "psycopg_pool", "redis"},
            "urag_server": inference,
        }
        for package, excluded in forbidden.items():
            for path in files(package).iterdir():
                if not path.name.endswith(".py"):
                    continue
                with self.subTest(module=path.name):
                    imports = set()
                    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                        if isinstance(node, ast.Import):
                            imports.update(alias.name.split(".")[0] for alias in node.names)
                        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                            imports.add(node.module.split(".")[0])
                    self.assertFalse(imports & excluded, imports & excluded)
