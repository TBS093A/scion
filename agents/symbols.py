"""Advisory changes to function definitions in verified Git trees."""

import hashlib
from collections import defaultdict
from pathlib import Path

from scion_agents import run


def definitions(source, suffix):
    from tree_sitter import Language, Parser

    if suffix == ".rs":
        import tree_sitter_rust as grammar
    else:
        import tree_sitter_python as grammar
    root = Parser(Language(grammar.language())).parse(source).root_node
    if root.has_error:
        raise ValueError("syntax")
    functions = defaultdict(list)
    pending = [(root, "")]
    while pending:
        node, prefix = pending.pop()
        if node.type in {
            "class_definition",
            "impl_item",
            "trait_item",
            "mod_item",
            "function_definition",
            "function_item",
        }:
            field = node.child_by_field_name(
                "type" if node.type == "impl_item" else "name"
            )
            if field:
                prefix += field.text.decode()[:160]
                if node.type in {"function_definition", "function_item"}:
                    body = (
                        node.parent
                        if node.parent.type == "decorated_definition"
                        else node
                    )
                    functions[prefix].append(hashlib.sha256(body.text).digest())
                prefix += "::" if suffix == ".rs" else "."
        pending.extend((child, prefix) for child in reversed(node.named_children))
    return functions


def compare(work, base, tree, files):
    def read(rev, path):
        obj = rev + ":" + path
        if not run(
            "git", "--literal-pathspecs", "ls-tree", "-z", rev, "--", path, cwd=work
        ):
            return b""
        if int(run("git", "cat-file", "-s", obj, cwd=work)) > 1_000_000:
            raise ValueError("large")
        return run("git", "cat-file", "blob", obj, cwd=work)

    report = {}
    for path in files:
        suffix = Path(path).suffix
        if suffix not in {".rs", ".py"}:
            continue
        if len(report) >= 100:
            break
        try:
            old, new = (definitions(read(rev, path), suffix) for rev in (base, tree))
            report[path] = {
                key: "added"
                if key not in old
                else "removed"
                if key not in new
                else "modified"
                for key in sorted(old.keys() | new.keys())
                if old.get(key) != new.get(key)
            }
        except (ImportError, RuntimeError, ValueError, OSError):
            report[path] = None
    return report
