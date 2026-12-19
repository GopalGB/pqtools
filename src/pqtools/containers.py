"""Read (and, gated, write) Power Query M source inside the real files it
lives in: .xlsx, .pbix, .pbit (OPC zip archives) and .pbip/TMDL projects.

Container shape, verified against a real Power BI Desktop sample
(``.samples/real-powerbi-fuzzy-matching.pbix``, Microsoft's own published
sample - see ``tests/test_containers.py::test_read_sections_real_pbix_sample``,
skipped when the sample is not present):

- .xlsx / .pbix / .pbit are OPC zip archives. The Power Query payload is a
  zip member whose name contains "DataMashup" (a direct part named exactly
  ``DataMashup`` in .pbix/.pbit), or a ``customXml/item*.xml`` member
  wrapping a ``<DataMashup>`` element whose text is base64 of the blob (the
  .xlsx case).
- The blob is NOT a bare version+length+zip pair. It is a 4-byte
  little-endian version, followed by four length-prefixed segments in a
  fixed order: ``packageParts`` (a ZIP containing ``Config/Package.xml``,
  ``[Content_Types].xml`` and ``Formulas/Section1.m``), ``permissions``
  (BOM + XML), ``metadata`` (4 bytes then BOM + XML), and
  ``permissionBindings`` (opaque binary). The segment lengths must consume
  the blob exactly - a short read or trailing bytes means the format
  changed and this module refuses to guess.
- Only ``Formulas/Section1.m`` inside ``packageParts`` is ever interpreted.
  ``permissions``, ``metadata`` and ``permissionBindings`` are opaque and
  are never parsed - only ever carried through byte-for-byte.
"""

from __future__ import annotations

import base64
import binascii
import codecs
import difflib
import io
import json
import os
import re
import struct
import zipfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from . import core
from .core import FileSnapshot, MQueryError

# The ZIP containers THIS module opens. `.pbip` is deliberately absent: it is
# a directory-based project, not a zip, so the reader/writer below must not
# treat it as one. Callers asking the broader question "is this path a
# container rather than a bare .pq" want `is_container` instead.
_CONTAINER_SUFFIXES = (".xlsx", ".pbix", ".pbit")
# The largest single zip member read, decompressed. The container itself is
# capped by size on disk, but a few MiB of zeros can declare gigabytes; a
# review drove `pq list` to 3 GB of memory with a 1.5 MB .pbix. Generous,
# because a real workbook's sheet XML can be large; `zipfile` stops reading
# a member at its declared size, so checking that size is enough.
_MAX_MEMBER_BYTES = 256 * 1024 * 1024
# What a Power BI project is made of, as far as M goes: the `.pbip` that
# points at it, and each `.tmdl` file of its model.
_PROJECT_SUFFIXES = (".pbip", ".tmdl")
PROJECT_SUFFIXES = frozenset({*_CONTAINER_SUFFIXES, *_PROJECT_SUFFIXES})


def is_container(path: Path) -> bool:
    """True when `path` holds queries rather than being one.

    A `.pbip` project is a directory, hence the `is_dir()` arm.
    """
    return path.suffix.lower() in PROJECT_SUFFIXES or path.is_dir()


def is_project(path: Path) -> bool:
    """True for a Power BI project: its `.pbip`, its folder, or one `.tmdl`."""
    return path.suffix.lower() in _PROJECT_SUFFIXES or path.is_dir()


def member_expression(member_text: str) -> str:
    """Strip a :func:`split_shared` value down to its expression.

    `member_text` is always ``shared NAME = <expr>;`` (or without the
    trailing ``;`` in a malformed document) - a full section member, not a
    standalone expression `evaluate()` can parse on its own, since ``shared``
    is only valid inside a ``section``. Wrapping it in a throwaway section
    and re-parsing locates the exact token span of ``<expr>`` without ever
    guessing at raw text offsets - safe even if a quoted member name like
    ``#"a = b"`` contains an ``=`` character.

    It lives here, beside `split_shared`, because `split_shared` is what
    produces the strings it takes apart. It was briefly copied into two
    modules while they were built in parallel; two copies of a parser-driven
    span calculation is exactly the thing that drifts.
    """
    prefix = "section S; "
    wrapped = prefix + member_text
    try:
        parsed = core.parse(wrapped)
    except MQueryError as error:
        raise MQueryError(f"unable to isolate member expression: {error}") from error
    tokens = parsed["tokens"]
    equal_index = next(
        (index for index, token in enumerate(tokens) if token["kind"] == "Equal"),
        None,
    )
    if equal_index is None:
        raise MQueryError("unable to isolate member expression: no '=' found")
    start = int(tokens[equal_index]["end"])
    last = tokens[-1]
    end = int(last["start"]) if last["kind"] == "Semicolon" else int(last["end"])
    return wrapped[start:end].strip()


_SEGMENT_NAMES = ("packageParts", "permissions", "metadata", "permissionBindings")
_XML_DATAMASHUP = re.compile(
    r"<(?:[\w.\-]+:)?DataMashup\b[^>]*>(.*?)</(?:[\w.\-]+:)?DataMashup>",
    re.DOTALL,
)

# Real Excel writes customXml/item1.xml as UTF-16 LE with a BOM, so the
# DataMashup element never matched a bytes pattern built for ASCII/UTF-8 and
# every workbook Excel produced reported "no DataMashup part found". The XML
# is decoded before matching, and the byte offsets the write path splices at
# are recomputed in the same codec so the rebuilt member stays byte-identical
# outside the base64 span.
_BOMS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)


