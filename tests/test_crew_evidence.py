import json

from semantic_text2sql.crew_evidence import build_review_packet
from semantic_text2sql.models import SemanticFinding


def test_review_only_for_material_findings_and_never_includes_rows() -> None:
    def packet(findings: list[SemanticFinding]) -> str | None:
        return build_review_packet(
            question="Count orders", candidate="SELECT COUNT(*) FROM orders",
            dialect="sqlite", columns={"orders": {"id"}},
            context={"relationships": [], "rows": [["private"]]},
            contract={"output_grain": ["customer"]}, findings=findings,
        )

    assert packet([]) is None
    assert packet([SemanticFinding(status="PASS", code="GRAIN", evidence="Matches")]) is None
    actual = packet([SemanticFinding(
        status="FAIL", code="GRAIN", evidence="Missing requested grouping",
    )])
    assert actual and "private" not in actual
    parsed = json.loads(actual)
    assert parsed["candidate_sql"] == "SELECT COUNT(*) FROM orders"
    assert parsed["evidence"]["schema"] == {"orders": ["id"]}
    assert parsed["evidence"]["findings"][0]["code"] == "GRAIN"
