"""v1.4 M2: `Iterate` delta drift. A re-stated `set_constraints` entry keeps its parent identity.

Zero tokens. Live T2-r1 evidence: the model re-emitted `power_limit` with a new threshold, a different `metric_port` and no
`definition_expr`, so the child could not converge (0.1993 USD, 13 cycles).
"""
from __future__ import annotations

from artifax_agent.schemas.llm_io import (
    ConstraintDraft, DesignVariableDraft, ObjectiveDraft, TaskSpecDelta, TaskSpecDraft,
)
from artifax_agent.service.revision import apply_delta, changes_vs_parent


def _parent() -> TaskSpecDraft:
    return TaskSpecDraft(
        task_id="auv", physical_regime="steady", required_subsystems=("hull",),
        design_variables=(DesignVariableDraft(name="v", unit_expr="m/s", lo=1.5, hi=4.0),),
        objectives=(ObjectiveDraft(objective_id="range", metric_port="R", direction="MAXIMIZE", unit_expr="m",
                                   hypervolume_ref=1.0, definition_expr="E_bat / P_tot * v"),),
        constraints=(ConstraintDraft(constraint_id="power_limit", description="power", metric_port="P_tot",
                                     comparator="<=", threshold=200.0, unit_expr="W",
                                     definition_expr="P_hotel + P_prop"),
                     ConstraintDraft(constraint_id="mass_cap", description="mass", metric_port="m_tot",
                                     comparator="<=", threshold=50.0, unit_expr="kg")),
        global_constants=(), governing_equations=())


def _restate(**kw) -> ConstraintDraft:
    base = dict(constraint_id="power_limit", description="power", metric_port="P_tot", comparator="<=", threshold=220.0,
                unit_expr="W")
    base.update(kw)
    return ConstraintDraft(**base)


def test_omitted_definition_expr_is_inherited_from_the_parent_entry():
    child = apply_delta(_parent(), TaskSpecDelta(set_constraints=(_restate(),)))
    k = next(c for c in child.constraints if c.constraint_id == "power_limit")
    assert k.threshold == 220.0 and k.definition_expr == "P_hotel + P_prop" and k.metric_port == "P_tot"


def test_metric_port_rewrite_reverts_unless_the_directive_names_it():
    delta = TaskSpecDelta(set_constraints=(_restate(metric_port="P_elec"),))
    k = next(c for c in apply_delta(_parent(), delta).constraints if c.constraint_id == "power_limit")
    assert k.metric_port == "P_tot" and k.definition_expr == "P_hotel + P_prop"
    k2 = next(c for c in apply_delta(_parent(), delta, "measure the limit on P_elec instead").constraints
              if c.constraint_id == "power_limit")
    assert k2.metric_port == "P_elec" and k2.definition_expr is None  # the old formula defined another port


def test_explicit_definition_expr_and_new_entries_are_untouched():
    delta = TaskSpecDelta(set_constraints=(_restate(definition_expr="P_tot_new"),
                                           _restate(constraint_id="new_cap", metric_port="X", threshold=1.0)))
    child = apply_delta(_parent(), delta)
    assert next(c for c in child.constraints if c.constraint_id == "power_limit").definition_expr == "P_tot_new"
    assert next(c for c in child.constraints if c.constraint_id == "new_cap").metric_port == "X"


def test_changes_vs_parent_is_exactly_the_requested_change():
    parent = _parent()
    child = apply_delta(parent, TaskSpecDelta(
        set_constraints=(_restate(),),
        set_design_variables=(DesignVariableDraft(name="v", unit_expr="m/s", lo=1.2, hi=4.5),)))
    changes = changes_vs_parent(parent, child)
    assert {(c["kind"], c["id"], tuple(c["fields"])) for c in changes} == {
        ("constraint", "power_limit", ("threshold",)), ("design_variable", "v", ("hi", "lo"))}
