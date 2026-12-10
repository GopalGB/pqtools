"""Local-file connectors: ``File.Contents``, ``Csv.Document``, ``Text.FromBinary``.

These used to be refused wholesale alongside ``Sql.Database`` and
``Web.Contents``, on the reasoning that connectors belong to Microsoft's
Mashup Engine. That reasoning was too broad. Reading a CSV off local disk is
not proprietary - it is reading a CSV - and ``Csv.Document(File.Contents(...))``
is the single most common ``Source`` step in real Power Query. Refusing it
forced every user through ``--bind`` for the one case that needs no help.

The boundary that remains is the honest one, and it is about *capability*,
not about the word "connector":

- **Implemented** - sources whose semantics are fully specified by a public
  format and need nothing but the local filesystem.
- **Still refused** - ``Sql.Database``, ``Web.Contents``, ``SharePoint.*``,
  ``Odbc.*`` and friends. These need credentials, a network identity,
  driver-specific type mapping, or query folding into a remote engine. An
  approximation there is not a convenience, it is a wrong answer wearing the
  right shape.

Owned by exactly one implementer; register new names in this module's own
``BUILTINS`` dict (see ``builtins/__init__.py``).
"""

from __future__ import annotations

import base64
import binascii
import gzip
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._shared import (
    _CSV_QUOTE_ALWAYS,
    _EXTRA_IGNORE,
    _QUOTE_NONE,
    EvalError,
    UnsupportedError,
    _arity,
    _null_propagates,
    _require_int,
    _require_list,
    _require_str,
    _type_name,
)

if TYPE_CHECKING:
    from ..evaluate import _Ctx
else:  # pragma: no cover - runtime alias only
    _Ctx = Any


# Power Query identifies encodings by Windows code page (TextEncoding.Type).
# Only codecs Python ships are listed; an unlisted page raises rather than
# silently decoding as something else, because a wrong codec produces
# plausible-looking mojibake instead of an error.
_CODE_PAGES: dict[int, str] = {
    1200: "utf-16-le",
    1201: "utf-16-be",
    1252: "cp1252",
    10000: "mac-roman",
    20127: "ascii",
    28591: "latin-1",
    65000: "utf-7",
    65001: "utf-8",
}

_DEFAULT_ENCODING = 65001


def _decode(data: bytes, code_page: int | None) -> str:
    page = _DEFAULT_ENCODING if code_page is None else code_page
    codec = _CODE_PAGES.get(page)
    if codec is None:
        raise UnsupportedError(
            f"text encoding code page {page} (known: "
            + ", ".join(str(k) for k in sorted(_CODE_PAGES))
            + ")"
        )
    try:
        text = data.decode(codec)
    except UnicodeDecodeError as error:
        raise EvalError(f"cannot decode input as code page {page}: {error}") from error
    # A UTF-8 BOM survives decoding as U+FEFF and would otherwise become part
    # of the first column's name, which is a classic silent header corruption.
    return text.lstrip("\ufeff") if text.startswith("\ufeff") else text


def _as_text(value: Any, what: str, code_page: int | None) -> str:
    if isinstance(value, bytes):
        return _decode(value, code_page)
    if isinstance(value, str):
        return value
    raise EvalError(f"{what}: expected binary or text, got {_type_name(value)}")


def _file_contents(args: list[Any], ctx: _Ctx) -> Any:
    _arity("File.Contents", args, 1, 2)
    raw = _require_str(args[0])
    path = Path(raw).expanduser()
    # `getattr`: a context built by hand may carry no policy, and local
    # reads were unrestricted before `file_roots` existed.
    if (policy := getattr(ctx, "io", None)) is not None:
        path = policy.anchor(path)
        policy.check_file(path, what="File.Contents")
    if not path.exists():
        # Real queries carry the authoring machine's absolute path
        # (C:\Users\...), which will not exist anywhere else. Naming --bind
        # here turns a dead end into the next step.
        raise EvalError(
            f"File.Contents: no such file: {raw} - if this path came from the "
            "machine that authored the query, bind the step's result instead: "
            "--bind Source=<local file>"
        )
    if path.is_dir():
        raise EvalError(f"File.Contents: not a file: {raw}")
    if policy is not None:
        # One open, checked against the roots for what it actually opened.
        return policy.read_file(path, what="File.Contents")
    return path.read_bytes()


