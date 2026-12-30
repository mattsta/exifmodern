"""Package-local JSON serialization helpers for public API models."""

from __future__ import annotations

lazy from base64 import b64encode
lazy from pathlib import Path

lazy from exifmodern.json_types import JsonArray, JsonObject, JsonValue
lazy from exifmodern.public_api.capabilities import CapabilityQueryResult
lazy from exifmodern.public_api.inspection import FileInspectResult
lazy from exifmodern.public_api.requests import (
    Diagnostic,
    MetadataReadResult,
    OutputFileRoutingRequest,
    OutputPerSourceFileRouting,
    OutputPerTagFileRouting,
    OutputRenderRequest,
    PublicGeolocationListResult,
    PublicReadAlternateFile,
    PublicReadCondition,
    PublicReadFileOrder,
    PublicReadTagExclusion,
    _public_read_tag_selector_to_json_value,
    parse_public_read_tag_selector,
)
lazy from exifmodern.public_api.tag_lookup import (
    PublicTagLookupResult,
    TagLookupCapabilitySummary,
)
lazy from exifmodern.public_api.user_params import PublicUserParam
lazy from exifmodern.read_graph_runtime.models import (
    BinaryTagListValue,
    BinaryTagValue,
    StructureValue,
    TagValue,
)
lazy from exifmodern.read_graph_runtime.serialization import tag_value_to_json_value
lazy from exifmodern.renderer import JsonRecord
lazy from exifmodern.services.tag_lookup_runtime import (
    TagLookupRuntimeCandidate,
    TagLookupRuntimeCapability,
    TagLookupRuntimeResult,
    TagLookupSelectionResult,
)


