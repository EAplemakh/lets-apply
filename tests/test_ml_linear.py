import pytest

from ml.linear import generate_bigrams, predict, sigmoid


@pytest.mark.parametrize("text", ["", "Review"])
def test_bigrams_need_two_words(text: str) -> None:
    assert generate_bigrams(text) == []


def test_bigrams_keep_word_order() -> None:
    assert generate_bigrams("Do not automate.") == [("do", "not"), ("not", "automate")]


def test_bigrams_stay_within_sentences() -> None:
    assert generate_bigrams("Manual review. Log it!") == [("manual", "review"), ("log", "it")]


def test_bigrams_preserve_repetitions() -> None:
    assert generate_bigrams("Review it? Review it.") == [("review", "it"), ("review", "it")]


def test_sigmoid_at_zero() -> None:
    assert sigmoid(0.0) == pytest.approx(0.5)


def test_sigmoid_increases() -> None:
    assert sigmoid(-1.0) < sigmoid(0.0) < sigmoid(1.0)
    assert sigmoid(-1.0) == pytest.approx(0.26894142)
    assert sigmoid(1.0) == pytest.approx(0.73105858)


def test_sigmoid_extremes() -> None:
    assert sigmoid(-1000.0) == pytest.approx(0.0)
    assert sigmoid(1000.0) == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("features", "expected"),
    [
        pytest.param([1, 1, 0, 1], 0.9309, id="automate-review"),
        pytest.param([1, 1, 1, 1], 0.0832, id="do-not-automate-review"),
    ],
)
def test_predict_control_pair(features: list[float], expected: float) -> None:
    # automate, manual, not automate, review
    weights = [2.0, 0.5, -5.0, 0.1]
    assert predict(features, weights, bias=0.0) == pytest.approx(expected, abs=0.00005)


def test_predict_with_bias() -> None:
    assert predict([1.0], [2.0], bias=-2.0) == pytest.approx(0.5)


@pytest.mark.parametrize(("features", "weights"), [([1, 0], [2.0]), ([1], [2.0, 0.5])])
def test_predict_rejects_mismatched_lengths(features: list[float], weights: list[float]) -> None:
    with pytest.raises(ValueError):
        predict(features, weights, bias=0.0)