def _decode_xml(xml_bytes: bytes) -> tuple[str, str, int]:
    """``(text, codec, bom_length)`` for an XML part in any of its encodings."""
    for bom, codec in _BOMS:
        if xml_bytes.startswith(bom):
            return xml_bytes[len(bom) :].decode(codec), codec, len(bom)
    # No BOM. UTF-16 without one still shows as NUL-interleaved ASCII.
    if len(xml_bytes) >= 2 and xml_bytes[1] == 0 and xml_bytes[0] != 0:
        return xml_bytes.decode("utf-16-le"), "utf-16-le", 0
    return xml_bytes.decode("utf-8", "replace"), "utf-8", 0


_OPENERS = {"LeftParenthesis", "LeftBracket", "LeftBrace"}
_CLOSERS = {"RightParenthesis", "RightBracket", "RightBrace"}


class ContainerError(MQueryError):
    code = "M_CONTAINER_ERROR"


@dataclass(frozen=True)
class QuerySection:
    path: str
    source: str
    container: str
    kind: str


@dataclass(frozen=True)
class MashupBlob:
    """The four opaque-except-packageParts segments of a DataMashup blob."""

    version: int
    package_parts: bytes
    permissions: bytes
    metadata: bytes
    permission_bindings: bytes


@dataclass(frozen=True)
class _Located:
    outer_member: str
    shape: str  # "direct" (a literal DataMashup part) or "xml" (base64 in XML)
    blob: MashupBlob
    m_text: str
    xml_bytes: bytes | None  # the xml member's raw bytes, "xml" shape only
    match_start: int  # base64 BYTE span within xml_bytes, "xml" shape only
    match_end: int
    xml_codec: str = "utf-8"  # the codec that span is expressed in


def _parse_blob(blob: bytes, container_name: str) -> MashupBlob:
    if len(blob) < 4:
        raise ContainerError(f"{container_name}: malformed DataMashup blob header")
    (version,) = struct.unpack_from("<I", blob, 0)
    offset = 4
    segments: list[bytes] = []
    for _ in _SEGMENT_NAMES:
        if offset + 4 > len(blob):
            raise ContainerError(f"{container_name}: malformed DataMashup blob header")
        (length,) = struct.unpack_from("<I", blob, offset)
        offset += 4
        segment = blob[offset : offset + length]
        if len(segment) != length:
            raise ContainerError(
                f"{container_name}: DataMashup blob declared length exceeds payload"
            )
        segments.append(segment)
        offset += length
    if offset != len(blob):
        raise ContainerError(
            f"{container_name}: DataMashup blob has unexpected trailing bytes"
        )
    package_parts, permissions, metadata, permission_bindings = segments
    return MashupBlob(
        version, package_parts, permissions, metadata, permission_bindings
    )


def _pack_blob(blob: MashupBlob) -> bytes:
    parts = [struct.pack("<I", blob.version)]
    for segment in (
        blob.package_parts,
        blob.permissions,
        blob.metadata,
        blob.permission_bindings,
    ):
        parts.append(struct.pack("<I", len(segment)))
        parts.append(segment)
    return b"".join(parts)


class _MemberTooLarge(ContainerError):
    pass


def _read_member(
    archive: zipfile.ZipFile,
    member: str | zipfile.ZipInfo,
    container_name: str,
    limit: int | None = None,
) -> bytes:
    """`archive.read(member)`, refused if it declares more than `limit` bytes
    (`_MAX_MEMBER_BYTES` unless given)."""
    if limit is None:
        limit = _MAX_MEMBER_BYTES
    info = member if isinstance(member, zipfile.ZipInfo) else archive.getinfo(member)
    if info.file_size > limit:
        raise _MemberTooLarge(
            f"{container_name}: {info.filename} would decompress to "
            f"{info.file_size} bytes, over the {limit}-byte limit"
        )
    return archive.read(info)


def _section1_text(package_parts: bytes, container_name: str) -> str:
    try:
        inner = zipfile.ZipFile(io.BytesIO(package_parts))
    except zipfile.BadZipFile as error:
        raise ContainerError(
            f"{container_name}: DataMashup inner zip is unreadable"
        ) from error
    if "Formulas/Section1.m" not in inner.namelist():
        raise ContainerError(
            f"{container_name}: DataMashup inner zip has no Formulas/Section1.m"
        )
    raw = _read_member(inner, "Formulas/Section1.m", container_name, core.MAX_BYTES)
    try:
        return raw.decode("utf-8", "strict")
    except UnicodeDecodeError as error:
        raise ContainerError(
            f"{container_name}: Formulas/Section1.m is not valid UTF-8"
        ) from error


