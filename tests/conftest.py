from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def root() -> Path:
    return ROOT


@pytest.fixture
def station_path() -> Path:
    return ROOT / "station.toml"


@pytest.fixture
def quick_recipe() -> Path:
    return ROOT / "recipes" / "quick_check.toml"


@pytest.fixture
def draft8_recipe() -> Path:
    return ROOT / "recipes" / "flow_sweep_draft8.toml"


@pytest.fixture
def tiny_recipe(tmp_path, quick_recipe) -> Path:
    """quick_check with one flow and no optional steps: a fast end-to-end run."""
    text = quick_recipe.read_text()
    text = text.replace("flows_ml_min = [8, 12]", "flows_ml_min = [8]")
    text = text.replace('eis = "each_cycle"', 'eis = "each_flow"')
    text = text.replace("pre_pump_soak = true", "pre_pump_soak = false")
    p = tmp_path / "tiny.toml"
    p.write_text(text)
    return p
