"""Check statically identifiable ORM operations against the reviewed writer grants.

Check calls whose mapped target is known. Dynamic SQL, cascades, trigger behavior
and calls through untyped arguments are covered by the real PostgreSQL workloads.
Run from the checkout root with python -m tests.permission_gate.source_contract.
"""
import ast
from pathlib import Path

from app.extensions import db
from scripts.neoermac_database_roles import reviewed_grants


def model_of(node, models, variables):
    if isinstance(node, ast.Name):
        return variables.get(node.id) or models.get(node.id)
    if isinstance(node, ast.Attribute):
        return model_of(node.value, models, variables)
    if isinstance(node, ast.Call):
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name in ("get", "insert", "delete", "update", "select") and node.args:
            first = node.args[0]
            if isinstance(first, ast.Name) and first.id in models:
                return models[first.id]
        if name in ("first", "one", "one_or_none", "filter", "filter_by", "order_by",
                    "with_for_update", "all", "limit", "populate_existing"):
            return model_of(func, models, variables)
        if isinstance(func, ast.Name):
            return models.get(func.id)
    return None


def requirements(function, models):
    variables = {}
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            value = model_of(node.value, models, variables)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    variables[target.id] = value
                for field in ast.walk(target):
                    if isinstance(field, ast.Attribute) and isinstance(field.ctx, ast.Store):
                        yield model_of(field.value, models, variables), "UPDATE", field.attr, node.lineno
        if isinstance(node, ast.Attribute) and node.attr == "query":
            yield model_of(node.value, models, variables), "SELECT", None, node.lineno
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in models:
            yield models[node.func.id], "INSERT", None, node.lineno
        if isinstance(node.func, ast.Attribute):
            if node.func.attr == "with_for_update":
                yield model_of(node.func.value, models, variables), "LOCK", None, node.lineno
            if node.func.attr == "delete":
                target = node.args[0] if node.args else node.func.value
                yield model_of(target, models, variables), "DELETE", None, node.lineno
            if node.func.attr in ("values", "update"):
                target = node.func.value
                # values() also appears on INSERT. Only inspect UPDATE here.
                if node.func.attr == "values" and not (
                        isinstance(target, ast.Call) and isinstance(target.func, ast.Name)
                        and target.func.id == "update"):
                    continue
                table = model_of(target, models, variables)
                for keyword in node.keywords:
                    if keyword.arg:
                        yield table, "UPDATE", keyword.arg, node.lineno
                if node.args and isinstance(node.args[0], ast.Dict):
                    for key in node.args[0].keys:
                        if isinstance(key, ast.Constant) and isinstance(key.value, str):
                            yield table, "UPDATE", key.value, node.lineno
        if isinstance(node.func, ast.Name) and node.func.id in ("insert", "delete") and node.args:
            yield model_of(node.args[0], models, variables), node.func.id.upper(), None, node.lineno


def main():
    grants, columns = reviewed_grants()
    mapped = {m.class_.__name__: m.local_table.name for m in db.Model.registry.mappers}
    root = Path(__file__).resolve().parents[2]
    checked, errors = set(), set()
    for package in ("app", "integrations"):
        for path in sorted((root / package).rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
            models = dict(mapped)
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    for alias in node.names:
                        if alias.name in mapped:
                            models[alias.asname or alias.name] = mapped[alias.name]
            for fn in ast.walk(tree):
                if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                for table, action, field, line in requirements(fn, models):
                    if not table or (field and field not in db.metadata.tables[table].c):
                        continue
                    checked.add((path, fn.name, table, action, field))
                    if action in grants[table] or field in columns.get(table, ()):
                        continue
                    if action == "LOCK" and ("UPDATE" in grants[table] or columns.get(table)):
                        continue
                    errors.add(f"{path.relative_to(root)}:{line} {fn.name}: {action} {table} {field or ''}")
    print(f"Checked {len(checked)} mapped operation signatures across {len({s[0] for s in checked})} files.")
    for error in sorted(errors):
        print(error)
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
