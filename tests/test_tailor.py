from __future__ import annotations

from vela.embeddings import hash_embed
from vela.matching.tailor import apply_ops, validate_ops

BASE = """Asha Rao
Backend Engineer at Acme
Built the ledger service handling 4M transactions per day.
Worked with Python, Postgres and Redis.
"""


class TestTailorValidator:
    def test_valid_edit_is_kept(self):
        ops = [
            {
                "op": "replace",
                "path": "experience[0].bullets[0]",
                "from": "Built the ledger service handling 4M transactions per day.",
                "to": "Owned the ledger service handling 4M transactions per day.",
            }
        ]
        valid, dropped = validate_ops(BASE, ops)
        assert len(valid) == 1
        assert dropped == []

    def test_edit_introducing_new_skill_is_dropped(self):
        ops = [
            {
                "op": "replace",
                "path": "experience[0].bullets[0]",
                "from": "Worked with Python, Postgres and Redis.",
                "to": "Worked with Python, Postgres, Redis and Kafka.",
            }
        ]
        valid, dropped = validate_ops(BASE, ops)
        assert valid == []
        assert "Kafka" in dropped[0]["reason"]

    def test_edit_introducing_new_employer_is_dropped(self):
        ops = [
            {
                "op": "replace",
                "path": "experience[0].title",
                "from": "Backend Engineer at Acme",
                "to": "Backend Engineer at Stripe",
            }
        ]
        valid, dropped = validate_ops(BASE, ops)
        assert valid == []
        assert "Stripe" in dropped[0]["reason"]

    def test_source_must_exist(self):
        ops = [{"op": "replace", "path": "x", "from": "not in resume", "to": "y"}]
        valid, dropped = validate_ops(BASE, ops)
        assert valid == []
        assert "not found" in dropped[0]["reason"]

    def test_padding_is_rejected(self):
        ops = [
            {
                "op": "replace",
                "path": "summary",
                "from": "Backend Engineer at Acme",
                "to": "Backend Engineer at Acme " + "and much more " * 20,
            }
        ]
        valid, dropped = validate_ops(BASE, ops)
        assert valid == []
        assert "40%" in dropped[0]["reason"]

    def test_remove_is_allowed(self):
        ops = [
            {
                "op": "remove",
                "path": "experience[0].bullets[1]",
                "from": "Worked with Python, Postgres and Redis.",
                "to": "",
            }
        ]
        valid, _ = validate_ops(BASE, ops)
        assert len(valid) == 1

    def test_apply_is_deterministic(self):
        ops = [
            {
                "op": "replace",
                "path": "summary",
                "from": "Backend Engineer at Acme",
                "to": "Backend Engineer at Acme (payments)",
            }
        ]
        assert "Acme (payments)" in apply_ops(BASE, ops)


class TestHashEmbedding:
    def test_deterministic_and_normalised(self):
        a = hash_embed("python postgres redis")
        b = hash_embed("python postgres redis")
        assert a == b
        norm = sum(v * v for v in a) ** 0.5
        assert abs(norm - 1.0) < 1e-6

    def test_overlap_produces_similarity(self):
        a = hash_embed("python postgres redis")
        b = hash_embed("python postgres")
        c = hash_embed("figma design systems")
        dot_ab = sum(x * y for x, y in zip(a, b, strict=False))
        dot_ac = sum(x * y for x, y in zip(a, c, strict=False))
        assert dot_ab > dot_ac

    def test_empty_text_is_zero_vector(self):
        vec = hash_embed("")
        assert all(v == 0 for v in vec)
