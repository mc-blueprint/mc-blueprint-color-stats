"""正本スキーマ準拠の配色パックv1・DATA_LICENSE生成と検証器。"""

from colorstats.pack.builder import (
    DEFAULT_MIN_N_EFF,
    DEFAULT_MIN_SUBJECTS,
    DEFAULT_PACK_VERSION,
    DEFAULT_REPOSITORY,
    FORMAT_VERSION,
    PackBuildResult,
    build_colorpack,
    render_pack_support_report_markdown,
)
from colorstats.pack.license_doc import generate_data_license
from colorstats.pack.validate import (
    ALLOWED_SOURCE_LICENSES,
    validate_colorpack_json,
    validate_colorpack_payload,
    validate_public_document_text,
    validate_snapshot_for_pack,
)

__all__ = [
    "ALLOWED_SOURCE_LICENSES",
    "DEFAULT_MIN_N_EFF",
    "DEFAULT_MIN_SUBJECTS",
    "DEFAULT_PACK_VERSION",
    "DEFAULT_REPOSITORY",
    "FORMAT_VERSION",
    "PackBuildResult",
    "build_colorpack",
    "generate_data_license",
    "render_pack_support_report_markdown",
    "validate_colorpack_json",
    "validate_colorpack_payload",
    "validate_public_document_text",
    "validate_snapshot_for_pack",
]