def metadata_read_result_to_json_value(
    result: MetadataReadResult,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    files = result.output_files
    return {
        "status": result.status,
        "operation": "read",
        "paths": _path_values(result.request.paths),
        "tags": list(result.request.tags),
        "tag_exclusions": [
            _public_read_tag_exclusion_to_json_value(exclusion)
            for exclusion in result.request.tag_exclusions
        ],
        "recursive": result.request.recursive,
        "recurse_dot_directories": result.request.recurse_dot_directories,
        "ignore_directories": list(result.request.ignore_directories),
        "fast_scan_level": result.request.fast_scan_level,
        "extension_filters": [
            {"extension": extension_filter.extension, "mode": extension_filter.mode}
            for extension_filter in result.request.extension_filters
        ],
        "conditions": [
            _public_read_condition_to_json_value(condition)
            for condition in result.request.conditions
        ],
        "file_order": [
            _public_read_file_order_to_json_value(order) for order in result.request.file_order
        ],
        "alternate_files": [
            _public_read_alternate_file_to_json_value(alternate)
            for alternate in result.request.alternate_files
        ],
        "user_params": [
            _public_user_param_to_json_value(user_param)
            for user_param in result.request.user_params
        ],
        "render": output_render_request_to_json_value(result.request.render),
        "records": [
            {
                "path": str(record.path),
                "values": _json_record_value(record.values),
                "rendered_text": record.rendered_text,
                "rendered_binary": _binary_output_json_value(record.rendered_binary),
                "messages": list(record.messages),
            }
            for record in result.records
        ],
        "rendered_text": result.rendered_text,
        "rendered_binary": _binary_output_json_value(result.rendered_binary),
        "file_count": result.file_count,
        "condition_failed_count": result.condition_failed_count,
        "output_files": [] if files is None else [*files.created, *files.appended],
        "diagnostics": _diagnostic_values(
            result.diagnostics,
            include_evidence_ids=include_evidence_ids,
        ),
    }


def _public_read_tag_exclusion_to_json_value(exclusion: PublicReadTagExclusion) -> JsonObject:
    selector = parse_public_read_tag_selector(exclusion.raw)
    return {
        "raw": exclusion.raw,
        "selector": _public_read_tag_selector_to_json_value(selector),
    }


def _public_read_condition_to_json_value(condition: PublicReadCondition) -> JsonObject:
    return {
        "raw_option": condition.raw_option,
        "expression": condition.expression,
        "pass_number": condition.pass_number,
    }


def _public_read_file_order_to_json_value(order: PublicReadFileOrder) -> JsonObject:
    return {
        "raw_option": order.raw_option,
        "tag": order.tag,
        "fast_pass": order.fast_pass,
    }


def _public_user_param_to_json_value(user_param: PublicUserParam) -> JsonObject:
    return {
        "raw_argument": user_param.raw_argument,
        "name": user_param.name,
        "value": user_param.value,
        "extracted": user_param.extracted,
    }


def _public_read_alternate_file_to_json_value(alternate: PublicReadAlternateFile) -> JsonObject:
    return {
        "raw_option": alternate.raw_option,
        "path": alternate.path.as_posix(),
        "slot": alternate.slot,
    }


def output_render_request_to_json_value(request: OutputRenderRequest) -> JsonObject:
    value: JsonObject = {
        "format": request.format,
        "include_group_names": request.include_group_names,
        "include_unknown_tags": request.include_unknown_tags,
        "allow_duplicate_tags": request.allow_duplicate_tags,
        "group_name_families": list(request.group_name_families),
        "keeps_empty_groups": request.keeps_empty_groups,
        "short_tag_names": request.short_tag_names,
        "very_short_output": request.very_short_output,
        "sort_output": request.sort_output,
        "numeric_output": request.numeric_output,
        "csv_delimiter": request.csv_delimiter,
        "list_separator": request.list_separator,
        "join_list_values": request.join_list_values,
        "binary_output": request.binary_output,
        "output_file_routing": output_file_routing_request_to_json_value(
            request.output_file_routing
        ),
        "xml_tag_id_format": request.xml_tag_id_format,
        "xml_include_table_metadata": request.xml_include_table_metadata,
        "structured_output": request.structured_output,
        "list_item_index": request.list_item_index,
        "missing_tag_value": request.missing_tag_value,
        "verbose_level": request.verbose_level,
        "extract_embedded_level": request.extract_embedded_level,
        "scan_for_xmp": request.scan_for_xmp,
        "output_filter": request.output_filter,
        "output_charset": request.output_charset,
        "language_code": request.language_code,
        "print_format_templates": [
            {
                "source_kind": template.source_kind,
                "raw_argument": template.raw_argument,
                "line_count": len(template.lines),
                "append_inline_newline": template.append_inline_newline,
            }
            for template in request.print_format_templates
        ],
    }
    if request.suppress_binary_tags:
        value["suppress_binary_tags"] = True
    return value


def output_file_routing_request_to_json_value(request: OutputFileRoutingRequest) -> JsonObject:
    return {
        "unsafe_binary_policy": request.unsafe_binary_policy,
        "per_source_file": _output_per_source_file_routing_to_json_value(request.per_source_file),
        "per_tag_file": _output_per_tag_file_routing_to_json_value(request.per_tag_file),
    }


def _output_per_source_file_routing_to_json_value(
    request: OutputPerSourceFileRouting | None,
) -> JsonObject | None:
    if request is None:
        return None
    return {
        "format_template": request.format_template,
        "overwrite_policy": request.overwrite_policy,
    }


def _output_per_tag_file_routing_to_json_value(
    request: OutputPerTagFileRouting | None,
) -> JsonObject | None:
    if request is None:
        return None
    return {
        "format_template": request.format_template,
        "overwrite_policy": request.overwrite_policy,
        "extension_filters": [
            {"extension": extension_filter.extension, "mode": extension_filter.mode}
            for extension_filter in request.extension_filters
        ],
    }


def file_inspect_result_to_json_value(
    result: FileInspectResult,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    return {
        "status": result.status,
        "operation": "inspect",
        "paths": _path_values(result.request.paths),
        "records": [
            {
                "path": str(record.path),
                "file_type": record.file_type,
                "values": _json_record_value(record.values),
                "structure": record.structure,
            }
            for record in result.records
        ],
        "diagnostics": _diagnostic_values(
            result.diagnostics,
            include_evidence_ids=include_evidence_ids,
        ),
    }


def capability_query_result_to_json_value(
    result: CapabilityQueryResult,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    return {
        "status": result.status,
        "operation": "capabilities",
        "include_experimental": result.request.include_experimental,
        "tag_lookup_request": {
            "package_path": (
                None
                if result.request.tag_lookup_package_path is None
                else str(result.request.tag_lookup_package_path)
            ),
            "tag_names": list(result.request.tag_names),
            "writable_tag_names": list(result.request.writable_tag_names),
        },
        "tag_lookup_summary": tag_lookup_capability_summary_to_json_value(
            result.tag_lookup_summary,
            include_evidence_ids=include_evidence_ids,
        ),
        "tag_lookup_capabilities": [
            tag_lookup_runtime_capability_to_json_value(capability)
            for capability in result.tag_lookup_capabilities
        ],
        "tag_lookup_writable_selections": [
            tag_lookup_selection_result_to_json_value(selection)
            for selection in result.tag_lookup_writable_selections
        ],
        "capabilities": [
            {
                "name": capability.name,
                "status": capability.status,
                "summary": capability.summary,
                "surfaces": [
                    {
                        "name": surface.name,
                        "status": surface.status,
                        "summary": surface.summary,
                    }
                    for surface in capability.surfaces
                ],
            }
            for capability in result.capabilities
        ],
        "diagnostics": _diagnostic_values(
            result.diagnostics,
            include_evidence_ids=include_evidence_ids,
        ),
    }


def tag_lookup_capability_summary_to_json_value(
    summary: TagLookupCapabilitySummary | None,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject | None:
    if summary is None:
        return None
    value: JsonObject = {
        "package_path": str(summary.package_path),
        "package_loaded": summary.package_loaded,
        "table_count": summary.table_count,
        "lookup_tag_count": summary.lookup_tag_count,
        "tag_exists_count": summary.tag_exists_count,
        "composite_module_count": summary.composite_module_count,
        "queried_tag_count": summary.queried_tag_count,
        "wildcard_query_count": summary.wildcard_query_count,
        "resolved_tag_count": summary.resolved_tag_count,
        "exists_only_tag_count": summary.exists_only_tag_count,
        "missing_tag_count": summary.missing_tag_count,
        "writable_candidate_count": summary.writable_candidate_count,
        "writable_selection_count": summary.writable_selection_count,
        "writable_resolved_count": summary.writable_resolved_count,
        "writable_ambiguous_count": summary.writable_ambiguous_count,
        "writable_blocked_count": summary.writable_blocked_count,
        "writable_not_found_count": summary.writable_not_found_count,
    }
    if include_evidence_ids:
        value["evidence_ids"] = list(summary.evidence_ids)
    return value


def public_tag_lookup_result_to_json_value(
    result: PublicTagLookupResult,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    return {
        "status": result.status,
        "operation": "tag-lookup",
        "package_path": str(result.request.package_path),
        "tag_names": list(result.request.tag_names),
        "writable_tag_names": list(result.request.writable_tag_names),
        "tag_lookup_summary": tag_lookup_capability_summary_to_json_value(
            result.summary,
            include_evidence_ids=include_evidence_ids,
        ),
        "tag_lookup_results": [
            tag_lookup_runtime_result_to_json_value(
                tag_result,
                include_evidence_ids=include_evidence_ids,
            )
            for tag_result in result.tag_results
        ],
        "tag_lookup_writable_selections": [
            tag_lookup_selection_result_to_json_value(
                selection,
                include_evidence_ids=include_evidence_ids,
            )
            for selection in result.writable_selections
        ],
        "diagnostics": _diagnostic_values(
            result.diagnostics,
            include_evidence_ids=include_evidence_ids,
        ),
    }


def tag_lookup_runtime_result_to_json_value(
    result: TagLookupRuntimeResult,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    value: JsonObject = {
        "tag_name": result.request.tag_name,
        "lookup_key": result.lookup_key,
        "status": result.status,
        "resolved": result.resolved,
        "exists": result.exists,
        "exists_only": result.exists_only,
        "wildcard": result.wildcard,
        "matched_tag_names": list(result.matched_tag_names),
        "composite_module": result.composite_module,
        "candidates": [
            tag_lookup_runtime_candidate_to_json_value(candidate) for candidate in result.candidates
        ],
    }
    if include_evidence_ids:
        value["evidence_ids"] = list(result.source_reference_ids)
    return value


def tag_lookup_runtime_capability_to_json_value(
    capability: TagLookupRuntimeCapability,
) -> JsonObject:
    return {
        "tag_name": capability.tag_name,
        "status": capability.status,
        "exists": capability.exists,
        "writable": capability.writable,
        "wildcard": capability.wildcard,
        "matched_tag_names": list(capability.matched_tag_names),
        "candidate_count": capability.candidate_count,
        "composite_module": capability.composite_module,
        "candidates": [
            {
                "tag_name": candidate.tag_name,
                "table_number": candidate.table_number,
                "table_name": candidate.table_name,
                "tag_ids": list(candidate.tag_ids),
                "flattened_root_tag_id": candidate.flattened_root_tag_id,
            }
            for candidate in capability.candidates
        ],
    }


def tag_lookup_selection_result_to_json_value(
    selection: TagLookupSelectionResult,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    value: JsonObject = {
        "request": {
            "raw_name": selection.request.raw_name,
            "group_name": selection.request.group_name,
            "tag_name": selection.request.tag_name,
            "lookup_key": selection.request.lookup_key,
        },
        "route": selection.route,
        "outcome": selection.outcome,
        "resolved": selection.resolved,
        "blocked": selection.blocked,
        "candidates": [
            tag_lookup_runtime_candidate_to_json_value(candidate)
            for candidate in selection.candidates
        ],
        "selected_candidates": [
            tag_lookup_runtime_candidate_to_json_value(candidate)
            for candidate in selection.selected_candidates
        ],
        "blockers": [
            {
                "code": blocker.code,
                "detail": blocker.detail,
            }
            for blocker in selection.blockers
        ],
    }
    if include_evidence_ids:
        value["evidence_ids"] = list(selection.source_reference_ids)
    return value


def tag_lookup_runtime_candidate_to_json_value(
    candidate: TagLookupRuntimeCandidate,
) -> JsonObject:
    return {
        "tag_name": candidate.tag_name,
        "table_number": candidate.table_number,
        "table_name": candidate.table_name,
        "tag_ids": list(candidate.tag_ids),
        "flattened_root_tag_id": candidate.flattened_root_tag_id,
    }


def public_geolocation_list_result_to_json_value(result: PublicGeolocationListResult) -> JsonObject:
    request = result.request
    return {
        "status": "ok",
        "operation": "listgeo",
        "database": result.database.as_posix(),
        "sort_by_city": request.sort_by_city,
        "min_population": request.min_population,
        "feature_option": request.feature_option,
        "alternate_names_column_available": result.has_alternate_names,
        "rows": [
            {
                "city": listed.city.name,
                "region": listed.city.region,
                "subregion": listed.city.subregion,
                "country_code": listed.city.country_code,
                "country": listed.city.country,
                "timezone": listed.city.time_zone,
                "feature_code": listed.city.feature_code,
                "population": listed.city.population,
                "latitude": listed.city.latitude,
                "longitude": listed.city.longitude,
                "alternate_names": listed.alternate_names,
            }
            for listed in result.cities
        ],
        "rendered_text": result.rendered_text,
    }


def _path_values(paths: tuple[Path, ...]) -> JsonArray:
    return [str(path) for path in paths]


def _diagnostic_values(
    diagnostics: tuple[Diagnostic, ...],
    *,
    include_evidence_ids: bool = False,
) -> JsonArray:
    return [
        diagnostic_to_json_value(
            diagnostic,
            include_evidence_ids=include_evidence_ids,
        )
        for diagnostic in diagnostics
    ]


def _json_record_value(record: JsonRecord) -> JsonObject:
    return {key: _json_tag_value(value) for key, value in record.items()}


def _json_tag_value(value: TagValue) -> JsonValue:
    if isinstance(value, BinaryTagListValue):
        return {
            "type": "binary_list",
            "byte_count": value.byte_count,
            "item_count": value.item_count,
            "items": [_json_tag_value(item) for item in value.items],
        }
    if isinstance(value, BinaryTagValue):
        return _binary_tag_value_json_value(value)
    if isinstance(value, StructureValue):
        return tag_value_to_json_value(value)
    if isinstance(value, list):
        return [_json_tag_value(item) for item in value]
    return value


def _binary_tag_value_json_value(value: BinaryTagValue) -> JsonObject:
    return {
        "type": "binary",
        "byte_count": value.byte_count,
        "base64": b64encode(value.data).decode("ascii"),
        "media_type": value.media_type,
        "file_extension": value.file_extension,
    }


def _binary_output_json_value(value: bytes) -> JsonObject | None:
    if not value:
        return None
    return {
        "type": "binary",
        "byte_count": len(value),
        "base64": b64encode(value).decode("ascii"),
    }


def diagnostic_to_json_value(
    diagnostic: Diagnostic,
    *,
    include_evidence_ids: bool = False,
) -> JsonObject:
    value: JsonObject = {
        "code": diagnostic.code,
        "message": diagnostic.message,
    }
    if diagnostic.details is not None:
        value["details"] = (
            _json_value_with_evidence_ids(diagnostic.details)
            if include_evidence_ids
            else _json_value_without_evidence_ids(diagnostic.details)
        )
    return value


def _json_value_with_evidence_ids(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {key: _json_value_with_evidence_ids(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_value_with_evidence_ids(item) for item in value]
    return value


def _json_value_without_evidence_ids(value: JsonValue) -> JsonValue:
    if isinstance(value, dict):
        return {
            key: _json_value_without_evidence_ids(item)
            for key, item in value.items()
            if key != "evidence_ids"
        }
    if isinstance(value, list):
        return [_json_value_without_evidence_ids(item) for item in value]
    return value
