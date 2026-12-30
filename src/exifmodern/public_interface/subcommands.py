"""The subcommands of ``exifmodern`` that ``exiftool`` does not have."""

from __future__ import annotations

lazy import argparse
lazy import json
lazy import sys
lazy from collections.abc import Callable, Mapping, Sequence
lazy from pathlib import Path

lazy from exifmodern.exiftool_command.geolocation_list import geolocation_list_request
lazy from exifmodern.exiftool_command.options import CommandOptions
lazy from exifmodern.json_types import JsonArray, JsonObject, JsonValue
lazy from exifmodern.package_resources import (
    generated_index_package_path,
    installed_files,
    runtime_data_resource_path,
)
lazy from exifmodern.public_api import (
    CapabilityQueryRequest,
    FileInspectRequest,
    MetadataAssignment,
    MetadataAssignmentOperation,
    MetadataWriteRequest,
    PublicTagLookupRequest,
    WritePolicy,
    capability_query_result_to_json_value,
    file_inspect_result_to_json_value,
    inspect_file,
    metadata_write_result_to_json_value,
    public_tag_lookup_result_to_json_value,
    query_capabilities,
    query_tag_lookup,
    write_metadata,
)
lazy from exifmodern.public_api.places import list_geolocation
lazy from exifmodern.public_api.privacy import (
    PrivacyRequest,
    find_private_data,
    privacy_result_to_json_value,
    private_items_to_json_value,
    remove_private_data,
)
lazy from exifmodern.public_api.serialization import (
    public_geolocation_list_result_to_json_value,
)
lazy from exifmodern.public_interface.capability_text import render_capability_query_text
lazy from exifmodern.public_interface.diagnostic_output import (
    exit_code_for_status,
    print_diagnostics,
)
lazy from exifmodern.public_interface.privacy_text import render_cleaned_file, render_private_items
lazy from exifmodern.public_interface.server_mode import main as run_server

type _Run = Callable[[argparse.Namespace, argparse.ArgumentParser], int]


def run_subcommand(name: str, arguments: Sequence[str]) -> int:
    """Run a subcommand, and return its exit status. Exits if an argument is wrong."""
    if name == "server":
        return run_server(arguments)
    description, add_arguments, run = _SUBCOMMANDS[name]
    parser = argparse.ArgumentParser(prog=f"exifmodern {name}", description=description)
    add_arguments(parser)
    return run(parser.parse_args(arguments), parser)


def _print_json(value: JsonValue) -> None:
    print(json.dumps(value, indent=2, sort_keys=True))


def _add_inspect_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("paths", nargs="+", type=Path, help="file paths to inspect")


def _run_inspect(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    result = inspect_file(FileInspectRequest(paths=tuple(args.paths)))
    _print_json(file_inspect_result_to_json_value(result))
    return exit_code_for_status(result.status)


def _add_write_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="TAG=VALUE",
        help="set a metadata tag value; may be repeated",
    )
    parser.add_argument(
        "--delete",
        action="append",
        default=[],
        metavar="TAG",
        help="delete a metadata tag or group; may be repeated",
    )
    parser.add_argument(
        "--overwrite-original",
        action="store_true",
        help="replace the file, and keep no copy of the original",
    )
    parser.add_argument(
        "--overwrite-original-in-place",
        action="store_true",
        help="replace what is in the file, which keeps its attributes and links",
    )
    parser.add_argument(
        "-P",
        "-preserve",
        "--preserve",
        "--preserve-file-times",
        dest="preserve_file_times",
        action="store_true",
        help="keep the modification time of the file",
    )
    parser.add_argument(
        "-o",
        "-out",
        "--output-file",
        dest="write_output_file",
        metavar="OUTFILE",
        help="write metadata to a new output file instead of modifying the source",
    )
    parser.add_argument(
        "-sep",
        "-separator",
        dest="list_separator",
        default=None,
        help="set list item separator for splitting supported list writes",
    )
    parser.add_argument(
        "--tag-lookup-package",
        "--tag-lookup-package-path",
        dest="tag_lookup_package_path",
        type=Path,
        metavar="PATH",
        help="also tell which tags the changes concern, from this generated-index package",
    )
    parser.add_argument("paths", nargs="+", type=Path, help="file paths to write")


