import importlib

import pytest


@pytest.mark.parametrize(
    "module_name",
    [
        "web_scraper",
    ],
)
def test_package_is_importable(module_name: str) -> None:
    """Verify installed package modules import cleanly without errors."""
    module = importlib.import_module(module_name)
    assert module.__name__ == module_name
