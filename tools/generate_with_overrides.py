"""Run the generated class/API generator with optional maintainer overrides."""

import argparse
import shutil
import tempfile
import json
import os
from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
GENERATOR_DIR = PROJECT_ROOT / "generator"
if str(GENERATOR_DIR) not in sys.path:
    sys.path.insert(0, str(GENERATOR_DIR))

from generator.JsonToTreeClass import (  # noqa: E402
    DEFAULT_API_OUTPUT_FILE,
    DEFAULT_OUTPUT_FILE,
    DEFAULT_SCHEMA_FILE,
    generate_into as generate,
    load_generator_overrides,
)
from validators.id_relationships import (  # noqa: E402
    DEFAULT_RELATIONSHIPS_PATH,
    check_files as check_id_relationship_files,
)
from validators.api_aliases import (  # noqa: E402
    DEFAULT_ALIASES_PATH,
    check_files as check_api_aliases_files,
)
from generator.publication import publish  # noqa: E402
from generator.id_relationships import load_relationship_config  # noqa: E402
from generator.model_builder import DEFAULT_MODEL_ENTRY, handle_methods_text, write_builder_api_manifest  # noqa: E402


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate generated_class.py and generated_api.py with optional maintainer overrides.",
    )
    parser.add_argument(
        "--schema-file",
        default=DEFAULT_SCHEMA_FILE,
        help=(
            "Input JSON schema file. Defaults to "
            f"{DEFAULT_SCHEMA_FILE.relative_to(PROJECT_ROOT).as_posix()}."
        ),
    )
    parser.add_argument(
        "--output-file",
        default=DEFAULT_OUTPUT_FILE,
        help="Output generated_class.py path.",
    )
    parser.add_argument(
        "--api-output-file",
        default=DEFAULT_API_OUTPUT_FILE,
        help="Output generated_api.py path.",
    )
    parser.add_argument(
        "--overrides",
        default=None,
        help="Optional maintainer-authored generator_overrides.json path.",
    )
    parser.add_argument(
        "--backend-export",
        type=Path,
        help="Optional backend JSON export rules. Defaults are resolved from the input schema.",
    )
    parser.add_argument(
        "--include-spec-dir",
        action="append",
        default=[],
        type=Path,
        help=(
            "Additional directory to search for included spec files. "
            "Can be passed more than once."
        ),
    )
    parser.add_argument(
        "--manifest-dir",
        default=None,
        help="Directory for schema/API manifests. Defaults to the generated API directory.",
    )
    parser.add_argument(
        "--relationships",
        default=None,
        type=Path,
        help=(
            "Optional path to id_relationships JSON config. "
            f"Example default: {DEFAULT_RELATIONSHIPS_PATH}"
        ),
    )
    parser.add_argument(
        "--skip-id-relationship-check",
        action="store_true",
        help="Skip validating id_relationships.json against generated manifests.",
    )
    parser.add_argument(
        "--api-aliases",
        dest="api_aliases",
        default=None,
        type=Path,
        help=(
            "Optional path to api_aliases JSON config. "
            f"Example default: {DEFAULT_ALIASES_PATH}"
        ),
    )
    parser.add_argument(
        "--skip-api-aliases",
        action="store_true",
        help="Do not merge api_aliases into the generator overrides.",
    )
    parser.add_argument(
        "--skip-api-alias-check",
        dest="skip_api_alias_check",
        action="store_true",
        help="Skip validating api_aliases against generated manifests.",
    )
    parser.add_argument(
        "--builder-api-manifest",
        default=None,
        type=Path,
        help="Output builder_api_manifest.json path. Defaults to the manifest directory.",
    )
    parser.add_argument(
        "--model-entry",
        default=DEFAULT_MODEL_ENTRY,
        help="Model builder entry name written to builder_api_manifest.json.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    manifest_dir = _manifest_dir(args)
    with tempfile.TemporaryDirectory() as tmp:
        stage = Path(tmp)
        staged = argparse.Namespace(**vars(args))
        staged.output_file = stage / "class.py"
        staged.api_output_file = stage / "api.py"
        staged.manifest_dir = stage
        staged.builder_api_manifest = stage / "builder_api_manifest.json"
        result = generate_checked(staged, manifest_reference=_manifest_reference(args))
        if result:
            return result
        publish(stage, args.output_file, args.api_output_file, manifest_dir, args.builder_api_manifest)
    print(f"Generated {args.output_file} and {args.api_output_file}")
    return 0


def _manifest_reference(args):
    path = (args.builder_api_manifest or _manifest_dir(args) / "builder_api_manifest.json").resolve()
    try:
        return Path(os.path.relpath(path, Path(args.api_output_file).resolve().parent)).as_posix()
    except ValueError:  # Output and manifest can live on different Windows drives.
        return path.as_posix()


def generate_checked(args, *, manifest_reference=None):
    generator_overrides = merged_generator_overrides(
        args.overrides,
        None if args.skip_api_aliases else args.api_aliases,
    )
    if args.backend_export is not None:
        generator_overrides["backend_export"] = json.loads(args.backend_export.read_text(encoding="utf-8"))
    builder = generator_overrides.get("builder", {})
    relationships, relationship_rules = load_relationship_config(args.relationships, statuses={"required"}, rules=builder)
    producers = {r["producer"] for r in relationships}
    producers.update(group["producer"] for group in relationship_rules.get("id_groups", {}).values() if "producer" in group)
    owners = []
    if args.relationships is not None and not builder.get("base"):
        for relation in relationships:
            owner = relation["producer"].rpartition(".")[0]
            if owner.endswith("[*]") and "." not in owner:
                owners.append(owner[:-3])
        if owners:
            generator_overrides["builder"] = {**builder, "selection_owners": sorted(set(owners))}
    generate(
        schema_file=args.schema_file,
        output_file=args.output_file,
        api_output_file=args.api_output_file,
        manifest_dir=args.manifest_dir,
        generator_overrides=generator_overrides,
        include_spec_dirs=args.include_spec_dir,
        id_producers=producers,
    )
    manifest_dir = _manifest_dir(args)
    if args.relationships is not None or builder:
        builder_api_manifest_path = (
            args.builder_api_manifest
            if args.builder_api_manifest is not None
            else manifest_dir / "builder_api_manifest.json"
        )
        manifest_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(GENERATOR_DIR / "relationship_store.py", manifest_dir / "relationship_store.py")
        manifest = write_builder_api_manifest(
            args.relationships,
            manifest_dir / "class_tree_manifest.json",
            builder_api_manifest_path,
            model_entry=args.model_entry,
            rules=builder,
        )
        methods = handle_methods_text(manifest, item_returns=builder.get("item_returns"))
        if owners:
            methods += f"\nBUILDER_MANIFEST_PATH = {manifest_reference or _manifest_reference(args)!r}\n"
        (manifest_dir / "handle_methods.py").write_text(methods, encoding="utf-8")

    if args.relationships is not None and not args.skip_id_relationship_check:
        issues = check_id_relationship_files(
            args.relationships,
            manifest_dir / "class_tree_manifest.json",
            manifest_dir / "generated_api_manifest.json",
            rules=builder,
        )
        if issues:
            print("FAILED: id relationship validation found issues:")
            for issue in issues:
                print(f"- {issue}")
            return 1

        print("OK: id relationship check passed.")

    if (
        args.api_aliases is not None
        and not args.skip_api_alias_check
        and not args.skip_api_aliases
    ):
        issues = check_api_aliases_files(
            args.api_aliases,
            manifest_dir / "generated_api_manifest.json",
        )
        if issues:
            print("FAILED: api aliases validation found issues:")
            for issue in issues:
                print(f"- {issue}")
            return 1

        print("OK: api aliases check passed.")

    return 0


def _manifest_dir(args):
    if args.manifest_dir is not None:
        return Path(args.manifest_dir)
    return Path(args.api_output_file).parent


def merged_generator_overrides(overrides_file=None, api_aliases_path=None):
    overrides = load_generator_overrides(overrides_file)
    if api_aliases_path is None:
        return overrides

    with Path(api_aliases_path).open(encoding="utf-8") as f:
        data = json.load(f)

    aliases = data.get("api_aliases")
    if not isinstance(aliases, list):
        raise ValueError(f"api aliases file must contain an api_aliases list: {api_aliases_path}")
    overrides["api_aliases"] = [*overrides["api_aliases"], *aliases]
    for key in ("shortcuts", "field_alias_suffixes", "factory_names"):
        if key in data:
            if overrides[key] and overrides[key] != data[key]:
                raise ValueError(f"Conflicting {key} in --overrides and --api-aliases")
            overrides[key] = data[key]
    return overrides


if __name__ == "__main__":
    raise SystemExit(main())
