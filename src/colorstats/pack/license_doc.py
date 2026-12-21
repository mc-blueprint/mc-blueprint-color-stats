"""配色パックv1用の決定的な DATA_LICENSE 生成器。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

MIT_LICENSE_TEXT = """MIT License

Copyright (c) 2026 mc-blueprint contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE."""


def generate_data_license(pack: Mapping[str, Any]) -> str:
    """配色パックv1から決定的な DATA_LICENSE テキスト（LF改行）を生成する。

    生成された非表現的配色統計（colorpack.json）に対する MIT ライセンス本文、
    元データセット注釈および元画像が MIT ではない旨の明確な区分表示、
    ならびに帰属通知を含む。
    """
    prov = pack["provenance"]
    licenses = prov.get("licenses") or {}
    attributions = prov.get("attributions") or []
    snapshot = prov["snapshot"]
    generator = prov["generator"]

    dataset_attrs = [a for a in attributions if str(a["license"]) == "cc-by-4.0"]
    image_attrs = [a for a in attributions if str(a["license"]) != "cc-by-4.0"]

    lines: list[str] = [
        "DATA_LICENSE for mc-blueprint Color Pack",
        "========================================",
        "",
        f"Pack Version: {pack['packVersion']}",
        f"Taxonomy Version: {pack['taxonomyVersion']}",
        f"Vocabulary Version: {pack['vocabularyVersion']}",
        f"Snapshot ID: {snapshot['id']}",
        f"Generator Repository: {generator['repository']}",
        f"Generator Commit: {generator['commit']}",
        "",
        "1. License for Generated Color Statistics (colorpack.json): MIT",
        "---------------------------------------------------------------",
        "The generated non-expressive statistical distributions in colorpack.json",
        "(aggregated OKLab quantiles, material probability distributions, and",
        "co-occurrence color delta statistics) are released under the MIT License.",
        "No original photographs, image crops, textures, or segmentation masks are",
        "included in this distribution.",
        "",
        MIT_LICENSE_TEXT,
        "",
        "2. Scope Boundary: Upstream Datasets and Source Images Are NOT MIT",
        "------------------------------------------------------------------",
        "The MIT License above applies ONLY to the generated statistical pack",
        "(colorpack.json). Upstream dataset annotations and original source images",
        "used to compute these statistics are NOT licensed under the MIT License.",
        "",
        "- Upstream Dataset Annotations (COCO / COCO-Stuff / Open Images V7):",
        "  Licensed under Creative Commons Attribution 4.0 International (CC BY 4.0).",
        "  https://creativecommons.org/licenses/by/4.0/",
        "- Original Source Images:",
        "  Remain under their respective upstream licenses (such as CC BY 2.0 or",
        "  Public Domain Mark / PDM), and are NOT redistributed in this pack.",
        "",
        "Source Image License Counts (eligible deduplicated inputs):",
    ]
    image_licenses = {k: v for k, v in sorted(licenses.items()) if int(v) > 0}
    if image_licenses:
        for lic_key, count in image_licenses.items():
            lines.append(f"  - {lic_key}: {count}")
    else:
        lines.append("  - (none)")

    lines.extend(
        [
            "",
            "3. Attributions and Third-Party Notices",
            "---------------------------------------",
            "",
            "3.1 Dataset Annotation Attributions (CC BY 4.0):",
        ]
    )
    if dataset_attrs:
        for attr in dataset_attrs:
            lines.append(
                f"  - {attr['source']} | Author: {attr['author']} "
                f"| License: {attr['license']} | URL: {attr['url']}"
            )
    else:
        lines.append("  - (none)")

    lines.extend(
        [
            "",
            f"3.2 Individual Source Image Attributions ({len(image_attrs)} entries):",
        ]
    )
    if image_attrs:
        for attr in image_attrs:
            lines.append(
                f"  - {attr['source']} | Author: {attr['author']} "
                f"| License: {attr['license']} | URL: {attr['url']}"
            )
    else:
        lines.append("  - (none)")

    lines.append("")
    return "\n".join(lines)
