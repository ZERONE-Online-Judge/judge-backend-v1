"""Resolve the runner image from the checked-out language catalog."""

import importlib.util
from pathlib import Path


def runner_image() -> str:
    catalog_path = Path(__file__).resolve().parents[1] / "playground/judge_catalog.py"
    spec = importlib.util.spec_from_file_location("judge_catalog", catalog_path)
    catalog = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(catalog)
    return "zoj-verification-playground:catalog-" + catalog.CATALOG_DIGEST[:24]


if __name__ == "__main__":
    print(runner_image())