def _text_from_binary(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Text.FromBinary", args, 1, 2)
    if _null_propagates(args):
        return None
    code_page = None if len(args) < 2 or args[1] is None else _require_int(args[1])
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Text.FromBinary: expected binary, got {_type_name(value)}")
    return _decode(value, code_page)


def _split_delimited(
    text: str, delimiter: str, *, quoted_newlines: bool, quote_always: bool
) -> list[list[str]]:
    """Split CSV text into rows of raw fields.

    Hand-rolled rather than delegating to :mod:`csv`, which cannot express two
    things Power Query's options do: a multi-character delimiter, and
    ``QuoteStyle.None`` (a newline ends the row even inside an open quote).
    """
    rows: list[list[str]] = []
    row: list[str] = []
    field: list[str] = []
    in_quotes = False
    at_field_start = True
    width = len(delimiter)
    i = 0
    size = len(text)
    while i < size:
        char = text[i]
        if in_quotes:
            if char == '"':
                if i + 1 < size and text[i + 1] == '"':
                    field.append('"')
                    i += 2
                    continue
                in_quotes = False
                i += 1
                continue
            if char in "\r\n" and not quoted_newlines:
                in_quotes = False  # QuoteStyle.None - fall through to row end
            else:
                field.append(char)
                i += 1
                continue
        if char == '"' and (quote_always or at_field_start):
            in_quotes = True
            at_field_start = False
            i += 1
            continue
        if width and text.startswith(delimiter, i):
            row.append("".join(field))
            field = []
            i += width
            at_field_start = True
            continue
        if char in "\r\n":
            if char == "\r" and i + 1 < size and text[i + 1] == "\n":
                i += 1
            row.append("".join(field))
            field = []
            rows.append(row)
            row = []
            i += 1
            at_field_start = True
            continue
        field.append(char)
        at_field_start = False
        i += 1
    row.append("".join(field))
    rows.append(row)
    # A file ending in a newline yields one trailing empty field, which is the
    # line terminator rather than a row of data.
    if len(rows) > 1 and rows[-1] == [""]:
        rows.pop()
    return rows


def _split_whitespace(text: str) -> list[list[str]]:
    # Delimiter "" means "split rows by consecutive whitespace" per the docs.
    rows = []
    for line in text.splitlines():
        fields = line.split()
        if fields:
            rows.append(fields)
    return rows or [[]]


def _resolve_delimiter(value: Any) -> str:
    if value is None:
        return ","
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # "a list of characters" - any one of them separates fields. Only a
        # single distinct character is supported; more would need a real
        # alternation and guessing which wins is how columns silently shift.
        chars = {_require_str(item) for item in value}
        if len(chars) == 1:
            return chars.pop()
        raise UnsupportedError("Csv.Document: a delimiter list of several characters")
    raise EvalError(f"Csv.Document: bad delimiter of type {_type_name(value)}")


def _column_names(columns: Any, found_width: int) -> list[str]:
    if columns is None:
        return [f"Column{i + 1}" for i in range(found_width)]
    if isinstance(columns, bool):
        raise EvalError("Csv.Document: bad Columns value of type logical")
    if isinstance(columns, int):
        if columns < 0:
            raise EvalError(
                f"Csv.Document: Columns must not be negative, got {columns}"
            )
        return [f"Column{i + 1}" for i in range(columns)]
    if isinstance(columns, list):
        return [_require_str(name) for name in columns]
    from ._type import _MType

    if isinstance(columns, _MType):
        names = getattr(columns, "field_names", None)
        if names:
            return list(names)
        raise UnsupportedError("Csv.Document: Columns as a type without named fields")
    raise EvalError(f"Csv.Document: bad Columns value of type {_type_name(columns)}")


def _csv_document(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Csv.Document", args, 1, 5)
    columns: Any = args[1] if len(args) > 1 else None
    delimiter_arg: Any = args[2] if len(args) > 2 else None
    extra_values: Any = args[3] if len(args) > 3 else None
    encoding: Any = args[4] if len(args) > 4 else None
    quoted_newlines = True
    quote_always = False

    if isinstance(columns, dict):
        # Options-record form. The docs require the positional delimiter,
        # extraValues and encoding to be null when a record is used, so a call
        # that sets both is contradictory and is rejected rather than resolved
        # by a precedence rule the user cannot see.
        if (
            delimiter_arg is not None
            or extra_values is not None
            or encoding is not None
        ):
            raise EvalError(
                "Csv.Document: an options record cannot be combined with the "
                "positional delimiter/extraValues/encoding arguments"
            )
        options = columns
        columns = options.get("Columns")
        delimiter_arg = options.get("Delimiter")
        extra_values = options.get("ExtraValues")
        encoding = options.get("Encoding")
        quote_style = options.get("QuoteStyle")
        if quote_style == _QUOTE_NONE:
            quoted_newlines = False
        csv_style = options.get("CsvStyle")
        if csv_style == _CSV_QUOTE_ALWAYS:
            quote_always = True

    code_page = None if encoding is None else _require_int(encoding)
    text = _as_text(args[0], "Csv.Document", code_page)
    delimiter = _resolve_delimiter(delimiter_arg)

    raw_rows = (
        _split_whitespace(text)
        if delimiter == ""
        else _split_delimited(
            text,
            delimiter,
            quoted_newlines=quoted_newlines,
            quote_always=quote_always,
        )
    )
    if raw_rows == [[""]]:
        raw_rows = []

    names = _column_names(columns, len(raw_rows[0]) if raw_rows else 0)
    width = len(names)
    ignore_extra = extra_values == _EXTRA_IGNORE

    table: list[dict[str, Any]] = []
    for index, fields in enumerate(raw_rows):
        if len(fields) > width and not ignore_extra:
            raise EvalError(
                f"Csv.Document: row {index + 1} has {len(fields)} values but "
                f"{width} column(s); pass ExtraValues.Ignore to drop the extras"
            )
        # Short rows pad with null. The docs' own prose says the additional
        # columns "will be null"; Example 3 on the same page shows "" instead.
        # The normative sentence wins, and null is what the rest of this
        # evaluator uses for absent data.
        # length here (a short row is padded on the next line, an over-long
        # one was either rejected above or is being dropped by
        # ExtraValues.Ignore), so strict=True would turn normal input into a
        # crash.
        row: dict[str, Any] = dict(zip(names, fields, strict=False))
        for name in names[len(fields) :]:
            row[name] = None
        table.append(row)
    return table


# Binary.* and Compression.* exist here because of one very common shape: the
# "Enter Data" table Power BI writes inline, which looks like
#
#   Table.FromRows(Json.Document(Binary.Decompress(
#       Binary.FromText("i45WMlTS...", BinaryEncoding.Base64),
#       Compression.Deflate)))
#
# Without these, a large share of real .pbix queries stop on the very first
# step. Compression.Deflate was verified to be *raw* deflate (negative wbits,
# no zlib header) by decompressing the payload out of a real Power BI file and
# getting well-formed JSON back - not inferred from the name.


def _binary_from_text(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.FromText", args, 1, 2)
    if _null_propagates(args):
        return None
    text = _require_str(args[0])
    encoding = args[1] if len(args) == 2 else "BinaryEncoding.Base64"
    if encoding is None:
        encoding = "BinaryEncoding.Base64"
    try:
        if encoding == "BinaryEncoding.Base64":
            return base64.b64decode(text, validate=True)
        if encoding == "BinaryEncoding.Hex":
            return bytes.fromhex(text)
    except (binascii.Error, ValueError) as error:
        raise EvalError(f"Binary.FromText: {error}") from error
    raise UnsupportedError(
        f"Binary.FromText encoding {encoding!r} (known: BinaryEncoding.Base64, "
        "BinaryEncoding.Hex)"
    )


def _binary_to_text(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.ToText", args, 1, 2)
    if _null_propagates(args):
        return None
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.ToText: expected binary, got {_type_name(value)}")
    encoding = args[1] if len(args) == 2 else "BinaryEncoding.Base64"
    if encoding is None:
        encoding = "BinaryEncoding.Base64"
    if encoding == "BinaryEncoding.Base64":
        return base64.b64encode(value).decode("ascii")
    if encoding == "BinaryEncoding.Hex":
        # Lowercase. Both documented examples that print a hex string
        # (Text.ToBinary and Text.FromBinary, the BOM round-trip) show
        # "fffe5400...", and M text comparison is case-sensitive, so an
        # uppercase result makes `... = "fffe..."` false here and true in
        # Power Query.
        return value.hex()
    raise UnsupportedError(f"Binary.ToText encoding {encoding!r}")


def _binary_decompress(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.Decompress", args, 2)
    if _null_propagates(args):
        return None
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.Decompress: expected binary, got {_type_name(value)}")
    kind = args[1]
    try:
        if kind == "Compression.None":
            return value
        if kind == "Compression.Deflate":
            # Raw deflate - no zlib header. Verified against a real .pbix.
            return zlib.decompress(value, -zlib.MAX_WBITS)
        if kind == "Compression.GZip":
            return gzip.decompress(value)
    except (zlib.error, OSError, EOFError) as error:
        raise EvalError(f"Binary.Decompress: {error}") from error
    raise UnsupportedError(
        f"Binary.Decompress kind {kind!r} (known: Compression.None, "
        "Compression.Deflate, Compression.GZip)"
    )


def _binary_length(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.Length", args, 1)
    if _null_propagates(args):
        return None
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.Length: expected binary, got {_type_name(value)}")
    return len(value)


def _bytes_from_number_list(values: list[Any], what: str) -> bytes:
    """Shared by ``#binary``'s list form and ``Binary.FromList``.

    Extracted rather than duplicated - the two entry points accept the exact
    same shape (a list of 0-255 byte values), and a divergence between them
    would be a wrong-but-plausible answer for whichever one drifted.
    """
    out = bytearray()
    for item in values:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise EvalError(f"{what}: a list argument must hold byte values")
        byte = int(item)
        if byte != item or not 0 <= byte <= 255:
            raise EvalError(f"{what}: {item!r} is not a byte value (0-255)")
        out.append(byte)
    return bytes(out)


def _hash_binary(args: list[Any], ctx: _Ctx) -> Any:
    """``#binary(value)`` - M's binary literal.

    Two accepted spellings, both local: a list of byte values, or base64 text
    (the form Power Query itself emits for an "Enter Data" table). Text
    delegates to the same base64 decode ``Binary.FromText`` uses, so the two
    entry points cannot drift apart.
    """
    _arity("#binary", args, 1)
    value = args[0]
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return _binary_from_text([value], ctx)
    if isinstance(value, list):
        return _bytes_from_number_list(value, "#binary")
    raise EvalError("#binary: expects a list of byte values or base64 text")


def _binary_from_list(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.FromList", args, 1)
    return _bytes_from_number_list(_require_list(args[0]), "Binary.FromList")


def _binary_to_list(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.ToList", args, 1)
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.ToList: expected binary, got {_type_name(value)}")
    return list(value)


def _binary_from(args: list[Any], ctx: _Ctx) -> Any:
    # Binary.From(value, optional encoding) - "If value is null, returns
    # null. If value is binary, value is returned. [text] converts via
    # Binary.FromText. If value is of any other type, an error is
    # returned." (docs, verbatim). Verified against the docs' own example:
    # Binary.From("1011") is stated equivalent to
    # Binary.FromText("1011", BinaryEncoding.Base64) - the same default
    # encoding Binary.FromText itself already uses when encoding is omitted.
    _arity("Binary.From", args, 1, 2)
    value = args[0]
    if value is None:
        return None
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        text_args = [value] if len(args) < 2 else [value, args[1]]
        return _binary_from_text(text_args, ctx)
    raise EvalError(
        f"Binary.From: cannot convert a {_type_name(value)} value to binary"
    )


def _binary_approximate_length(args: list[Any], ctx: _Ctx) -> Any:
    # This evaluator's binaries are always fully materialised in memory -
    # there is no lazy/streaming source to approximate over - so the
    # "approximate" length (docs: "or an error if the data source doesn't
    # support an approximate length") is exactly the real one.
    _arity("Binary.ApproximateLength", args, 1)
    value = args[0]
    if value is None:
        return None
    if not isinstance(value, bytes):
        raise EvalError(
            f"Binary.ApproximateLength: expected binary, got {_type_name(value)}"
        )
    return len(value)


def _binary_compress(args: list[Any], ctx: _Ctx) -> Any:
    # Docs list only Compression.GZip and Compression.Deflate for
    # Binary.Compress (unlike Binary.Decompress, which also accepts
    # Compression.None) - so only those two are implemented here. Deflate
    # is raw deflate (no zlib header), the exact inverse of the encoding
    # Binary.Decompress's own Compression.Deflate branch was verified
    # against a real .pbix payload for.
    _arity("Binary.Compress", args, 2)
    value = args[0]
    if value is None:
        return None
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.Compress: expected binary, got {_type_name(value)}")
    kind = args[1]
    if kind == "Compression.Deflate":
        compressor = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS)
        return compressor.compress(value) + compressor.flush()
    if kind == "Compression.GZip":
        return gzip.compress(value)
    raise UnsupportedError(
        f"Binary.Compress kind {kind!r} (known: Compression.GZip, "
        "Compression.Deflate - Compression.None is not a documented option "
        "for Binary.Compress)"
    )


def _binary_range(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.Range", args, 2, 3)
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.Range: expected binary, got {_type_name(value)}")
    offset = _require_int(args[1])
    if offset < 0 or offset > len(value):
        raise EvalError(
            f"Binary.Range: offset {offset} is out of range for a "
            f"{len(value)}-byte value"
        )
    if len(args) == 3 and args[2] is not None:
        count = _require_int(args[2])
        if count < 0:
            raise EvalError("Binary.Range: count must not be negative")
        return value[offset : offset + count]
    return value[offset:]


def _binary_split(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.Split", args, 2)
    value = args[0]
    if not isinstance(value, bytes):
        raise EvalError(f"Binary.Split: expected binary, got {_type_name(value)}")
    page_size = _require_int(args[1])
    if page_size <= 0:
        raise EvalError("Binary.Split: pageSize must be positive")
    return [value[i : i + page_size] for i in range(0, len(value), page_size)]


def _binary_infer_content_type(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.InferContentType", args, 1)
    raise UnsupportedError(
        "Binary.InferContentType: MIME/CSV-shape sniffing uses Microsoft's "
        "proprietary detection tables, which are not documented byte-for-"
        "byte. A wrong content type is a plausible-looking wrong answer, so "
        "this refuses rather than guesses at the signature table"
    )


def _binary_view(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.View", args, 2)
    raise UnsupportedError(
        "Binary.View: creates a lazy, handler-dispatched binary value for "
        "custom-connector query folding. This evaluator's values are fully "
        "eager (see evaluate.py's module docstring) and has no view/handler "
        "abstraction to run the handlers against"
    )


def _binary_view_error(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.ViewError", args, 1)
    raise UnsupportedError(
        "Binary.ViewError: only meaningful paired with Binary.View, which "
        "is refused above for the same reason"
    )


def _binary_view_function(args: list[Any], ctx: _Ctx) -> Any:
    _arity("Binary.ViewFunction", args, 1)
    raise UnsupportedError(
        "Binary.ViewFunction: only meaningful paired with Binary.View, "
        "which is refused above for the same reason"
    )


BUILTINS: dict[str, Any] = {
    "#binary": _hash_binary,
    "File.Contents": _file_contents,
    "Csv.Document": _csv_document,
    "Text.FromBinary": _text_from_binary,
    "Binary.FromText": _binary_from_text,
    "Binary.ToText": _binary_to_text,
    "Binary.Decompress": _binary_decompress,
    "Binary.Length": _binary_length,
    "Binary.FromList": _binary_from_list,
    "Binary.ToList": _binary_to_list,
    "Binary.From": _binary_from,
    "Binary.ApproximateLength": _binary_approximate_length,
    "Binary.Compress": _binary_compress,
    "Binary.Range": _binary_range,
    "Binary.Split": _binary_split,
    "Binary.InferContentType": _binary_infer_content_type,
    "Binary.View": _binary_view,
    "Binary.ViewError": _binary_view_error,
    "Binary.ViewFunction": _binary_view_function,
    # Enum-like bare identifiers, registered as sentinels rather than numbers.
    # The numeric values of BinaryEncoding.* and Compression.* could not be
    # verified, and a wrong number is silent wrongness - but the functions
    # above only ever compare against these sentinels, so no number is needed.
    # A query passing a literal number instead raises, which is honest.
    "BinaryEncoding.Base64": "BinaryEncoding.Base64",
    "BinaryEncoding.Hex": "BinaryEncoding.Hex",
    "Compression.None": "Compression.None",
    "Compression.Deflate": "Compression.Deflate",
    "Compression.GZip": "Compression.GZip",
}
