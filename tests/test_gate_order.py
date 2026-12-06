"""Landing-gate order by expected value of failing early (alloy.recipes.gate_order)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from alloy.config import CommandSpec, ConfigError, GateOrderSpec, RecipeConfig
from alloy.recipes.gate_order import bucket_of, load_ranking, order_checks

NOW = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
SG, SU, SA = "server-gates", "server-unit", "server-affected"
CG, CA, TAGS = "client-gates", "client-affected", "repo-tags"
RECIPE_ORDER = [SG, SU, SA, CG, CA, TAGS]
AREAS = {
    "client": ["packages/client/**"],
    "server": ["packages/server/**"],
    "migrations": ["packages/server/lib/data/database/migration/**"],
}


def specs(*names):
    return [CommandSpec(cmd=name) for name in names]


def ranking(stats, *, constraints=(), generated=NOW):
    return {
        "version": 1,
        "generated_at": generated.isoformat(),
        "areas": AREAS,
        "commands": {cmd: {"by_area": by_area} for cmd, by_area in stats.items()},
        "constraints": list(constraints),
    }


def flat(p_fail_cost):
    return {cmd: {"*": {"p_fail": p, "cost_s": c, "n": 50}} for cmd, (p, c) in p_fail_cost.items()}


SYNTHETIC = flat(
    {
        SG: (0.02, 40),  # ratio 0.0005/s
        SU: (0.06, 480),  # 0.000125
        SA: (0.15, 600),  # 0.00025
        CG: (0.05, 70),  # 0.00071
        CA: (0.12, 540),  # 0.00022
        TAGS: (0.001, 5),  # 0.0002
    }
)


def test_orders_by_p_fail_over_cost_descending():
    order = order_checks(specs(*RECIPE_ORDER), ["packages/client/a.dart", "packages/server/b.dart"], ranking(SYNTHETIC))
    assert [c.cmd for c in order.checks] == [CG, SG, SA, CA, TAGS, SU]
    assert order.fallback is None and order.bucket == "client+server"
    assert "p_fail=0.050 cost=70s" in order.lines[0]


def test_nothing_is_skipped_and_cheap_gates_keep_running():
    data = ranking(flat({SG: (0.0, 40), CG: (0.0, 70), SA: (0.9, 600)}))
    order = order_checks(specs(SG, SA, CG), ["packages/server/x"], data)
    assert sorted(c.cmd for c in order.checks) == sorted([SG, SA, CG])
    assert [c.cmd for c in order.checks][0] == SA


def test_conditional_stats_by_touched_area():
    stats = {
        SA: {"*": {"p_fail": 0.10, "cost_s": 600}, "migrations+server": {"p_fail": 0.60, "cost_s": 900}},
        SU: {"*": {"p_fail": 0.08, "cost_s": 300}},
    }
    server_only = order_checks(specs(SU, SA), ["packages/server/lib/a.dart"], ranking(stats))
    assert [c.cmd for c in server_only.checks] == [SU, SA]
    with_migration = order_checks(
        specs(SU, SA), ["packages/server/lib/data/database/migration/m0400.dart"], ranking(stats)
    )
    assert with_migration.bucket == "migrations+server"
    assert [c.cmd for c in with_migration.checks] == [SA, SU]
    assert "stats: migrations+server" in with_migration.lines[0]


def test_bucket_names_every_touched_area():
    assert bucket_of(AREAS, ["packages/client/a", "docs/x.md"]) == "client"
    assert bucket_of(AREAS, ["docs/x.md"]) == "other"
    assert bucket_of(AREAS, ["packages/server/lib/data/database/migration/m1.dart"]) == "migrations+server"


def test_constraints_keep_a_dependency_ahead_of_a_better_ratio():
    data = ranking(SYNTHETIC, constraints=[{"before": SU, "after": CG, "why": "generates code CG analyses"}])
    order = order_checks(specs(*RECIPE_ORDER), ["packages/client/a", "packages/server/b"], data)
    names = [c.cmd for c in order.checks]
    assert names == [SG, SA, CA, TAGS, SU, CG], "CG waits for SU; the rest keep their ratio order"


def test_constraints_on_unselected_commands_are_ignored():
    data = ranking(SYNTHETIC, constraints=[{"before": "not-selected", "after": CG}])
    order = order_checks(specs(CG, CA), ["packages/client/a"], data)
    assert [c.cmd for c in order.checks] == [CG, CA]


def test_a_constraint_cycle_falls_back_to_recipe_order():
    data = ranking(SYNTHETIC, constraints=[{"before": CG, "after": CA}, {"before": CA, "after": CG}])
    order = order_checks(specs(CA, CG), ["packages/client/a"], data)
    assert [c.cmd for c in order.checks] == [CA, CG] and "cycle" in order.fallback


def test_a_command_without_stats_falls_back_to_recipe_order():
    order = order_checks(specs(CA, "new-check"), ["packages/client/a"], ranking(SYNTHETIC))
    assert [c.cmd for c in order.checks] == [CA, "new-check"]
    assert "no stats for `new-check`" in order.fallback
    assert order.report().startswith("landing gate order: recipe order")


def test_ties_keep_recipe_order():
    data = ranking(flat({CA: (0.1, 100), CG: (0.1, 100)}))
    assert [c.cmd for c in order_checks(specs(CA, CG), ["packages/client/a"], data).checks] == [CA, CG]


@pytest.fixture
def ranking_file(tmp_path):
    def write(data, name="scripts/ranking.json"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data) if not isinstance(data, str) else data)
        return tmp_path

    return write


def test_load_ranking_fallbacks(ranking_file, tmp_path):
    spec = GateOrderSpec(ranking="scripts/ranking.json", max_age_days=14)
    assert load_ranking(None, [tmp_path], NOW) == (None, "no landing_gate_order configured")
    assert "not found" in load_ranking(spec, [tmp_path], NOW)[1]
    root = ranking_file("{not json")
    assert "unreadable" in load_ranking(spec, [root], NOW)[1]
    root = ranking_file({**ranking(SYNTHETIC), "version": 2})
    assert "not version 1" in load_ranking(spec, [root], NOW)[1]
    root = ranking_file(ranking(SYNTHETIC, generated=NOW - timedelta(days=20)))
    data, why = load_ranking(spec, [root], NOW)
    assert data is None and "stale (20 days > 14)" in why
    root = ranking_file(ranking(SYNTHETIC, generated=NOW - timedelta(days=3)))
    data, why = load_ranking(spec, [root], NOW)
    assert data is not None and why == ""


def test_the_second_root_is_tried(ranking_file, tmp_path):
    root = ranking_file(ranking(SYNTHETIC))
    data, _ = load_ranking(GateOrderSpec(ranking="scripts/ranking.json"), [tmp_path / "missing", root], NOW)
    assert data is not None


def test_recipe_parses_landing_gate_order():
    config = RecipeConfig.parse({"name": "x", "landing_gate_order": {"ranking": "a.json", "max_age_days": 7}})
    assert config.landing_gate_order == GateOrderSpec(ranking="a.json", max_age_days=7.0)
    assert RecipeConfig.parse({"name": "x"}).landing_gate_order is None
    with pytest.raises(ConfigError):
        RecipeConfig.parse({"name": "x", "landing_gate_order": {"max_age_days": 7}})
    with pytest.raises(ConfigError):
        RecipeConfig.parse({"name": "x", "landing_gate_order": {"ranking": "a.json", "max_age_days": 0}})


def test_a_cheap_prerequisite_moves_up_with_the_likely_red_suite_it_unblocks():
    data = ranking(
        flat({SG: (0.0, 40), SA: (0.25, 500), TAGS: (0.001, 5), SU: (0.07, 490)}),
        constraints=[{"before": SG, "after": SA}, {"before": SG, "after": SU}],
    )
    order = order_checks(specs(SG, SU, SA, TAGS), ["packages/server/a"], data)
    # SG alone (ratio 0) would sit behind TAGS (0.0002/s); SG+SA is 0.00046/s.
    assert [c.cmd for c in order.checks] == [SG, SA, TAGS, SU]
