"""ML-01. Логистическая регрессия с заданными вручную весами."""

import math
import re
from itertools import pairwise


def generate_bigrams(text: str) -> list[tuple[str, str]]:
    """Вернуть пары соседних слов в нижнем регистре внутри каждого предложения."""
    text = text.lower()
    res: list[tuple[str, str]] = []
    for sentence in re.split(r"[.?!]", text):
        words = sentence.split()
        res.extend(pairwise(words))

    return res


def sigmoid(z: float) -> float:
    if z < 0:
        exp_z = math.exp(z)
        return exp_z / (1 + exp_z)

    return 1 / (1 + math.exp(-z))


def predict(features: list[float], weights: list[float], bias: float) -> float:
    """Оценить вероятность по признакам, весам и смещению."""
    z = 0.0

    for x, w in zip(features, weights, strict=True):
        z += x * w

    return sigmoid(z + bias)