def _run_write(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Write what ``--set`` and ``--delete`` say, and print the result as JSON."""
    changes = [MetadataAssignment(tag, operation="delete") for tag in args.delete]
    for assignment in args.set:
        tag, equals, value = assignment.partition("=")
        if not equals:
            parser.error(f"--set requires TAG=VALUE, and not {assignment!r}")
        operation: MetadataAssignmentOperation = "set"
        if tag.endswith(("+", "-")):
            operation = "add_list_value" if tag.endswith("+") else "delete_list_value"
            tag = tag[:-1]
        changes.append(MetadataAssignment(tag, value, operation))
    policy: WritePolicy = "preserve_original"
    if args.overwrite_original:
        policy = "overwrite_original"
    if args.overwrite_original_in_place:
        policy = "overwrite_original_in_place"
    try:
        result = write_metadata(
            MetadataWriteRequest(
                paths=tuple(args.paths),
                changes=tuple(changes),
                policy=policy,
                preserve_file_times=args.preserve_file_times,
                output_path=args.write_output_file,
                list_separator=args.list_separator,
                tag_lookup_package_path=args.tag_lookup_package_path,
            )
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(metadata_write_result_to_json_value(result), indent=2, sort_keys=True))
    print_diagnostics(result.diagnostics)
    return int(result.status != "ok")


def _add_privacy_arguments(parser: argparse.ArgumentParser) -> None:
    where = parser.add_mutually_exclusive_group(required=True)
    where.add_argument(
        "-o",
        "--output",
        metavar="PATH",
        help="write a clean copy: a file, a folder, or a format such as %%d%%f_public.%%%%e",
    )
    where.add_argument(
        "--in-place",
        action="store_true",
        help="replace the file by the clean one, and keep no copy of the original",
    )
    where.add_argument(
        "--check",
        action="store_true",
        help="only tell what is private in the files. The status is 1 if there is something",
    )
    parser.add_argument(
        "--keep",
        action="append",
        default=[],
        metavar="TAG",
        help="let this tag stay, such as Copyright; may be repeated",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="also remove the camera, the lens and the exposure",
    )
    parser.add_argument(
        "--format", choices=("text", "json"), default="text", help="how to print the result"
    )
    parser.add_argument("paths", nargs="+", type=Path, help="files to clean")


def _run_privacy(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Remove private data from files, or tell which they have."""
    if args.check:
        return _check_privacy(args.paths, args.keep, as_json=args.format == "json")
    request = PrivacyRequest(
        paths=tuple(args.paths),
        keep=tuple(args.keep),
        is_strict=args.strict,
        output_path=args.output,
        in_place=args.in_place,
    )
    try:
        result = remove_private_data(request)
    except ValueError as error:
        parser.error(str(error))
    if args.format == "json":
        _print_json(privacy_result_to_json_value(result))
    else:
        for file in result.files:
            print(render_cleaned_file(file), end="")
    return int(result.status != "ok")


def _check_privacy(paths: Sequence[Path], keep: Sequence[str], *, as_json: bool) -> int:
    missing = [path for path in paths if not path.is_file()]
    found = {path: find_private_data(path, keep=keep) for path in paths if path not in missing}
    if as_json:
        files: JsonArray = [
            {"path": path.as_posix(), "found": private_items_to_json_value(items)}
            for path, items in found.items()
        ]
        _print_json({"files": files, "missing": [path.as_posix() for path in missing]})
    else:
        for path, items in found.items():
            print(render_private_items(path, items), end="")
    for path in missing:
        print(f"Error: File not found - {path}", file=sys.stderr)
    return int(bool(missing) or any(found.values()))


def _add_capabilities_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--include-experimental",
        action="store_true",
        help="include experimental capabilities in the report",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="render capabilities as structured JSON or user-readable text",
    )
    parser.add_argument(
        "--tag",
        "--tag-name",
        dest="tag_names",
        action="append",
        default=[],
        metavar="TAG",
        help=(
            "include package-backed capability detail for this tag name or wildcard; "
            "may be repeated"
        ),
    )
    parser.add_argument(
        "--tag-lookup-package",
        "--tag-lookup-package-path",
        dest="tag_lookup_package_path",
        type=Path,
        metavar="PATH",
        help="generated-index package path used to resolve --tag capability detail",
    )
    parser.add_argument(
        "--writable-tag",
        "--writable-tag-name",
        dest="writable_tag_names",
        action="append",
        default=[],
        metavar="TAG",
        help=(
            "include package-backed TagLookup writable selection diagnostics for this "
            "tag name; may be repeated"
        ),
    )


