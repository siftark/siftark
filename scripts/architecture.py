"""Inspect static imports within siftark, including imports inside functions."""

import argparse
import ast
import json
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src"


def imports_in(node, *, include_type_only, type_flags=frozenset()):
    if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        # typing.TYPE_CHECKING is false at runtime under its imported local spelling.
        type_flags = set(type_flags)
        for statement in node.body:
            if isinstance(statement, ast.Import):
                type_flags.update(
                    f"{a.asname or a.name}.TYPE_CHECKING"
                    for a in statement.names
                    if a.name == "typing"
                )
            elif isinstance(statement, ast.ImportFrom) and statement.module == "typing":
                type_flags.update(
                    a.asname or a.name for a in statement.names if a.name == "TYPE_CHECKING"
                )

    if not include_type_only and isinstance(node, ast.If):
        test = node.test
        negated = isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not)
        if ast.unparse(test.operand if negated else test) in type_flags:
            for child in node.body if negated else node.orelse:
                yield from imports_in(child, include_type_only=False, type_flags=type_flags)
            return
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        yield node
    else:
        for child in ast.iter_child_nodes(node):
            yield from imports_in(child, include_type_only=include_type_only, type_flags=type_flags)


def inspect_imports(root: Path, *, include_type_only: bool = False):
    """Return explicit module edges and policy targets for named package re-exports."""
    modules = {}
    for path in (root / "siftark").rglob("*.py"):
        parts = path.relative_to(root).with_suffix("").parts
        module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
        modules[module] = path
    if not modules:
        raise ValueError(f"no siftark Python modules under {root}")

    graph = {name: set() for name in modules}
    symbol_imports = {name: set() for name in modules}
    reexports = {}
    for module, path in modules.items():
        is_package = path.stem == "__init__"
        package = module if is_package else module.rpartition(".")[0]
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        top_level = set(tree.body)
        for node in imports_in(tree, include_type_only=include_type_only):
            if isinstance(node, ast.Import):
                graph[module].update(a.name for a in node.names if a.name in modules)
                continue
            parent = node.module or ""
            if node.level:
                base = package.split(".")[: len(package.split(".")) - node.level + 1]
                parent = ".".join([*base, parent] if parent else base)
            for alias in node.names:
                child = f"{parent}.{alias.name}"
                target = child if child in modules else parent
                if target not in modules:
                    continue
                if target != module:
                    graph[module].add(target)
                ref = (parent, alias.name)
                symbol_imports[module].add(ref)
                if is_package and node in top_level:
                    reexports[module, alias.asname or alias.name] = ref

    # A named facade symbol can itself be re-exported by another package.
    # Only its owning module participates in the additional boundary check;
    # the Tarjan graph still consists solely of imports present in source.
    targets = {name: edges.copy() for name, edges in graph.items()}
    for module, imports in symbol_imports.items():
        for ref in imports:
            seen = set()
            while ref in reexports and ref not in seen:
                seen.add(ref)
                ref = reexports[ref]
            if seen:
                child = ".".join(ref)
                owner = child if child in modules else ref[0]
                if owner != module:
                    targets[module].add(owner)
    return graph, targets


def cyclic_components(graph: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan strongly connected components; a component of size one has no cycle here."""
    indices = {}
    low = {}
    stack = []
    active = set()
    components = []

    def visit(module):
        indices[module] = low[module] = len(indices)
        stack.append(module)
        active.add(module)
        for target in graph[module]:
            if target not in indices:
                visit(target)
                low[module] = min(low[module], low[target])
            elif target in active:
                low[module] = min(low[module], indices[target])
        if low[module] == indices[module]:
            group = []
            while True:
                member = stack.pop()
                active.remove(member)
                group.append(member)
                if member == module:
                    break
            if len(group) > 1:
                components.append(sorted(group))

    for module in graph:
        if module not in indices:
            visit(module)
    return sorted(components)


def boundary_errors(graph):
    entry_packages = {"webui", "cli", "desktop", "mcp_server"}
    for origin, targets in sorted(graph.items()):
        source = origin.split(".")[1:]
        for dest in sorted(targets):
            target = dest.split(".")[1:]
            if (
                target[:1]
                and target[0] in entry_packages
                and (not source or source[0] not in entry_packages)
            ):
                yield f"{origin} -> {dest}: core code must not import an application entry point"
            if (
                source[:1] == ["desktop"]
                and source[-1] != "app"
                and target[:1] == ["webui"]
            ):
                yield f"{origin} -> {dest}: share native operations via siftark.application"
            if source[:2] == ["webui", "pages"] and target[:2] == ["webui", "routes"]:
                yield f"{origin} -> {dest}: pass data into pages, do not import HTTP handlers"
            if source[:1] == ["webui"] and len(source) > 1 and target == ["webui", "app"]:
                yield f"{origin} -> {dest}: application wiring depends on its web features"
            if (
                len(source) >= 2
                and source[0] == "adapters"
                and len(target) >= 3
                and target[0] == "adapters"
                and target[-1] == "pipeline"
                and source[1] != target[1]
            ):
                yield f"{origin} -> {dest}: share capture operations outside platform pipelines"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=SOURCE)
    parser.add_argument("--format", choices=["summary", "json", "dot"], default="summary")
    parser.add_argument(
        "--include-type-only",
        action="store_true",
        help="include imports guarded by TYPE_CHECKING in the map",
    )
    parser.add_argument("--check", action="store_true", help="enforce production import boundaries")
    args = parser.parse_args()
    if args.check and args.include_type_only:
        parser.error("--check applies to runtime imports")
    try:
        graph, targets = inspect_imports(args.root, include_type_only=args.include_type_only)
    except ValueError as exc:
        parser.error(str(exc))
    cycles = cyclic_components(graph)
    if args.format == "dot":
        print("digraph modules {")
        for name, edges in sorted(graph.items()):
            print(f'  "{name}";')
            for target in sorted(edges):
                print(f'  "{name}" -> "{target}";')
        print("}")
    elif args.format == "json":
        print(
            json.dumps(
                {
                    "imports": {k: sorted(v) for k, v in sorted(graph.items())},
                    "cyclic_components": cycles,
                },
                indent=2,
            )
        )
    else:
        print(
            f"{len(graph)} modules, {sum(map(len, graph.values()))} import edges, "
            f"{len(cycles)} cyclic components."
        )
        for component in cycles:
            print(len(component), " ".join(s.removeprefix("siftark.") for s in component))

    if args.check:
        errors = list(boundary_errors(targets))
        for error in errors:
            print(error)
        if cycles or errors:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
