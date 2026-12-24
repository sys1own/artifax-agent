"""Which parts of a sealed task the user stated and which the AI assumed (web metadata, zero LLM).

The planner records one label per constant, bound, constraint and law of every draft it hands out. The record is written into
the project that seals that draft and inherited by linked revisions, so an assumption never turns into "the user's" just
because a parent locked it. Nothing here touches the sealed TaskSpec, the certificates or the audit.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping

from pydantic import ValidationError

from hypo_verify.ir.units import UnitError, parse_unit

from ..docs_writer.dossier import read_proposed_laws
from ..consistency.pinned_params import is_pack_constant, is_universal_constant
from ..extensions.shbt.loader import load_shbt_pack
from ..schemas.llm_io import TaskSpecDraft
from ..schemas.task_spec import TaskSpec
from . import ART
from .lineage import _HEADER_RE
from .provenance import Provenance, classify_provenance, user_stated_equation
from .readonly import latest_run, open_db
from .revision import task_to_draft

__all__ = ["SCHEMA", "draft_key", "provenance_record", "law_texts", "assumed_laws", "assumed_of", "assumptions_in_core",
           "assumed_law_texts",
           "read_record", "write_record", "project_record", "planner_record_path", "attach_planner_record",
           "record_sealed_run", "lock_provenance", "write_lock_provenance", "unspecified_named_parts"]

SCHEMA = "artifax.web.provenance.v1"
_FILE = "provenance.json"


def _short(port: Any) -> str:
    return str(port).rsplit(".", 1)[-1]


def _constants(spec: Any) -> list[tuple[str, float, str]]:
    found = getattr(spec, "constants", None)
    if found is None:
        found = getattr(spec, "global_constants", ()) or ()
    if isinstance(found, Mapping):
        return [(n, float(v[0]), str(v[1])) for n, v in found.items()]
    return [(c.name, float(c.value), str(c.unit_expr)) for c in found]


def _laws(spec: Any) -> list[tuple[str, str, str]]:
    """(symbol, "lhs = rhs", equation id) of every governing equation and definition."""
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for eq in getattr(spec, "governing_equations", ()) or ():
        lhs = eq.lhs_expr.strip()
        seen.add(lhs)
        if eq.rhs_expr.strip() != lhs:      # "x = x" states nothing, so it is nobody's law
            out.append((lhs, f"{lhs} = {eq.rhs_expr.strip()}", eq.equation_id))
    for item in (*spec.objectives, *spec.constraints):
        expr = getattr(item, "definition_expr", None)
        metric = _short(item.metric_port)
        if expr and metric not in seen and expr.strip() != metric:
            seen.add(metric)
            out.append((metric, f"{metric} = {expr}", ""))
    return out


def draft_key(draft: Mapping[str, Any]) -> str:
    """Identity of a drafted task's numbers and laws (independent of its directive text and wording)."""
    try:        # a browser sends 800.0 back as 800: normalize the number types before hashing
        draft = TaskSpecDraft.model_validate(dict(draft)).model_dump(mode="json")
    except (ValidationError, TypeError, ValueError):
        pass

    def strip(node: Any) -> Any:
        if isinstance(node, Mapping):
            return {k: strip(v) for k, v in node.items()
                    if k not in ("description", "physical_regime", "required_subsystems", "task_id") and v is not None}
        if isinstance(node, (list, tuple)):
            return [strip(v) for v in node]
        return node

    body = json.dumps(strip(dict(draft)), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _law_is_users(symbol: str, text: str, equation_id: str, spec: Any, prov: Provenance, user_text: str) -> bool:
    if symbol in prov.laws:
        return True
    for eq in getattr(spec, "governing_equations", ()) or ():
        if equation_id and eq.equation_id == equation_id:
            return user_stated_equation(eq.lhs_expr, eq.rhs_expr, user_text, spec)
    return user_stated_equation(*text.split(" = ", 1), user_text, spec)


def law_texts(spec: Any) -> list[tuple[str, str]]:
    """(symbol, "lhs = rhs") of every governing equation and definition of a task."""
    return [(symbol, text) for symbol, text, _eid in _laws(spec)]


def assumed_laws(spec: Any, prov: Provenance, user_text: str) -> list[str]:
    return [text for symbol, text, eid in _laws(spec)
            if not _law_is_users(symbol, text, eid, spec, prov, user_text)]


def _sealed_source(name: str, value: float, unit: str, pack: bool) -> str:
    """Who vouches for a constant the user did not state: physics, the sealed pack, or nobody."""
    try:
        q7 = tuple(int(x) for x in parse_unit(unit).dim)
    except (UnitError, ValueError, TypeError):
        return "assumed"
    if is_universal_constant(value, q7):
        return "universal"
    if pack and is_pack_constant(value, q7) and (value != round(value) or abs(value) >= 100 or name in _pack_names()):
        return "pack"
    return "assumed"


def _pack_names() -> frozenset[str]:
    try:
        return frozenset(load_shbt_pack().constants)
    except Exception:  # noqa: BLE001 - an unreadable pack vouches for nothing
        return frozenset()


def provenance_record(spec: Any, prov: Provenance, user_text: str, *, pack: bool = False) -> dict[str, Any]:
    def source(mine: bool) -> str:
        return "user" if mine else "assumed"

    return {
        "schema": SCHEMA,
        "constants": [{"name": n, "value": v, "unit": u,
                       "source": "user" if n in prov.constants else _sealed_source(n, v, u, pack)}
                      for n, v, u in _constants(spec)],
        "bounds": [{"name": d.name, "lo": float(d.lo), "hi": float(d.hi), "unit": str(d.unit_expr),
                    "lo_source": source((d.name, "lo") in prov.endpoints),
                    "hi_source": source((d.name, "hi") in prov.endpoints)} for d in spec.design_variables],
        "constraints": [{"id": c.constraint_id, "metric": _short(c.metric_port), "cmp": c.comparator,
                         "rhs": c.rhs_expr if c.rhs_expr else f"{c.threshold:g}", "unit": str(c.unit_expr),
                         "source": source(c.constraint_id in prov.constraints)} for c in spec.constraints],
        "laws": [{"symbol": symbol, "text": text,
                  "source": source(_law_is_users(symbol, text, eid, spec, prov, user_text))}
                 for symbol, text, eid in _laws(spec)],
    }


def assumed_of(record: Mapping[str, Any] | None) -> dict[str, set[str]]:
    """The assumed item names of a record, in the shape `classify_provenance` reads from the parent."""
    record = record or {}
    return {
        "constants": {c["name"] for c in record.get("constants", ()) if c.get("source") == "assumed"},
        "bounds": {f"{b['name']}.{end}" for b in record.get("bounds", ()) for end in ("lo", "hi")
                   if b.get(f"{end}_source") == "assumed"},
        "constraints": {c["id"] for c in record.get("constraints", ()) if c.get("source") == "assumed"},
        "laws": {x["symbol"] for x in record.get("laws", ()) if x.get("source") == "assumed"},
    }


def planner_record_path(web_private: Path, key: str) -> Path:
    return Path(web_private) / "planner" / "provenance" / f"{key}.json"


def read_record(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file() or path.is_symlink():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None


def write_record(path: Path, record: Mapping[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    except OSError:
        pass            # metadata only: a failed write must never block planning or a run


def project_record(ws: Path) -> dict[str, Any] | None:
    """The record of one project, or (a revision sealed without one) of its nearest recorded ancestor."""
    ws = Path(ws)
    for _ in range(16):
        record = read_record(ws / ART / "web" / _FILE)
        if record is not None:
            return record
        try:
            link = json.loads((ws / ART / "web" / "parent_link.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        name = str(link.get("project_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
            return None
        ws = ws.parent / name
    return None


def attach_planner_record(web_private: Path, ws: Path, draft: Mapping[str, Any] | None) -> None:
    """Carry the planner's record of a submitted draft into the project that will seal it (never into the parent)."""
    if not draft:
        return
    record = read_record(planner_record_path(web_private, draft_key(draft)))
    if record is not None:      # submitting a drafted task is the user's approval of what its card listed
        write_record(Path(ws) / ART / "web" / _FILE, {**record, "approved": True})


def _as_parent(record: Mapping[str, Any]) -> dict[str, Any]:
    """A record in the shape `classify_provenance` reads a locked parent in."""
    laws = [{"lhs": x["symbol"], "rhs": x["text"].split(" = ", 1)[-1]} for x in record.get("laws", ())]
    return {"constants": record.get("constants", ()), "design_variables": record.get("bounds", ()),
            "constraints": record.get("constraints", ()), "governing_equations": laws, "assumed": assumed_of(record)}


def _keep_inherited_laws(record: dict[str, Any], parent: Mapping[str, Any] | None) -> dict[str, Any]:
    """A law the parent records as the user's stays the user's when a revision carries it over unchanged; the follow-up
    text does not repeat it. Any change to it leaves it judged by the revision's own words."""
    def written(law: Mapping[str, Any]) -> tuple[str, str]:
        return str(law.get("symbol")), str(law.get("text", "")).replace(" ", "")

    mine = {written(x) for x in (parent or {}).get("laws", ()) if x.get("source") == "user"}
    for law in record.get("laws", ()):
        if written(law) in mine:
            law["source"] = "user"
    return record


def lock_provenance(ws: Path, task: TaskSpec, user_text: str, *, pack: bool = False) -> dict[str, Any] | None:
    """The record of a task about to be sealed from `user_text`, or None when a record is already there (the planner's) or
    nothing can be said (no user words, or a revision of an unrecorded parent)."""
    ws = Path(ws)
    path = ws / ART / "web" / _FILE
    user_text = _HEADER_RE.sub("", user_text or "")
    if path.exists() or not user_text.strip():
        return None
    inherited = project_record(ws)
    if inherited is None and (ws / ART / "web" / "parent_link.json").exists():
        return None             # a revision of an unrecorded parent: its items cannot be called assumptions
    try:
        draft = task_to_draft(task)
        parent = _as_parent(inherited) if inherited is not None else None
        record = provenance_record(draft, classify_provenance(draft, user_text, parent), user_text, pack=pack)
        return _keep_inherited_laws(record, inherited)
    except Exception:  # noqa: BLE001 - an unclassifiable draft is reported as unrecorded, never as the user's
        return None


def write_lock_provenance(ws: Path, record: Mapping[str, Any] | None) -> None:
    if record is not None:
        write_record(Path(ws) / ART / "web" / _FILE, record)


#: a part or alloy designation ("MAR-312X", "SS316"): a name whose properties only a data sheet fixes
_DESIGNATION_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Za-z]+-?\d{3,}[A-Za-z0-9-]*(?![A-Za-z0-9_])")
_OPT_IN_RE = re.compile(r"(?i)\b(?:assum\w*|estimat\w*|typical|representative|placeholder|illustrative)\b")


def unspecified_named_parts(record: Mapping[str, Any] | None, user_text: str, *, pack: bool = False) -> tuple[list[str], list[str]]:
    """(designations the user named, constants the model had to invent) when a named part is described neither by the
    request nor by the sealed pack and the user did not ask for assumed values. Both empty otherwise."""
    record = record or {}
    invented = [f"{c['name']} = {float(c['value']):g} {c.get('unit', '')}".strip()
                for c in record.get("constants", ()) if c.get("source") == "assumed"]
    text = _HEADER_RE.sub("", user_text or "")
    if not invented or _OPT_IN_RE.search(text):
        return [], []
    names = {x["name"] for key in ("constants", "bounds") for x in record.get(key, ())}
    described = ""
    if pack:
        try:
            loaded = load_shbt_pack()
            described = repr((loaded.constants, loaded.laws, loaded.no_go_invariants, loaded.regime_rules))
        except Exception:  # noqa: BLE001
            described = ""
    plain = re.sub(r"[-_]", "", described.lower())
    found = [d for d in dict.fromkeys(_DESIGNATION_RE.findall(text))
             if d not in names and not re.search(rf"(?<![a-z0-9]){re.escape(d.replace('-', '').lower())}(?![a-z0-9])", plain)]
    return (found, invented) if found else ([], [])


def record_sealed_run(ws: Path, user_text: str) -> None:
    """A sealed run without a record yet: record which sealed items the user's own words carry."""
    ws = Path(ws)
    try:
        db = open_db(ws, read_only=True)
        try:
            task = TaskSpec.model_validate_json(latest_run(db)["task_spec_json"])
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - presentation metadata only
        return
    write_lock_provenance(ws, lock_provenance(ws, task, user_text, pack=task.epistemic_scope != "STANDARD_PHYSICS"))


def _core(ws: Path) -> tuple[list[str], dict[str, Any], list[str]] | None:
    """(labels of the latest 0x17 core, sealed task spec, sealed assumed premises) of a workspace."""
    try:
        db = open_db(ws, read_only=True)
        try:
            row = latest_run(db)
            cert = db.query_one("SELECT payload_json FROM terminal_certificates WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                                (row["run_id"],))
            if cert is None:
                return None
            payload = json.loads(cert["payload_json"])
            return ([str(x) for x in payload.get("mus") or ()], json.loads(row["task_spec_json"] or "{}"),
                    [str(x) for x in payload.get("assumed_premises") or ()])
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - presentation metadata only
        return None


def assumed_law_texts(ws: Path) -> list[str]:
    """The governing laws of a project that the AI assumed."""
    record = project_record(ws) or {}
    locked = [x for x in record.get("laws", ()) if x.get("source") == "assumed"]
    seen = {x.get("symbol") for x in record.get("laws", ())}
    run = [x for x in read_proposed_laws(ws) if x["symbol"] not in seen]
    return [str(x.get("text", "")) for x in (*locked, *run)]


def assumptions_in_core(ws: Path) -> list[str]:
    """The AI-assumed items a certified infeasibility rests on (empty when none, or nothing was recorded)."""
    record, core = project_record(ws), _core(ws)
    if core is None:
        return []
    labels, task, sealed = core
    if sealed:
        return sealed     # the certificate itself seals the premises it rests on
    if record is None:
        return []
    constraints = {c.get("constraint_id"): c for c in task.get("constraints") or ()}
    laws = {x["symbol"]: x for x in record.get("laws", ())}
    constants = {c["name"]: c for c in record.get("constants", ())}
    bounds = {b["name"]: b for b in record.get("bounds", ())}
    found: list[str] = []

    def note(text: str) -> None:
        if text not in found:
            found.append(text)

    def unit(u: str) -> str:
        return "" if u in ("", "1") else f" {u}"

    def visit(symbol: str, seen: set[str]) -> None:
        if symbol in seen:
            return
        seen.add(symbol)
        item = constants.get(symbol)
        if item and item.get("source") == "assumed":
            note(f"{symbol} = {item['value']:g}{unit(item['unit'])}")
        law = laws.get(symbol)
        if law:
            if law.get("source") == "assumed":
                note(f"law {law['text']}")
            for name in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", law["text"].split("=", 1)[-1]):
                visit(name, seen)

    recorded = {c["id"]: c for c in record.get("constraints", ())}
    seen: set[str] = set()
    for label in labels:
        kind, _, name = label.partition(":")
        if kind == "constraint":
            item = recorded.get(name)
            locked = constraints.get(name) or {}
            if item and item.get("source") == "assumed":
                note(f"limit {item['metric']} {item['cmp']} {item['rhs']}{unit(item['unit'])}")
            metric = _short(locked.get("metric_port") or (item or {}).get("metric") or "")
            visit(metric, seen)
            for symbol in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", str(locked.get("rhs_expr") or "")):
                visit(symbol, seen)
        elif kind == "box":
            item = bounds.get(name)
            if item and "assumed" in (item.get("lo_source"), item.get("hi_source")):
                note(f"range {name} in [{item['lo']:g}, {item['hi']:g}]{unit(item['unit'])}")
        elif kind in ("law", "definition", "law_domain"):
            visit(name.rsplit(".", 1)[-1], seen)
    return found[:12]