def _run_capabilities(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    package_path = args.tag_lookup_package_path
    if package_path is None and (args.tag_names or args.writable_tag_names):
        package_path = generated_index_package_path()
    result = query_capabilities(
        CapabilityQueryRequest(
            include_experimental=args.include_experimental,
            tag_names=tuple(args.tag_names),
            writable_tag_names=tuple(args.writable_tag_names),
            tag_lookup_package_path=package_path,
        )
    )
    if args.format == "text":
        print(render_capability_query_text(result), end="")
    else:
        _print_json(capability_query_result_to_json_value(result))
    return exit_code_for_status(result.status)


def _add_tag_lookup_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--tag-lookup-package",
        "--tag-lookup-package-path",
        dest="tag_lookup_package_path",
        type=Path,
        metavar="PATH",
        help=(
            "generated-index package path used to resolve tag lookup queries; "
            "defaults to the bundled production package"
        ),
    )
    parser.add_argument(
        "--tag",
        "--tag-name",
        dest="tag_names",
        action="append",
        default=[],
        metavar="TAG",
        help="resolve this tag name or wildcard through TagLookup; may be repeated",
    )
    parser.add_argument(
        "--writable-tag",
        "--writable-tag-name",
        dest="writable_tag_names",
        action="append",
        default=[],
        metavar="TAG",
        help="resolve writable selection diagnostics for this tag; may be repeated",
    )


