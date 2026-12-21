from datetime import UTC, datetime

import pytest
import yaml

from lets_apply.demo import example
from lets_apply.matching import assess
from lets_apply.profile import EXAMPLE, load_profile


def test_fallback_only_for_missing_file(tmp_path):
    assert load_profile(tmp_path / "profile.yaml") == load_profile(EXAMPLE)


@pytest.mark.parametrize(
    "changes",
    [
        {"hours_max": 1},
        {"hourly": {"USD": -1}},
        {"notify_fit": 101},
        {"blocked_aliases": [""]},
        {"languages": ["unknown"]},
        {"searches": []},
        {"unexpected_private_value": "secret"},
    ],
)
def test_bad_profile_is_rejected_without_printing_values(tmp_path, changes):
    data = load_profile(EXAMPLE).model_dump()
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(data | changes))
    with pytest.raises(ValueError) as error:
        load_profile(path)
    assert "secret" not in str(error.value)


def test_weights_and_notification_threshold_from_yaml(tmp_path):
    path = tmp_path / "profile.yaml"
    data = load_profile(EXAMPLE).model_dump()
    data["weights"]["payment"] = 20
    path.write_text(yaml.safe_dump(data))
    with pytest.raises(ValueError):
        load_profile(path)
    data["weights"]["task"] = 20
    data["notify_check"] = 86
    path.write_text(yaml.safe_dump(data))
    now = datetime(2026, 1, 1, tzinfo=UTC)
    result = assess(example("worldwide", now), load_profile(path), now)
    assert result.score == 85 and not result.notify


def test_yaml_does_not_evaluate_python(tmp_path):
    path = tmp_path / "profile.yaml"
    path.write_text("!!python/tuple [secret]")
    with pytest.raises(ValueError, match="Проверь YAML"):
        load_profile(path)
