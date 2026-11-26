from pathlib import Path

import orjson
import pytest

FIX = Path(__file__).parent / "fixtures"


def load_jsonl(path: Path) -> list:
    return [orjson.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.fixture
def fixtures_dir() -> Path:
    return FIX