def _run_tag_lookup(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    result = query_tag_lookup(
        PublicTagLookupRequest(
            package_path=args.tag_lookup_package_path or generated_index_package_path(),
            tag_names=tuple(args.tag_names),
            writable_tag_names=tuple(args.writable_tag_names),
        )
    )
    _print_json(public_tag_lookup_result_to_json_value(result))
    print_diagnostics(result.diagnostics)
    return exit_code_for_status(result.status)


def _add_listgeo_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-sort", action="store_true", help="sort by the names of the cities")
    parser.add_argument(
        "-api",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="GeolocFeature, GeolocMinPop, GeolocAltNames or GeoDir, as for ExifTool",
    )
    parser.add_argument(
        "-lang",
        default="",
        metavar="CODE",
        help="a language for the names, such as de or zh-cn",
    )
    parser.add_argument(
        "--geolocation-package",
        "--geolocation-package-path",
        dest="geolocation_package_path",
        type=Path,
        metavar="PATH",
        help="another Geolocation.dat, or the folder that has it",
    )
    parser.add_argument("--json", action="store_true", help="print an object with all fields")


def _run_listgeo(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    options = CommandOptions()
    for setting in args.api:
        name, equals, value = setting.partition("=")
        if problem := options.set(name, value if equals else 1):
            parser.error(problem)
    if (package := args.geolocation_package_path) is not None:
        folder = package if package.is_dir() else package.parent
        if not (folder / "Geolocation.dat").is_file():
            parser.error(f"there is no geolocation database at {package}")
        options.set("GeoDir", str(folder))
    request = geolocation_list_request(
        options,
        sort_by_city=args.sort,
        include_title=True,
        language=args.lang.lower().replace("-", "_"),
    )
    result = list_geolocation(request)
    if args.json:
        _print_json(public_geolocation_list_result_to_json_value(result))
    else:
        print(result.rendered_text, end="")
    return 0


def _add_package_data_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="json",
        help="render package data diagnostics as structured JSON or text",
    )


def _run_package_data(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    report = _public_package_data_report()
    if args.format == "json":
        _print_json(report)
    else:
        print(_render_public_package_data_text(report), end="")
    return 1 if report["damaged_files"] else 0


def _public_package_data_report() -> JsonObject:
    checked, damaged = installed_files()
    data = runtime_data_resource_path
    resources = {
        "generated_index_manifest": data("generated-index", "manifest.json"),
        "generated_index_lists": data("generated-index", "lists.json"),
        "generated_index_tag_lookup": data("generated-index", "tag_lookup.json"),
        "generated_index_tags": data("generated-index", "tags.json"),
        "geolocation_database": data("geolocation", "Geolocation.dat"),
        "tag_programs": data("tag_tables", "expressions.programs"),
        "tag_tables": data("tag_tables", "Exif.tables"),
    }
    payload: JsonObject = {
        "operation": "package-data",
        "checked_files": checked,
        "damaged_files": [*damaged],
        "resources": [
            _public_package_data_resource_record(name, path)
            for name, path in sorted(resources.items())
        ],
    }
    return payload


def _public_package_data_resource_record(
    name: str,
    path: Path | None,
) -> JsonObject:
    exists = path is not None and path.exists()
    return {
        "name": name,
        "path": "" if path is None else path.as_posix(),
        "exists": exists,
        "size_bytes": path.stat().st_size if exists and path is not None else 0,
    }


def _render_public_package_data_text(report: Mapping[str, JsonValue]) -> str:
    resources = report.get("resources")
    if not isinstance(resources, list):
        return ""
    lines = ["ExifModern package data resources:"]
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        name = resource.get("name", "")
        exists = resource.get("exists", False)
        size_bytes = resource.get("size_bytes", 0)
        path = resource.get("path", "")
        lines.append(f"  {name}: exists={exists} size={size_bytes} path={path}")
    damaged = report.get("damaged_files")
    if isinstance(damaged, list) and report.get("checked_files"):
        lines.append(f"{report['checked_files']} files of the installation checked")
        lines.append(f"{len(damaged)} files missing or damaged")
        lines.extend(f"  {name}" for name in damaged)
    return "\n".join(lines) + "\n"


_SUBCOMMANDS: dict[str, tuple[str, Callable[[argparse.ArgumentParser], None], _Run]] = {
    "inspect": (
        "Tell how files are made up, as JSON.",
        _add_inspect_arguments,
        _run_inspect,
    ),
    "write": (
        "Change metadata in files, and print the result as JSON.",
        _add_write_arguments,
        _run_write,
    ),
    "privacy": (
        "Remove what files tell about their owner, and check that it is gone.",
        _add_privacy_arguments,
        _run_privacy,
    ),
    "capabilities": (
        "Tell what the program can do, and look up tags.",
        _add_capabilities_arguments,
        _run_capabilities,
    ),
    "tag-lookup": (
        "Find tags by name with ExifTool's TagLookup, and which can be written.",
        _add_tag_lookup_arguments,
        _run_tag_lookup,
    ),
    "listgeo": (
        "List the cities of the database.",
        _add_listgeo_arguments,
        _run_listgeo,
    ),
    "package-data": (
        "Report the paths and sizes of the data that ExifModern is installed with.",
        _add_package_data_arguments,
        _run_package_data,
    ),
}