def _locate(data: bytes, container_name: str) -> _Located:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as error:
        raise ContainerError(f"{container_name}: not a zip archive") from error
    names = archive.namelist()

    direct_error: ContainerError | None = None
    for name in names:
        if "DataMashup" not in PurePosixPath(name).name:
            continue
        try:
            blob = _parse_blob(
                _read_member(archive, name, container_name), container_name
            )
            m_text = _section1_text(blob.package_parts, container_name)
        except ContainerError as error:
            direct_error = error
            continue
        return _Located(name, "direct", blob, m_text, None, 0, 0)

    xml_error: ContainerError | None = None
    for name in names:
        if not name.lower().endswith(".xml"):
            continue
        try:
            xml_bytes = _read_member(archive, name, container_name)
        except _MemberTooLarge:
            # Searched for an embedded DataMashup only; a part this large is
            # a sheet, not the small customXml item that holds one.
            continue
        try:
            xml_text, xml_codec, bom_length = _decode_xml(xml_bytes)
        except (UnicodeDecodeError, LookupError):
            continue
        match = _XML_DATAMASHUP.search(xml_text)
        if not match:
            continue
        byte_start = bom_length + len(xml_text[: match.start(1)].encode(xml_codec))
        byte_end = bom_length + len(xml_text[: match.end(1)].encode(xml_codec))
        try:
            raw_blob = base64.b64decode(match.group(1), validate=False)
        except binascii.Error:
            xml_error = ContainerError(
                f"{container_name}: DataMashup element is not valid base64"
            )
            continue
        try:
            blob = _parse_blob(raw_blob, container_name)
            m_text = _section1_text(blob.package_parts, container_name)
        except ContainerError as error:
            xml_error = error
            continue
        return _Located(
            name, "xml", blob, m_text, xml_bytes, byte_start, byte_end, xml_codec
        )

    if direct_error is not None:
        raise direct_error
    if xml_error is not None:
        raise xml_error
    raise ContainerError(f"{container_name}: no DataMashup part found")


def _copy_zip_info(info: zipfile.ZipInfo) -> zipfile.ZipInfo:
    copy = zipfile.ZipInfo(info.filename, date_time=info.date_time)
    copy.compress_type = info.compress_type
    copy.external_attr = info.external_attr
    copy.create_system = info.create_system
    copy.comment = info.comment
    copy.extra = info.extra
    return copy


def _replace_zip_member(
    archive: bytes, member: str, new_data: bytes, container_name: str
) -> bytes:
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            infos = source.infolist()
            contents = {
                info.filename: _read_member(source, info, container_name)
                for info in infos
            }
    except zipfile.BadZipFile as error:
        raise ContainerError(f"{container_name}: not a zip archive") from error
    if member not in contents:
        raise ContainerError(f"{container_name}: zip member not found: {member}")
    contents[member] = new_data
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as destination:
        for info in infos:
            destination.writestr(_copy_zip_info(info), contents[info.filename])
    return buffer.getvalue()


def read_sections(path: Path) -> list[QuerySection]:
    """Find every Power Query M section inside `path`.

    .xlsx/.pbix/.pbit are read as a single-member list (one DataMashup part
    per container). .pbip (or a bare directory laid out the same way) is
    walked for ``*.pq`` files and TMDL ``source = ``` blocks; a file that is
    ambiguous (more than one fenced M block) is skipped rather than guessed
    at - it contributes nothing to the result, it never raises.
    """
    suffix = path.suffix.lower()
    if suffix in _CONTAINER_SUFFIXES:
        snapshot = core._snapshot(path)
        located = _locate(snapshot.data, path.name)
        return [
            QuerySection(
                path="Formulas/Section1.m",
                source=located.m_text,
                container=str(path),
                kind=suffix[1:],
            )
        ]
    if is_project(path):
        return _read_pbip(path)
    raise ContainerError(f"{path.name}: unsupported container suffix {suffix!r}")


def _read_pbip(path: Path) -> list[QuerySection]:
    root = _project_root(path)
    sections: list[QuerySection] = []
    for relative, file, text in _pbip_files(root):
        if file.suffix.lower() == ".pq":
            sections.append(QuerySection(relative, text, str(file), "pbip"))
            continue
        found = _file_queries(file, text)
        for query in found:
            # One query in the file: the file is its address, as it always
            # was. Several: each needs its own, so the name is appended.
            where = relative if len(found) == 1 else f"{relative}#{query.name}"
            sections.append(QuerySection(where, query.source, str(file), "pbip"))
    return sections


def _project_root(path: Path) -> Path:
    """The folder `path` stands for - or `path` itself, for one `.tmdl` file.

    A `.pbip` is a pointer, not a folder: "The PBIP file contains a pointer
    to a report folder", and that report's `definition.pbir` "holds the
    reference to the semantic model" as `datasetReference.byPath.path`, "a
    relative path to the target semantic model folder"
    (learn.microsoft.com/en-us/power-bi/developer/projects/projects-overview
    and .../projects-report). "You can save multiple reports and semantic
    models to the same folder", so the folder the `.pbip` sits in is not the
    project: read whole, two models that each have a `Date` table are one
    project with a duplicate.

    Where the pointer cannot be followed - a `.pbip` that names no report,
    a report with no `definition.pbir` - the folder is what is left to read,
    which is what this did before it followed pointers at all.
    """
    if path.is_dir() or path.suffix.lower() == ".tmdl":
        return path
    return _pbip_model(path) or path.parent


def _model_root(path: Path) -> Path:
    """What one query of `path` may name: the model it belongs to.

    For a single `.tmdl` file that is the `definition` folder above it -
    "This folder contains a Tabular Model Definition Language (TMDL)
    Database object definition of the project model" (projects-dataset) -
    and the file alone when there is none.
    """
    if path.is_file() and path.suffix.lower() == ".tmdl":
        for parent in path.parents:
            if parent.name.lower() == "definition":
                return parent
        return path
    return _project_root(path)


