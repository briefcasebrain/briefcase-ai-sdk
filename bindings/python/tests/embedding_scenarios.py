"""Seeded synthetic output embeddings with planted changes, for the four embedding
drift use cases. Each record's output text is eight words drawn uniformly from ten
five-letter words, unique per record, so the lexical and length signals see one
distribution everywhere and only the embedding moves. Vectors share a common mean, as real embeddings do."""

import random
from typing import Dict, List, Optional, Tuple

DIM = 48
WORDS = "alpha bravo delta gamma sigma omega kappa theta tango radar".split()  # all 5 letters


def spectrum(dim: int = DIM) -> List[float]:
    """Power-law per-axis standard deviations: a few common directions, a long rare tail."""
    return [1.0 / (1 + i) ** 0.9 for i in range(dim)]


def common_mean(dim: int = DIM) -> List[float]:
    return [0.5 if i % 2 == 0 else -0.5 for i in range(dim)]


class Corpus:
    """Holds every generated vector, keyed by output text, and embeds by lookup."""

    def __init__(self, seed: int, dim: int = DIM):
        self.rng = random.Random(seed)
        self.words = random.Random(seed + 1_000_003)
        self.dim = dim
        self.sd = spectrum(dim)
        self.mean = common_mean(dim)
        self.vectors: Dict[str, List[float]] = {}
        self.count = 0

    def draw(self, scale: float = 1.0, offset: Optional[List[float]] = None) -> List[float]:
        v = [m + self.rng.gauss(0.0, s * scale) for m, s in zip(self.mean, self.sd)]
        if offset is not None:
            v = [a + b for a, b in zip(v, offset)]
        return v

    def record(self, vector: List[float], minute: int, tag: str = "") -> Dict:
        text = " ".join(self.words.choice(WORDS) for _ in range(8))
        while text in self.vectors:
            text = " ".join(self.words.choice(WORDS) for _ in range(8))
        self.vectors[text] = vector
        rec = {
            "decision_type": "llm.vendor.answer", "decision_id": f"{tag}d{self.count}",
            "status": "ok", "outputs": {"content": text},
            "started_at": f"2026-11-{1 + minute // 1440:02d}T{(minute // 60) % 24:02d}:"
                          f"{minute % 60:02d}:00+00:00",
        }
        self.count += 1
        return rec

    def batch(self, n: int, start_minute: int, scale: float = 1.0,
              offset: Optional[List[float]] = None, tag: str = "") -> List[Dict]:
        return [self.record(self.draw(scale, offset), start_minute + i, tag) for i in range(n)]

    def embed(self, texts: List[str]) -> List[List[float]]:
        return [self.vectors[t] for t in texts]


def axis(dim: int, i: int, length: float) -> List[float]:
    v = [0.0] * dim
    v[i] = length
    return v


def narrowed(seed: int = 11) -> Tuple[Corpus, List[Dict], List[Dict], List[Dict]]:
    """Use case 1: the vendor's answers collapse to 40% of their former spread."""
    c = Corpus(seed)
    base = c.batch(400, 0)
    same = c.batch(200, 400)
    narrow = c.batch(200, 600, scale=0.4 ** 0.5)
    return c, base, same, narrow


def new_request_type(seed: int = 12, share: float = 0.1) -> Tuple[Corpus, List[Dict], List[Dict], set]:
    """Use case 2: a slice of the window answers a new kind of request, off along a
    direction the baseline barely uses."""
    c = Corpus(seed)
    base = c.batch(400, 0)
    window, planted = [], set()
    rare = axis(c.dim, c.dim - 3, 2.5)
    for i in range(300):
        if c.rng.random() < share:
            rec = c.record(c.draw(offset=rare), 400 + i, "new-")
            planted.add(rec["decision_id"])
        else:
            rec = c.record(c.draw(), 400 + i)
        window.append(rec)
    return c, base, window, planted


def common_vs_rare(seed: int = 13, length: float = 0.12) -> Tuple[Corpus, List[Dict], List[Dict], List[Dict]]:
    """Use case 3: the same-size centroid move along the most common direction and
    along a rare one."""
    c = Corpus(seed)
    base = c.batch(400, 0)
    common = c.batch(300, 400, offset=axis(c.dim, 0, length))
    rare = c.batch(300, 700, offset=axis(c.dim, c.dim - 1, length))
    return c, base, common, rare


def stream(seed: int = 14, change_at: int = 700, total: int = 1100) -> Tuple[Corpus, List[Dict]]:
    """Use case 4: a long stream whose answers start drifting at record ``change_at``."""
    c = Corpus(seed)
    out = c.batch(change_at, 0)
    out += c.batch(total - change_at, change_at, offset=axis(c.dim, c.dim - 2, 0.4))
    return c, out
