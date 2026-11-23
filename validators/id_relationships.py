import argparse
import json
from dataclasses import dataclass
from pathlib import Path

from generator.id_relationships import (
    load_id_relationships,
    namespace_groups,
    paired_namespaces as configured_pairs,
    parse_relationship_config,
    relationships_by_builder_api,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GENERATED_DIR = PROJECT_ROOT / "generated"
DEFAULT_RELATIONSHIPS_PATH = (
    PROJECT_ROOT
    / "examples"
    / "config_capabilities"
    / "id_relationships.example.json"
)
DEFAULT_CLASS_TREE_MANIFEST_PATH = DEFAULT_GENERATED_DIR / "class_tree_manifest.json"
DEFAULT_GENERATED_API_MANIFEST_PATH = DEFAULT_GENERATED_DIR / "generated_api_manifest.json"


@dataclass
class PathMatch:
    exists: bool
    terminal_class_paths: set


class ClassTreeIndex:
    def __init__(self, manifest):
        self.params_by_class_path = {
            entry["class_path"]: set(entry.get("params", []))
            for entry in manifest
            if isinstance(entry, dict) and entry.get("class_path")
        }
        self.children_by_parent = {}
        for class_path in self.params_by_class_path:
            if "." not in class_path:
                continue
            parent = class_path.rsplit(".", 1)[0]
            self.children_by_parent.setdefault(parent, []).append(class_path)

    def resolve_path(self, relationship_path):
        candidates = {"Root"}
        segments = _split_relationship_path(relationship_path)

        for index, (segment, is_array) in enumerate(segments):
            is_last = index == len(segments) - 1
            next_candidates = set()
            terminal_matches = set()

            for class_path in candidates:
                params = self.params_by_class_path.get(class_path, set())
                if segment == "*":
                    matching_children = self.children_by_parent.get(class_path, [])
                    next_candidates.update(matching_children)
                    if is_last:
                        terminal_matches.update(
                            child
                            for child in matching_children
                            if self.params_by_class_path.get(child)
                        )
                    continue

                if segment not in params:
                    continue

                if is_last:
                    terminal_matches.add(class_path)
                else:
                    next_candidates.update(
                        self._matching_children_for_param(class_path, segment)
                    )

            if is_last:
                return PathMatch(bool(terminal_matches), terminal_matches)

            if not next_candidates:
                return PathMatch(False, set())

            if is_array:
                next_candidates = self._expand_array_candidates(next_candidates)
            candidates = next_candidates

        return PathMatch(False, set())

    def _matching_children_for_param(self, class_path, param):
        result = []
        for child in self.children_by_parent.get(class_path, []):
            leaf = child.rsplit(".", 1)[-1]
            if param in _leaf_param_candidates(leaf):
                result.append(child)
        return result

    def _expand_array_candidates(self, class_paths):
        expanded = set(class_paths)
        for class_path in class_paths:
            prefix = class_path + "."
            for candidate in self.params_by_class_path:
                if candidate.startswith(prefix):
                    expanded.add(candidate)
        return expanded


def load_json(path):
    with Path(path).open(encoding="utf-8") as f:
        return json.load(f)


def validate_relationships_against_manifests(
    relationships,
    class_tree_manifest,
    generated_api_manifest,
    *, paired_namespaces=(), namespaces=None, rules=None,
):
    issues = []

    try:
        relationships, rules = parse_relationship_config(relationships, rules)
        namespace_groups(relationships, rules)
        pairs = [*paired_namespaces, *configured_pairs(rules)]
    except ValueError as exc:
        return [f"id_relationships.json structure error: {exc}"]

    try:
        relationships_by_builder_api(relationships)
    except ValueError as exc:
        issues.append(str(exc))

    class_tree = ClassTreeIndex(class_tree_manifest)
    if namespaces is None:
        namespaces = rules.get("namespaces")
    # Root is the public config constructor, outside the list of generated factories.
    api_class_paths = {"Root"} | _manifest_class_paths(generated_api_manifest)

    for relationship in relationships:
        builder_api = relationship["builder_api"]
        if namespaces is not None and relationship["namespace"] not in namespaces:
            issues.append(f"Unknown namespace for {builder_api}: {relationship['namespace']}")
        for field in ("producer", "consumer"):
            relationship_path = relationship[field]
            match = class_tree.resolve_path(relationship_path)
            if not match.exists:
                issues.append(
                    "%s path not found in class_tree_manifest for %s: %s"
                    % (field, builder_api, relationship_path)
                )
                continue

            if not match.terminal_class_paths.intersection(api_class_paths):
                issues.append(
                    "%s path exists in class_tree_manifest but is not exported "
                    "in generated_api_manifest for %s: %s"
                    % (field, builder_api, relationship_path)
                )

    for first, second in pairs:
        left = _relationships_by_suffix(relationships, first)
        right = _relationships_by_suffix(relationships, second)
        if left != right:
            issues.append(f"Relationship methods differ between {first} and {second}: {left} != {right}")
    return issues


def check_files(
    relationships_path=DEFAULT_RELATIONSHIPS_PATH,
    class_tree_manifest_path=DEFAULT_CLASS_TREE_MANIFEST_PATH,
    generated_api_manifest_path=DEFAULT_GENERATED_API_MANIFEST_PATH,
    **rules,
):
    return validate_relationships_against_manifests(
        load_json(relationships_path),
        load_json(class_tree_manifest_path),
        load_json(generated_api_manifest_path),
        **rules,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate id_relationships.json against generated manifests."
    )
    parser.add_argument(
        "--relationships",
        default=DEFAULT_RELATIONSHIPS_PATH,
        type=Path,
        help="Path to id_relationships JSON config.",
    )
    parser.add_argument(
        "--class-tree-manifest",
        default=DEFAULT_CLASS_TREE_MANIFEST_PATH,
        type=Path,
        help="Path to class_tree_manifest.json.",
    )
    parser.add_argument(
        "--generated-api-manifest",
        default=DEFAULT_GENERATED_API_MANIFEST_PATH,
        type=Path,
        help="Path to generated_api_manifest.json.",
    )
    args = parser.parse_args(argv)

    issues = check_files(
        args.relationships,
        args.class_tree_manifest,
        args.generated_api_manifest,
    )
    if issues:
        print("FAILED: id relationship validation found issues:")
        for issue in issues:
            print(f"- {issue}")
        return 1

    relationship_count = len(load_id_relationships(args.relationships))
    print(
        "OK: %d id relationship(s) match generated manifests."
        % relationship_count
    )
    return 0


def _manifest_class_paths(manifest):
    return {
        entry["class_path"]
        for entry in manifest
        if isinstance(entry, dict) and entry.get("class_path")
    }


def _split_relationship_path(path):
    result = []
    for raw_segment in path.split("."):
        is_array = raw_segment.endswith("[*]")
        segment = raw_segment[:-3] if is_array else raw_segment
        result.append((segment, is_array))
    return result


def _leaf_param_candidates(class_leaf):
    candidates = {class_leaf}
    if class_leaf:
        candidates.add(class_leaf[0].lower() + class_leaf[1:])
    return candidates


def _relationships_by_suffix(relationships, namespace):
    prefix = namespace + "."
    result = {}
    for relationship in relationships:
        if relationship["namespace"] != namespace:
            continue
        builder_api = relationship["builder_api"]
        if not builder_api.startswith(prefix):
            continue
        result[builder_api[len(prefix):]] = relationship["consumer"]
    return result


if __name__ == "__main__":
    raise SystemExit(main())