def _anchored(path: Path) -> Path:
    """`path` from the filesystem root, without resolving links.

    `tables/Orders.tmdl`, typed from inside the `definition` folder, has no
    parent called `definition` to find until the working directory is put
    in front of it.
    """
    return path if path.is_absolute() else Path.cwd() / path


def _json_object(path: Path) -> dict[str, Any] | None:
    """`path` as a JSON object, or None if it is not one that can be read."""
    try:
        data = json.loads(core._snapshot(path).data.decode("utf-8-sig"))
    except (OSError, MQueryError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pbip_model(pbip: Path) -> Path | None:
    """The semantic model folder a `.pbip` leads to, if it leads to one.

    The key names (`artifacts`, `report`, `path`) are those of the pbip
    schema document the overview page links to; anything shaped otherwise
    is not followed.
    """
    project = _json_object(pbip) or {}
    artifacts = project.get("artifacts")
    for artifact in artifacts if isinstance(artifacts, list) else []:
        report = artifact.get("report") if isinstance(artifact, dict) else None
        target = report.get("path") if isinstance(report, dict) else None
        if not isinstance(target, str):
            continue
        report_folder = pbip.parent / target
        definition = _json_object(report_folder / "definition.pbir") or {}
        reference = definition.get("datasetReference")
        if not isinstance(reference, dict):
            continue
        by_path = reference.get("byPath")
        if isinstance(by_path, dict) and isinstance(by_path.get("path"), str):
            model = Path(os.path.normpath(report_folder / by_path["path"]))
            if model.is_dir():
                return model
        elif "byConnection" in reference:
            # "Specifies the connection to a semantic model in a Fabric
            # workspace" - there is no model on disk to read, and reading
            # whatever else is in the folder would answer for the wrong one.
            raise ContainerError(
                f"{pbip.name}: its report uses a semantic model in a Fabric "
                "workspace (datasetReference.byConnection in "
                f"{target}/definition.pbir), so no model is stored in this project"
            )
    return None


def _pbip_files(root: Path) -> list[tuple[str, Path, str]]:
    """Every readable query file under `root`: (relative, path, text).

    `.pq` files, `.tmdl` files and `model.bim`. Not the `TMDLScripts`
    folder: it "contains a file for each TMDL view script tab" - scripts a
    person saved, not the model (projects-dataset).
    """
    files: list[tuple[str, Path, str]] = []
    for file in [root] if root.is_file() else sorted(root.rglob("*")):
        if file.suffix.lower() not in (".pq", ".tmdl") and not _is_bim(file):
            continue
        try:
            relative = str(file.relative_to(root)) if file != root else file.name
        except ValueError:
            relative = str(file)
        if "tmdlscripts" in [part.lower() for part in Path(relative).parts[:-1]]:
            continue
        try:
            snapshot = core._snapshot(file)
            text = snapshot.data.decode("utf-8-sig", "strict")
        except (OSError, MQueryError, UnicodeDecodeError):
            continue
        files.append((relative, file, text))
    return files


def _is_bim(file: Path) -> bool:
    return file.name.lower() == "model.bim"


def _file_queries(file: Path, text: str) -> list[ModelQuery]:
    return bim_queries(text, file.name) if _is_bim(file) else tmdl_queries(text)


def _tmsl_text(value: Any) -> str | None:
    """A TMSL expression, which is "string" or "array of string" - one per line."""
    if isinstance(value, str):
        return value
    if isinstance(value, list) and all(isinstance(line, str) for line in value):
        return "\n".join(value)
    return None


def bim_queries(text: str, name: str = "model.bim") -> list[ModelQuery]:
    """Every M expression in a `model.bim`, the TMSL form of a project's model.

    "This file is only available if the Power BI project is saved using the
    TMSL format" (projects-dataset); TMSL is the Tabular Object Model as
    JSON. The two places M lives are the same two as in TMDL, named in the
    object model: a partition whose source type is M - PartitionSourceType
    "M: The partition uses an M expression to retrieve the data", held in
    MPartitionSource.Expression - and a NamedExpression whose kind is M,
    "The expression is based on the M dialect". TMSL spells enum values in
    lower case and an expression as a string or an array of strings
    (analysis-services/tmsl/partitions-object-tmsl). Anything shaped
    otherwise is not a query and is passed over.
    """
    try:
        database = json.loads(text)
    except ValueError as error:
        raise ContainerError(f"{name}: not valid JSON ({error})") from error
    model = database.get("model") if isinstance(database, dict) else None
    if not isinstance(model, dict):
        return []
    found: list[ModelQuery] = []
    for table in _dicts(model.get("tables")):
        for partition in _dicts(table.get("partitions")):
            source = partition.get("source")
            if not isinstance(source, dict) or source.get("type") != "m":
                continue
            expression = _tmsl_text(source.get("expression"))
            owner, own = table.get("name"), partition.get("name")
            if expression is None or not isinstance(owner, str):
                continue
            if isinstance(own, str):
                found.append(ModelQuery("partition", owner, own, expression))
    for item in _dicts(model.get("expressions")):
        expression = _tmsl_text(item.get("expression"))
        if item.get("kind") == "m" and isinstance(item.get("name"), str):
            if expression is not None:
                found.append(ModelQuery("expression", None, item["name"], expression))
    return found


def _dicts(value: Any) -> list[dict[str, Any]]:
    items = value if isinstance(value, list) else []
    return [item for item in items if isinstance(item, dict)]


# --------------------------------------------------------------------------
# TMDL
#
# A Power BI project stores its model as TMDL text. The M in it sits in two
# places: the `source` property of a table's `partition ... = m`, and the
# default property of a top-level `expression` (a parameter, a function, a
# query that is not loaded). Everything below follows
# learn.microsoft.com/en-us/analysis-services/tmdl/tmdl-overview, and the
# rule each function implements is quoted beside it.
#
# The reader this replaces looked for one shape only - `source =`, then a
# line holding three backticks - which is not a shape that page describes.
# It found nothing in a partition written the documented way, indented with
# no backticks at all, and it never looked at `expression` objects.
# --------------------------------------------------------------------------

_FENCE = "```"


@dataclass(frozen=True)
class ModelQuery:
    """One M expression found in a project's model (TMDL or model.bim)."""

    kind: str  # "partition" or "expression"
    table: str | None  # the table a partition belongs to
    name: str  # the partition's, or the expression's, own name
    source: str


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _tmdl_name(text: str) -> tuple[str, str]:
    """An object name at the start of `text`, and what follows it.

    "The TMDL object name must be enclosed in single quotes (') if it
    includes any of the following characters: Dot (.), Equals (=), Colon (:),
    Single Quote ('), Whitespace ( ). If an object name contains single
    quotes ('), use two single quotes to escape it."
    """
    text = text.lstrip()
    if not text.startswith("'"):
        end = 0
        while end < len(text) and not text[end].isspace() and text[end] != "=":
            end += 1
        return text[:end], text[end:]
    name: list[str] = []
    index = 1
    while index < len(text):
        if text[index] != "'":
            name.append(text[index])
            index += 1
        elif text[index + 1 : index + 2] == "'":
            name.append("'")
            index += 2
        else:
            return "".join(name), text[index + 1 :]
    raise ContainerError(f"TMDL: unterminated quoted name: {text}")


def _tmdl_expression(
    lines: list[str], at: int, after_equals: str, boundary: int
) -> tuple[str, int]:
    """The expression that starts on line `at`, and the line after it.

    `after_equals` is what follows the `=` on that line; `boundary` is the
    indentation a multi-line expression must sit at or beyond.

    Three forms, each from the page's "Expressions" section:

    - on the same line as the `=`;
    - on the following lines: "Multi-line expressions must be indented one
      level deeper to the parent object properties and the entire expression
      must be within that indentation level. All outer indentation
      whitespaces are stripped beyond the indented level of the parent
      object. Vertical whitespaces (blank lines without whitespaces) are
      allowed and are considered part of the expression. Trailing blank
      lines and whitespaces are removed.";
    - between backticks: "read verbatim including indentation, blank lines
      and whitespaces. The delimiter should be applied immediately following
      the equal sign (=) ... The end delimiter determines the expression
      left boundary".
    """
    after = after_equals.strip()
    if after == _FENCE:
        end = at + 1
        while end < len(lines) and lines[end].strip() != _FENCE:
            end += 1
        if end == len(lines):
            raise ContainerError("TMDL: an expression opened with ``` is not closed")
        left = _indent(lines[end])
        body = [_strip_indent(line, left) for line in lines[at + 1 : end]]
        return "\n".join(body), end + 1
    if after:
        return after, at + 1
    end = at + 1
    while end < len(lines) and (
        not lines[end].strip() or _indent(lines[end]) >= boundary
    ):
        end += 1
    body = [_strip_indent(line, boundary) for line in lines[at + 1 : end]]
    while body and not body[-1].strip():
        body.pop()
    if len(body) >= 2 and body[0].strip() == _FENCE and body[-1].strip() == _FENCE:
        # Backticks on a line of their own, under `source =`. Not a form the
        # page gives, but the one this reader accepted before it could read
        # anything else, so files written for it keep working.
        left = _indent(body[-1])
        body = [_strip_indent(line, left) for line in body[1:-1]]
    return "\n".join(body).rstrip(), end


def _strip_indent(line: str, width: int) -> str:
    """`line` without its first `width` characters, where those are indentation."""
    return line[min(width, _indent(line)) :]


def tmdl_queries(text: str) -> list[ModelQuery]:
    """Every M expression in one TMDL document, in the order written.

    Structure is by indentation - "TMDL uses strict whitespace indentation
    rules for denoting structure of the TOM hierarchy" - so a `table` or an
    `expression` is a declaration only at the left margin, and a `partition`
    only one level in from its table. A line of DAX or M that happens to
    begin with one of those words sits deeper, inside an expression, and is
    not read as one. One level is whatever this document's shallowest
    indented line uses; the page's default is a single tab.
    """
    lines = text.splitlines()
    depths = [_indent(line) for line in lines if line.strip() and _indent(line)]
    unit = min(depths) if depths else 1
    found: list[ModelQuery] = []
    table: str | None = None
    at = 0
    while at < len(lines):
        line = lines[at]
        stripped = line.strip()
        depth = _indent(line)
        keyword, _, rest = stripped.partition(" ")
        if stripped.endswith(_FENCE) and "=" in stripped and stripped != _FENCE:
            # Any fenced expression - a measure's DAX as much as a
            # partition's M - is opaque: "TMDL indentation rules aren't
            # applied" inside it, so nothing in it is a declaration.
            is_ours = keyword == "expression" and depth == 0
            if not is_ours:
                at += 1
                while at < len(lines) and lines[at].strip() != _FENCE:
                    at += 1
                at += 1
                continue
        if depth == 0 and stripped:
            table = None
        if depth == 0 and keyword == "table":
            table, _ = _tmdl_name(rest)
        elif depth == 0 and keyword == "expression":
            name, tail = _tmdl_name(rest)
            if tail.lstrip().startswith("="):
                # An object's own expression sits two levels in: one for its
                # properties, one more for "one level deeper".
                source, at = _tmdl_expression(lines, at, tail.lstrip()[1:], 2 * unit)
                found.append(ModelQuery("expression", None, name, source))
                continue
        elif depth == unit and keyword == "partition" and table is not None:
            name, tail = _tmdl_name(rest)
            if tail.replace(" ", "").replace("\t", "") == "=m":
                at = _tmdl_partition(lines, at, depth, unit, table, name, found)
                continue
        at += 1
    return found


def _tmdl_partition(
    lines: list[str],
    at: int,
    depth: int,
    unit: int,
    table: str,
    name: str,
    found: list[ModelQuery],
) -> int:
    """Read the `source` of the M partition declared on line `at`."""
    at += 1
    while at < len(lines):
        line = lines[at]
        stripped = line.strip()
        if stripped and _indent(line) <= depth:
            break
        key, equals, value = stripped.partition("=")
        if _indent(line) == depth + unit and equals and key.strip() == "source":
            source, at = _tmdl_expression(lines, at, value, depth + 2 * unit)
            found.append(ModelQuery("partition", table, name, source))
            continue
        at += 1
    return at


def _m_identifier(name: str) -> str:
    """`name` as an M quoted identifier, whatever characters it holds."""
    return '#"' + name.replace("#(", "#(#)(").replace('"', '""') + '"'


def _named_queries(path: Path) -> list[tuple[str, str, Path]]:
    """(name, source, file) for every query of the model `path` belongs to.

    A named `expression` keeps its name. A table's M partition is the query
    Power BI Desktop shows under the TABLE's name - that is the name other
    queries use for it - so a table with one M partition is listed by the
    table's name. A table with several has no single query, and each
    partition is listed by its own name.

    Two queries that would get the same name are refused rather than one
    silently standing for both.
    """
    path = _anchored(path)
    root = _model_root(path)
    expressions: list[tuple[str, str, Path]] = []
    partitions: dict[str, list[tuple[ModelQuery, Path]]] = {}
    for _, file, text in _pbip_files(root):
        if file.suffix.lower() == ".pq":
            continue
        for query in _file_queries(file, text):
            if query.table is None:
                expressions.append((query.name, query.source, file))
            else:
                partitions.setdefault(query.table, []).append((query, file))
    named = list(expressions)
    for table, found in partitions.items():
        for query, file in found:
            label = table if len(found) == 1 else query.name
            named.append((label, query.source, file))
    seen: dict[str, Path] = {}
    for name, _, file in named:
        if name in seen:
            first, second = (_relative(found, root) for found in (seen[name], file))
            raise ContainerError(
                f"{path}: two queries are named {name!r} ({first} and {second}). "
                "If this folder holds more than one project, give the .pbip "
                "or the model folder of the one you mean"
            )
        seen[name] = file
    return named


def _relative(file: Path, root: Path) -> str:
    return str(file.relative_to(root)) if file.is_relative_to(root) else str(file)


def pbip_queries(path: Path) -> dict[str, str]:
    """The queries of the model `path` belongs to, by name; see `_named_queries`."""
    return {name: source for name, source, _ in _named_queries(path)}


def named_sections(path: Path, whole_model: bool = False) -> list[QuerySection]:
    """`read_sections`, for the verbs that work by query name.

    The same list for a .pbix or an .xlsx. For a project the model's queries
    come back as ONE section document, each a `shared` member under the name
    `_named_queries` gives it - so `list`, `show` and `--member` treat a
    project exactly as they treat the Section1.m inside a .pbix, and one
    query can use another.

    A single `.tmdl` file names the queries written in that file. Running
    one of them needs the rest of the model in scope, which is what
    `whole_model` asks for.
    """
    if not is_project(path):
        return read_sections(path)
    shown, path = path, _anchored(path)
    one_file = path.is_file() and path.suffix.lower() == ".tmdl"
    loose = [
        QuerySection(relative, text, str(file), "pbip")
        for relative, file, text in _pbip_files(_project_root(path))
        if file.suffix.lower() == ".pq"
    ]
    queries = {
        name: source
        for name, source, file in _named_queries(path)
        if whole_model or not one_file or file == path
    }
    if not queries:
        return loose
    # The `;` on a line of its own: an expression may end in a `//` comment.
    members = "".join(
        f"shared {_m_identifier(name)} =\n{source}\n;\n\n"
        for name, source in queries.items()
    )
    document = "section Section1;\n\n" + members
    label = path.name if one_file else "definition"
    return [QuerySection(label, document, str(shown), "pbip"), *loose]


@dataclass(frozen=True, init=False)
class ParsedSection:
    """A section document and the parse OF THAT document, bound together.

    Built one way only: from a source, which is parsed here. There is no
    second argument, so a parse of some OTHER document cannot be paired with
    this source - handed one, the token-offset slices in `members()` returned
    text the document does not contain. `dataclasses.replace()` is
    unavailable by the same design; a different source is a different object.

    Rounds 34-36 arrived at this in three steps, two of them wrong; the record
    is in `.planning/AUDIT-2026-09-05-CLOSEOUT.md` rather than here.
    """

    source: str
    parsed: dict[str, Any]

    def __init__(self, section_source: str) -> None:
        """Parse `section_source`. Raises whatever `core.parse` raises."""
        object.__setattr__(self, "source", section_source)
        object.__setattr__(self, "parsed", core.parse(section_source))

    def members(self) -> dict[str, str]:
        """Split into ``shared Name = ...;`` members.

        Uses the pinned parser, not a regex, so nested braces, parens, strings
        and comments never confuse the split: walks the token stream for
        ``shared`` followed by an identifier, then slices by token offsets out
        to the matching top-level semicolon.
        """
        tokens: list[dict[str, Any]] = self.parsed["tokens"]
        # `core._bridge` strips a leading BOM before the parser sees the text,
        # so every token offset is relative to the BOM-less source. Slicing
        # the original with them shifted each member one character: on a
        # Power Query SDK connector (every one of which starts with a BOM)
        # `pq list` named members that `pq show/eval --member` then could
        # not parse.
        text = self.source.removeprefix("﻿")
        members: dict[str, str] = {}
        depth = 0
        for index, token in enumerate(tokens):
            kind = token["kind"]
            if kind in _OPENERS:
                depth += 1
            elif kind in _CLOSERS:
                depth -= 1
            elif (
                depth == 0
                and kind == "KeywordShared"
                and index + 1 < len(tokens)
                and tokens[index + 1]["kind"] == "Identifier"
            ):
                start = int(token["start"])
                end = _member_end(tokens, index)
                name = core.unquote_identifier(str(tokens[index + 1]["text"]))
                members[name] = text[start:end]
        return members


def split_shared(section_source: str, container: str = "<string>") -> dict[str, str]:
    """Split a section document into its ``shared Name = ...;`` members."""
    try:
        return ParsedSection(section_source).members()
    except MQueryError as error:
        raise ContainerError(f"{container}: {error.message}") from error


class Members(Mapping[str, str]):
    """The queries one query can name - itself included - as M expressions.

    Built from :func:`split_shared` statements and handed to
    ``evaluate(members=...)``. Each ``shared Name = <expr>;`` is cut down to
    its expression only when that name is first asked for: the cut is a
    parse, and most queries in a report are never named by the one being run.
    """

    def __init__(self, statements: dict[str, str]) -> None:
        self._statements = statements
        self._expressions: dict[str, str] = {}

    def __getitem__(self, name: str) -> str:
        if name not in self._expressions:
            self._expressions[name] = member_expression(self._statements[name])
        return self._expressions[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._statements)

    def __len__(self) -> int:
        return len(self._statements)


def members_in_scope(sections: list[dict[str, str]], member: str) -> Members:
    """What `member` may name: its own section, then other sections.

    `sections` holds each section's :func:`split_shared` result. The rules
    are the specification's (m-spec-sections): a member names the others of
    its own section directly, and a shared member of another section by its
    bare name "so long as no member of the same name is declared in the
    referring section and no other section has a like-named shared member".
    A name shared by two other sections is kept, as the error the
    specification says reading it raises.
    """
    own = next((found for found in sections if member in found), {})
    visible = dict(own)
    elsewhere: dict[str, list[str]] = {}
    for found in sections:
        if found is own:
            continue
        for name, text in found.items():
            elsewhere.setdefault(name, []).append(text)
    result = Members(visible)
    for name, texts in elsewhere.items():
        if name in own:
            continue
        visible[name] = texts[0]
        if len(texts) > 1:
            quoted = name.replace('"', '""')
            result._expressions[name] = (
                f'error "shared member {quoted} has multiple definitions"'
            )
    return result


def _member_end(tokens: list[dict[str, Any]], shared_index: int) -> int:
    depth = 0
    for token in tokens[shared_index:]:
        kind = token["kind"]
        if kind in _OPENERS:
            depth += 1
        elif kind in _CLOSERS:
            depth -= 1
        elif kind == "Semicolon" and depth == 0:
            return int(token["end"])
    return int(tokens[-1]["end"])


def _rebuild(
    original: bytes, located: _Located, new_source: str, container_name: str
) -> bytes:
    try:
        new_m_bytes = new_source.encode("utf-8", "strict")
    except UnicodeEncodeError as error:
        raise ContainerError(
            f"{container_name}: replacement source must be valid UTF-8"
        ) from error
    if len(new_m_bytes) > core.MAX_BYTES:
        raise ContainerError(f"{container_name}: replacement source exceeds 10 MiB")
    new_package_parts = _replace_zip_member(
        located.blob.package_parts, "Formulas/Section1.m", new_m_bytes, container_name
    )
    new_blob = MashupBlob(
        located.blob.version,
        new_package_parts,
        located.blob.permissions,
        located.blob.metadata,
        located.blob.permission_bindings,
    )
    new_blob_bytes = _pack_blob(new_blob)
    if located.shape == "direct":
        new_outer_bytes = new_blob_bytes
    else:
        assert located.xml_bytes is not None
        encoded = base64.b64encode(new_blob_bytes).decode("ascii")
        new_outer_bytes = (
            located.xml_bytes[: located.match_start]
            + encoded.encode(located.xml_codec)
            + located.xml_bytes[located.match_end :]
        )
    return _replace_zip_member(
        original, located.outer_member, new_outer_bytes, container_name
    )


def _verify_rebuild(
    original: bytes, rebuilt: bytes, new_source: str, container_name: str
) -> None:
    """Re-read `rebuilt` from scratch and assert it changed nothing except
    the M source. Raises ContainerError on any mismatch; never trusts the
    rebuild that produced `rebuilt` to have gotten it right."""
    try:
        before_outer = zipfile.ZipFile(io.BytesIO(original))
        after_outer = zipfile.ZipFile(io.BytesIO(rebuilt))
    except zipfile.BadZipFile as error:
        raise ContainerError(
            f"{container_name}: rebuilt container is not a readable zip archive"
        ) from error
    before_names = before_outer.namelist()
    if before_names != after_outer.namelist():
        raise ContainerError(
            f"{container_name}: rebuilt container's member list changed"
        )
    located_before = _locate(original, container_name)
    for name in before_names:
        if name == located_before.outer_member:
            continue
        if before_outer.read(name) != after_outer.read(name):
            raise ContainerError(
                f"{container_name}: rebuilt container changed "
                f"an unrelated member: {name}"
            )
    located_after = _locate(rebuilt, container_name)
    if located_after.blob.version != located_before.blob.version:
        raise ContainerError(
            f"{container_name}: rebuilt blob changed its version field"
        )
    if located_after.blob.permissions != located_before.blob.permissions:
        raise ContainerError(
            f"{container_name}: rebuilt blob changed its permissions segment"
        )
    if located_after.blob.metadata != located_before.blob.metadata:
        raise ContainerError(
            f"{container_name}: rebuilt blob changed its metadata segment"
        )
    if (
        located_after.blob.permission_bindings
        != located_before.blob.permission_bindings
    ):
        raise ContainerError(
            f"{container_name}: rebuilt blob changed its permissionBindings segment"
        )
    before_inner = zipfile.ZipFile(io.BytesIO(located_before.blob.package_parts))
    after_inner = zipfile.ZipFile(io.BytesIO(located_after.blob.package_parts))
    before_inner_names = before_inner.namelist()
    if before_inner_names != after_inner.namelist():
        raise ContainerError(
            f"{container_name}: rebuilt package parts member list changed"
        )
    for name in before_inner_names:
        if name == "Formulas/Section1.m":
            continue
        if before_inner.read(name) != after_inner.read(name):
            raise ContainerError(
                f"{container_name}: rebuilt package parts changed "
                f"an unrelated member: {name}"
            )
    if located_after.m_text != new_source:
        raise ContainerError(
            f"{container_name}: rebuilt container's M source does not read back exactly"
        )
    try:
        core.parse(located_after.m_text)
    except MQueryError as error:
        raise ContainerError(
            f"{container_name}: rebuilt container's M source does not parse"
        ) from error


def write_sections(path: Path, new_source: str, *, write: bool = False) -> str:
    """Replace the M source inside a container's single DataMashup part.

    SAFETY: builds the new container bytes with only the Section1.m member
    changed - every other byte of every other zip member, and every other
    DataMashup blob segment (permissions/metadata/permissionBindings), is
    carried through unmodified - then re-reads its own output from scratch
    and verifies the member list, every unrelated member's bytes, the three
    opaque blob segments, that the new M reads back exactly, and that it
    still parses. Any failed assertion raises ContainerError and writes
    nothing. With ``write=False`` (the default) this only returns a unified
    diff of the M and touches no file. With ``write=True`` it goes through
    `core._atomic_write` - the same lock, concurrent-change re-check, and
    fsync'd atomic replace that `core.update_file` uses - so there is no
    second, less-tested write path for containers.

    VALIDATION: exercised against synthesized fixtures, a real Power BI
    Desktop .pbix, and real Excel-authored .xlsx workbooks. On the Excel
    workbooks the rebuilt file was checked four ways: every zip member's CRC
    intact, every member except ``customXml/item1.xml`` byte-identical, the
    edited M reading back through this module, and **openpyxl - an
    independent xlsx parser - opening the result to the same sheets and cell
    values as the original**. That last check is the point: it is not this
    module agreeing with itself.

    Residual risk, stated plainly: Excel itself has not opened a rewritten
    workbook, because Excel is not installed where this was validated. The
    checks above are the strongest available substitute, not a replacement.
    ``--write`` therefore keeps a ``.bak`` beside the file it edits.
    """
    suffix = path.suffix.lower()
    if suffix not in _CONTAINER_SUFFIXES:
        raise ContainerError(
            f"{path.name}: write is only supported for .xlsx, .pbix, .pbit containers"
        )

    def build(snapshot: FileSnapshot) -> tuple[str, bytes | None]:
        located = _locate(snapshot.data, path.name)
        diff = "".join(
            difflib.unified_diff(
                located.m_text.splitlines(True),
                new_source.splitlines(True),
                fromfile=f"{path}!{located.outer_member}!Formulas/Section1.m",
                tofile=f"{path}!{located.outer_member}!Formulas/Section1.m",
            )
        )
        if new_source == located.m_text:
            return diff, None
        try:
            core.parse(new_source)
        except MQueryError as error:
            raise ContainerError(
                f"{path.name}: replacement source does not parse: {error.message}"
            ) from error
        rebuilt = _rebuild(snapshot.data, located, new_source, path.name)
        _verify_rebuild(snapshot.data, rebuilt, new_source, path.name)
        return diff, rebuilt

    if not write:
        snapshot = core._snapshot(path)
        diff, _unused = build(snapshot)
        return diff
    return core._atomic_write(path, build)
