"""Dependency-free PDF bytes provider for deterministic v1 smoke fixtures."""

from __future__ import annotations

import base64
import math
import re
import warnings
import zlib
from dataclasses import dataclass, field

from inv_man_intake.extraction.providers.base import (
    ExtractedDocumentResult,
    ExtractedField,
    SnippetMetadata,
    SourceLocation,
    validate_extracted_document_result,
)
from inv_man_intake.extraction.providers.primary import cap_categorical_field_value

_WHITESPACE_BYTES = frozenset(b"\x00\t\n\x0c\r ")
_DELIMITER_BYTES = frozenset(b"()<>[]{}/%")
_INDIRECT_OBJ_RE = re.compile(
    rb"(?:^|[\x00\t\n\x0c\r ])(\d+)\s+(\d+)\s+obj(?=[\x00\t\n\x0c\r <>/\[\(%])"
)
_DIRECT_INT_RE = re.compile(rb"^\s*(\d+)\s*$")
_NON_CONTENT_TYPES = frozenset({b"Metadata", b"XRef", b"ObjStm", b"EmbeddedFile"})
_NON_CONTENT_SUBTYPES = frozenset({b"XML", b"Image", b"Type1C", b"CIDFontType0C"})
_NON_CONTENT_LENGTH_KEYS = frozenset({b"Length1", b"Length2", b"Length3"})
_MAX_DECOMPRESSED_STREAM_BYTES = 20 * 1024 * 1024
_MAX_FORM_XOBJECT_DEPTH = 32
_MAX_FORM_XOBJECT_EXPANSIONS = 512
_MAX_EXTRACTED_CHARS = 2 * 1024 * 1024
_MAX_CONTENT_ARRAY_DEPTH = 64
_TJ_SPACE_THRESHOLD = -150.0
_VALID_TEXT_RENDER_MODES = frozenset(range(8))
_INVISIBLE_TEXT_RENDER_MODES = frozenset({3, 7})
_INLINE_IMAGE_COLOR_COMPONENTS: dict[bytes, int] = {
    b"G": 1,
    b"DeviceGray": 1,
    b"RGB": 3,
    b"DeviceRGB": 3,
    b"CMYK": 4,
    b"DeviceCMYK": 4,
}

_Token = tuple[str, object]


def _emit_pdf_diagnostic(code: str) -> None:
    """Emit a content-free diagnostic warning without leaking PDF bytes or text."""

    warnings.warn(f"pdf_primary:{code}", UserWarning, stacklevel=3)


@dataclass
class _ExtractionBudget:
    """Document-wide work and output bounds across page and Form XObject evaluation."""

    max_form_depth: int = _MAX_FORM_XOBJECT_DEPTH
    max_form_expansions: int = _MAX_FORM_XOBJECT_EXPANSIONS
    max_output_chars: int = _MAX_EXTRACTED_CHARS
    form_expansions: int = 0
    output_chars: int = 0
    exhausted: bool = False
    _reported_codes: set[str] = field(default_factory=set)

    def report_once(self, code: str) -> None:
        if code not in self._reported_codes:
            self._reported_codes.add(code)
            _emit_pdf_diagnostic(code)

    def consume_form_expansion(self, depth: int) -> bool:
        if depth > self.max_form_depth:
            self.report_once("form_xobject_depth_limit")
            return False
        if self.form_expansions >= self.max_form_expansions:
            self.exhausted = True
            self.report_once("form_xobject_expansion_limit")
            return False
        self.form_expansions += 1
        return True

    def consume_chars(self, count: int) -> bool:
        if count <= 0:
            return not self.exhausted
        if self.output_chars + count > self.max_output_chars:
            self.exhausted = True
            self.report_once("output_char_limit")
            return False
        self.output_chars += count
        return True


@dataclass(frozen=True)
class _PdfObject:
    obj_num: int
    dictionary: bytes
    body: bytes
    raw_stream: bytes | None


@dataclass(frozen=True)
class _ToUnicodeCMap:
    """Parsed PDF ``/ToUnicode`` CMap for decoding CID/subset-font character codes."""

    codespace_ranges: tuple[tuple[int, bytes, bytes], ...]
    fallback_lengths: tuple[int, ...]
    mapping: dict[bytes, str]
    ranges: tuple[tuple[int, int, int, bytes], ...]

    def _lookup(self, code: bytes) -> str | None:
        direct = self.mapping.get(code)
        if direct is not None:
            return direct
        code_len = len(code)
        code_int = int.from_bytes(code, "big")
        for r_len, lo_int, hi_int, dst_start in self.ranges:
            if r_len == code_len and lo_int <= code_int <= hi_int:
                offset = code_int - lo_int
                if len(dst_start) == 1:
                    val = dst_start[0] + offset
                    return chr(val) if 0 <= val <= 0x10FFFF else ""
                if len(dst_start) >= 2:
                    prefix = dst_start[:-2]
                    if len(prefix) % 2 == 1:
                        prefix = b"\x00" + prefix
                    last_unit = int.from_bytes(dst_start[-2:], "big") + offset
                    if 0 <= last_unit <= 0xFFFF:
                        return (prefix + last_unit.to_bytes(2, "big")).decode(
                            "utf-16-be", errors="ignore"
                        )
                return ""
        return None

    def decode(self, raw: bytes) -> str:
        out: list[str] = []
        pos = 0
        length = len(raw)
        while pos < length:
            if self.codespace_ranges:
                matched_len = 0
                for byte_len, lo_bytes, hi_bytes in self.codespace_ranges:
                    if pos + byte_len > length:
                        continue
                    code = raw[pos : pos + byte_len]
                    if all(
                        lo_b <= b <= hi_b
                        for lo_b, b, hi_b in zip(lo_bytes, code, hi_bytes, strict=True)
                    ):
                        matched_len = byte_len
                        decoded = self._lookup(code)
                        if decoded:
                            out.append(decoded)
                        break
                pos += matched_len if matched_len > 0 else 1
                continue

            matched = False
            for byte_len in self.fallback_lengths:
                if pos + byte_len > length:
                    continue
                decoded = self._lookup(raw[pos : pos + byte_len])
                if decoded is not None:
                    if decoded:
                        out.append(decoded)
                    pos += byte_len
                    matched = True
                    break
            if not matched:
                pos += 1
        return "".join(out)


def _decode_cmap_utf16(raw: bytes) -> str:
    if not raw:
        return ""
    if len(raw) == 1:
        return chr(raw[0])
    if len(raw) % 2 == 1:
        raw = b"\x00" + raw
    return raw.decode("utf-16-be", errors="ignore")


def _parse_hex_token_bytes(raw: bytes) -> bytes | None:
    cleaned = re.sub(rb"[\x00\t\n\x0c\r ]+", b"", raw)
    if not cleaned:
        return b""
    if len(cleaned) % 2 == 1:
        cleaned += b"0"
    try:
        return bytes.fromhex(cleaned.decode("ascii"))
    except (ValueError, UnicodeDecodeError):
        _emit_pdf_diagnostic("hex_string_decode_failed")
        return None


def _extract_cmap_hex_array(data: bytes) -> list[bytes]:
    """Iteratively extract hex string bytes inside a ``/ToUnicode`` CMap array."""

    hex_items: list[bytes] = []
    pos = 0
    length = len(data)
    while pos < length:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= length:
            break
        byte = data[pos]
        if byte == 0x28:
            pos = _scan_literal_string(data, pos)
        elif data[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(data, pos)
        elif byte == 0x3C:
            end = _scan_hex_string(data, pos)
            inner = data[pos + 1 : end - 1] if end > pos + 1 and data[end - 1] == 0x3E else b""
            parsed = _parse_hex_token_bytes(inner)
            if parsed is not None:
                hex_items.append(parsed)
            pos = end
        elif byte == 0x2F:
            pos = _scan_name(data, pos)
        else:
            pos += 1
    return hex_items


def _tokenize_cmap(data: bytes) -> list[tuple[str, object]]:
    """Tokenize a ``/ToUnicode`` CMap stream into hex strings, hex arrays, and keywords."""

    tokens: list[tuple[str, object]] = []
    pos = 0
    length = len(data)
    while pos < length:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= length:
            break
        byte = data[pos]
        if byte == 0x28:
            pos = _scan_literal_string(data, pos)
        elif data[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(data, pos)
        elif byte == 0x3C:
            end = _scan_hex_string(data, pos)
            inner = data[pos + 1 : end - 1] if end > pos + 1 and data[end - 1] == 0x3E else b""
            parsed = _parse_hex_token_bytes(inner)
            if parsed is not None:
                tokens.append(("hex", parsed))
            pos = end
        elif byte == 0x5B:
            end = _scan_array(data, pos)
            inner_bytes = data[pos + 1 : end - 1] if end > pos + 1 else b""
            tokens.append(("array", _extract_cmap_hex_array(inner_bytes)))
            pos = end
        elif byte == 0x2F:
            pos = _scan_name(data, pos)
        elif byte in (0x29, 0x3E, 0x5D, 0x7B, 0x7D):
            pos += 1
        else:
            end = pos
            while (
                end < length
                and data[end] not in _WHITESPACE_BYTES
                and data[end] not in _DELIMITER_BYTES
            ):
                end += 1
            tokens.append(("word", data[pos:end]))
            pos = end
    return tokens


def _parse_tounicode_cmap(data: bytes) -> _ToUnicodeCMap | None:
    """Parse ``begincodespacerange``, ``beginbfchar``, and ``beginbfrange`` sections."""

    tokens = _tokenize_cmap(data)
    codespace_ranges: list[tuple[int, bytes, bytes]] = []
    mapping: dict[bytes, str] = {}
    ranges: list[tuple[int, int, int, bytes]] = []

    idx = 0
    count = len(tokens)
    while idx < count:
        kind, value = tokens[idx]
        if kind != "word":
            idx += 1
            continue
        if value == b"begincodespacerange":
            idx += 1
            while idx < count and tokens[idx] != ("word", b"endcodespacerange"):
                if idx + 1 < count and tokens[idx][0] == "hex" and tokens[idx + 1][0] == "hex":
                    lo_b = tokens[idx][1]
                    hi_b = tokens[idx + 1][1]
                    if (
                        isinstance(lo_b, bytes)
                        and isinstance(hi_b, bytes)
                        and lo_b
                        and len(lo_b) == len(hi_b)
                        and all(lo_val <= hi_val for lo_val, hi_val in zip(lo_b, hi_b, strict=True))
                    ):
                        codespace_ranges.append((len(lo_b), lo_b, hi_b))
                    idx += 2
                else:
                    idx += 1
        elif value == b"beginbfchar":
            idx += 1
            while idx < count and tokens[idx] != ("word", b"endbfchar"):
                if idx + 1 < count and tokens[idx][0] == "hex" and tokens[idx + 1][0] == "hex":
                    src_b = tokens[idx][1]
                    dst_b = tokens[idx + 1][1]
                    if isinstance(src_b, bytes) and isinstance(dst_b, bytes) and src_b:
                        mapping[src_b] = _decode_cmap_utf16(dst_b)
                    idx += 2
                else:
                    idx += 1
        elif value == b"beginbfrange":
            idx += 1
            while idx < count and tokens[idx] != ("word", b"endbfrange"):
                if idx + 2 < count and tokens[idx][0] == "hex" and tokens[idx + 1][0] == "hex":
                    lo_b = tokens[idx][1]
                    hi_b = tokens[idx + 1][1]
                    target_kind, target_val = tokens[idx + 2]
                    if (
                        isinstance(lo_b, bytes)
                        and isinstance(hi_b, bytes)
                        and lo_b
                        and len(lo_b) == len(hi_b)
                    ):
                        byte_len = len(lo_b)
                        lo_int = int.from_bytes(lo_b, "big")
                        hi_int = int.from_bytes(hi_b, "big")
                        if lo_int <= hi_int:
                            if target_kind == "hex" and isinstance(target_val, bytes):
                                ranges.append((byte_len, lo_int, hi_int, target_val))
                            elif target_kind == "array" and isinstance(target_val, list):
                                for offset, dst_b in enumerate(target_val):
                                    code_int = lo_int + offset
                                    if code_int > hi_int:
                                        break
                                    if isinstance(dst_b, bytes):
                                        mapping[code_int.to_bytes(byte_len, "big")] = (
                                            _decode_cmap_utf16(dst_b)
                                        )
                    idx += 3
                else:
                    idx += 1
        idx += 1

    if not mapping and not ranges:
        return None
    codespace_ranges.sort(key=lambda item: item[0])
    fallback_lengths = tuple(
        sorted({len(k) for k in mapping} | {r[0] for r in ranges}, reverse=True)
    )
    return _ToUnicodeCMap(
        codespace_ranges=tuple(codespace_ranges),
        fallback_lengths=fallback_lengths,
        mapping=mapping,
        ranges=tuple(ranges),
    )


def _decode_pdf_name(raw: bytes) -> bytes:
    """Decode PDF ``#XX`` hex escapes in a name token (ISO 32000-1 §7.3.5)."""

    if b"#" not in raw:
        return raw
    decoded = bytearray()
    pos = 0
    length = len(raw)
    while pos < length:
        if raw[pos] == 0x23 and pos + 2 < length:
            try:
                decoded.append(int(raw[pos + 1 : pos + 3], 16))
            except ValueError:
                decoded.append(0x23)
                pos += 1
            else:
                pos += 3
            continue
        decoded.append(raw[pos])
        pos += 1
    return bytes(decoded)


def _dict_name(entries: dict[bytes, bytes], key: bytes) -> bytes | None:
    raw = entries.get(key)
    if raw is None:
        return None
    pos = _skip_ws_and_comments(raw, 0)
    if pos >= len(raw) or raw[pos] != 0x2F:
        return None
    end = _scan_name(raw, pos)
    return _decode_pdf_name(raw[pos + 1 : end])


def _dict_int(entries: dict[bytes, bytes], key: bytes) -> int | None:
    raw = entries.get(key)
    if raw is None:
        return None
    pos = _skip_ws_and_comments(raw, 0)
    end = pos
    length = len(raw)
    while end < length and raw[end] not in _WHITESPACE_BYTES and raw[end] not in _DELIMITER_BYTES:
        end += 1
    token = raw[pos:end]
    if not token.isdigit():
        return None
    tail = _skip_ws_and_comments(raw, end)
    if tail < length:
        return None
    match = _DIRECT_INT_RE.match(token)
    return int(match.group(1)) if match is not None else None


def _is_non_content_stream_dict(entries: dict[bytes, bytes]) -> bool:
    if _dict_name(entries, b"Type") in _NON_CONTENT_TYPES:
        return True
    if _dict_name(entries, b"Subtype") in _NON_CONTENT_SUBTYPES:
        return True
    return any(key in entries for key in _NON_CONTENT_LENGTH_KEYS)


def _parse_indirect_ref(value: bytes) -> int | None:
    """Parse a PDF indirect object reference ``N G R`` allowing comments between tokens."""

    length = len(value)
    pos = _skip_ws_and_comments(value, 0)
    num_end = pos
    while (
        num_end < length
        and value[num_end] not in _WHITESPACE_BYTES
        and value[num_end] not in _DELIMITER_BYTES
    ):
        num_end += 1
    obj_token = value[pos:num_end]
    if not obj_token.isdigit():
        return None

    gen_start = _skip_ws_and_comments(value, num_end)
    gen_end = gen_start
    while (
        gen_end < length
        and value[gen_end] not in _WHITESPACE_BYTES
        and value[gen_end] not in _DELIMITER_BYTES
    ):
        gen_end += 1
    gen_token = value[gen_start:gen_end]
    if not gen_token.isdigit():
        return None

    r_start = _skip_ws_and_comments(value, gen_end)
    if r_start >= length or value[r_start : r_start + 1] != b"R":
        return None
    after_r = r_start + 1
    if (
        after_r < length
        and value[after_r] not in _WHITESPACE_BYTES
        and value[after_r] not in _DELIMITER_BYTES
    ):
        return None
    if _skip_ws_and_comments(value, after_r) < length:
        return None
    return int(obj_token)


def _extract_indirect_refs(data: bytes) -> list[int]:
    """Extract indirect object reference numbers while skipping PDF comments and strings."""

    refs: list[int] = []
    pos = 0
    length = len(data)
    while pos < length:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= length:
            break
        byte = data[pos]
        if byte == 0x5B or byte == 0x5D:  # '[' or ']'
            pos += 1
            continue
        if byte == 0x28:
            pos = _scan_literal_string(data, pos)
            continue
        if data[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(data, pos)
            continue
        if byte == 0x3C:
            pos = _scan_hex_string(data, pos)
            continue
        if byte == 0x2F:
            pos = _scan_name(data, pos)
            continue
        end = _scan_value(data, pos)
        if end <= pos:
            pos += 1
            continue
        ref_num = _parse_indirect_ref(data[pos:end])
        if ref_num is not None:
            refs.append(ref_num)
        pos = end
    return refs


def _skip_ws_and_comments(data: bytes, pos: int) -> int:
    length = len(data)
    while pos < length:
        byte = data[pos]
        if byte in _WHITESPACE_BYTES:
            pos += 1
            continue
        if byte == 0x25:  # '%' comment until CR or LF
            pos += 1
            while pos < length and data[pos] not in (0x0A, 0x0D):
                pos += 1
            continue
        break
    return pos


def _scan_literal_string(data: bytes, pos: int) -> int:
    """Return index immediately after matching ')' for literal string starting at '('."""

    length = len(data)
    if pos >= length or data[pos] != 0x28:
        return pos
    pos += 1
    depth = 1
    while pos < length and depth > 0:
        byte = data[pos]
        if byte == 0x5C:  # '\\' escape
            pos += 2
            continue
        if byte == 0x28:  # '('
            depth += 1
        elif byte == 0x29:  # ')'
            depth -= 1
        pos += 1
    return min(pos, length)


def _scan_hex_string(data: bytes, pos: int) -> int:
    """Return index immediately after '>' for hex string starting at '<'."""

    end = data.find(b">", pos + 1)
    return len(data) if end == -1 else end + 1


def _scan_dictionary(data: bytes, pos: int) -> int:
    """Return index immediately after matching '>>' for dict starting at '<<'."""

    length = len(data)
    if data[pos : pos + 2] != b"<<":
        return pos
    pos += 2
    depth = 1
    while pos < length and depth > 0:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= length:
            break
        byte = data[pos]
        if byte == 0x28:  # '('
            pos = _scan_literal_string(data, pos)
        elif data[pos : pos + 2] == b"<<":
            depth += 1
            pos += 2
        elif data[pos : pos + 2] == b">>":
            depth -= 1
            pos += 2
        elif byte == 0x3C:  # '<' hex string
            pos = _scan_hex_string(data, pos)
        else:
            pos += 1
    return pos


def _scan_array(data: bytes, pos: int) -> int:
    """Return index immediately after matching ']' for array starting at '['."""

    length = len(data)
    if pos >= length or data[pos] != 0x5B:
        return pos
    pos += 1
    depth = 1
    while pos < length and depth > 0:
        pos = _skip_ws_and_comments(data, pos)
        if pos >= length:
            break
        byte = data[pos]
        if byte == 0x28:
            pos = _scan_literal_string(data, pos)
        elif data[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(data, pos)
        elif byte == 0x3C:
            pos = _scan_hex_string(data, pos)
        elif byte == 0x5B:
            depth += 1
            pos += 1
        elif byte == 0x5D:
            depth -= 1
            pos += 1
        else:
            pos += 1
    return pos


def _scan_name(data: bytes, pos: int) -> int:
    length = len(data)
    if pos >= length or data[pos] != 0x2F:
        return pos
    pos += 1
    while pos < length and data[pos] not in _WHITESPACE_BYTES and data[pos] not in _DELIMITER_BYTES:
        pos += 1
    return pos


def _scan_value(data: bytes, pos: int) -> int:
    """Scan one PDF value (dict, array, string, name, indirect ref, or scalar)."""

    length = len(data)
    pos = _skip_ws_and_comments(data, pos)
    if pos >= length:
        return pos
    byte = data[pos]
    if data[pos : pos + 2] == b"<<":
        return _scan_dictionary(data, pos)
    if byte == 0x5B:
        return _scan_array(data, pos)
    if byte == 0x28:
        return _scan_literal_string(data, pos)
    if byte == 0x3C:
        return _scan_hex_string(data, pos)
    if byte == 0x2F:
        return _scan_name(data, pos)
    # Regular token; check if it starts an indirect reference "N G R".
    first_end = pos
    while (
        first_end < length
        and data[first_end] not in _WHITESPACE_BYTES
        and data[first_end] not in _DELIMITER_BYTES
    ):
        first_end += 1
    if data[pos:first_end].isdigit():
        gen_start = _skip_ws_and_comments(data, first_end)
        gen_end = gen_start
        while (
            gen_end < length
            and data[gen_end] not in _WHITESPACE_BYTES
            and data[gen_end] not in _DELIMITER_BYTES
        ):
            gen_end += 1
        if gen_end > gen_start and data[gen_start:gen_end].isdigit():
            r_start = _skip_ws_and_comments(data, gen_end)
            if r_start < length and data[r_start : r_start + 1] == b"R":
                after_r = r_start + 1
                if (
                    after_r >= length
                    or data[after_r] in _WHITESPACE_BYTES
                    or data[after_r] in _DELIMITER_BYTES
                ):
                    return after_r
    return first_end


def _parse_top_level_dict(dict_bytes: bytes) -> dict[bytes, bytes]:
    """Parse top-level key -> raw value bytes from a PDF ``<< ... >>`` dictionary."""

    entries: dict[bytes, bytes] = {}
    pos = _skip_ws_and_comments(dict_bytes, 0)
    if dict_bytes[pos : pos + 2] != b"<<":
        return entries
    pos += 2
    length = len(dict_bytes)
    while pos < length:
        pos = _skip_ws_and_comments(dict_bytes, pos)
        if pos >= length or dict_bytes[pos : pos + 2] == b">>":
            break
        if dict_bytes[pos] != 0x2F:  # Expected /Name key
            pos += 1
            continue
        key_end = _scan_name(dict_bytes, pos)
        key = _decode_pdf_name(dict_bytes[pos + 1 : key_end])
        val_start = _skip_ws_and_comments(dict_bytes, key_end)
        val_end = _scan_value(dict_bytes, val_start)
        entries[key] = dict_bytes[val_start:val_end]
        pos = val_end
    return entries


def _find_endobj(data: bytes, pos: int) -> tuple[int, int]:
    """Return ``(body_end, after_endobj)`` scanning past strings and comments."""

    length = len(data)
    while pos < length:
        byte = data[pos]
        if byte == 0x25:  # '%' comment
            while pos < length and data[pos] not in (0x0A, 0x0D):
                pos += 1
            continue
        if byte == 0x28:  # '(' literal string
            pos = _scan_literal_string(data, pos)
            continue
        if data[pos : pos + 6] == b"endobj":
            before_ok = (
                pos == 0 or data[pos - 1] in _WHITESPACE_BYTES or data[pos - 1] in _DELIMITER_BYTES
            )
            after = pos + 6
            after_ok = (
                after >= length
                or data[after] in _WHITESPACE_BYTES
                or data[after] in _DELIMITER_BYTES
            )
            if before_ok and after_ok:
                return pos, after
        pos += 1
    return length, length


def _parse_decode_parms(
    entries: dict[bytes, bytes],
    filter_count: int,
    objects: dict[int, _PdfObject] | None,
) -> list[bytes]:
    """Return per-filter ``/DecodeParms`` dictionary bytes (empty when absent or ``null``)."""

    decode_parms_raw = entries.get(b"DecodeParms")
    if decode_parms_raw is None or filter_count == 0:
        return [b""] * filter_count
    resolved = decode_parms_raw.strip()
    if objects is not None:
        target = _resolve_ref(resolved, objects)
        if target is not None:
            resolved = target.dictionary or target.body.strip()
    if resolved.startswith(b"["):
        parms: list[bytes] = []
        pos = 1
        end_limit = len(resolved) - 1 if resolved.endswith(b"]") else len(resolved)
        while pos < end_limit:
            pos = _skip_ws_and_comments(resolved, pos)
            if pos >= end_limit:
                break
            val_end = _scan_value(resolved, pos)
            if val_end <= pos:
                pos += 1
                continue
            item = resolved[pos:val_end].strip()
            if item == b"null":
                parms.append(b"")
            else:
                parms.append(_resolve_dict_bytes(item, objects) if objects is not None else item)
            pos = val_end
        while len(parms) < filter_count:
            parms.append(b"")
        return parms[:filter_count]
    single = _resolve_dict_bytes(resolved, objects) if objects is not None else resolved
    return [single] * filter_count


def _decode_stream(
    dict_bytes: bytes,
    raw_stream: bytes,
    *,
    decode_compressed: bool = True,
    objects: dict[int, _PdfObject] | None = None,
) -> bytes | None:
    """Decode supported PDF stream filters; return ``None`` for unsupported/corrupt streams."""

    entries = _parse_top_level_dict(dict_bytes)
    filter_raw = entries.get(b"Filter")
    filters: list[bytes] = []
    if filter_raw is not None:
        resolved_filter = filter_raw.strip()
        if objects is not None:
            target = _resolve_ref(resolved_filter, objects)
            if target is not None:
                resolved_filter = target.body.strip()
        if resolved_filter.startswith(b"["):
            pos = 1
            end_limit = (
                len(resolved_filter) - 1 if resolved_filter.endswith(b"]") else len(resolved_filter)
            )
            while pos < end_limit:
                pos = _skip_ws_and_comments(resolved_filter, pos)
                if pos >= end_limit:
                    break
                if resolved_filter[pos] == 0x2F:
                    name_end = _scan_name(resolved_filter, pos)
                    filters.append(_decode_pdf_name(resolved_filter[pos + 1 : name_end]))
                    pos = name_end
                else:
                    pos += 1
        elif resolved_filter.startswith(b"/"):
            name_end = _scan_name(resolved_filter, 0)
            filters.append(_decode_pdf_name(resolved_filter[1:name_end]))

    if filters and not decode_compressed:
        return None

    decode_parms_list = _parse_decode_parms(entries, len(filters), objects)

    data = raw_stream
    for filter_idx, filter_name in enumerate(filters):
        if filter_name in (b"ASCII85Decode", b"A85"):
            stripped = data.strip()
            try:
                if stripped.endswith(b"~>"):
                    data = base64.a85decode(stripped, adobe=True)
                else:
                    data = base64.a85decode(stripped, adobe=False)
            except ValueError:
                _emit_pdf_diagnostic("stream_decode_failed:ascii85")
                return None
        elif filter_name in (b"ASCIIHexDecode", b"AHx"):
            eod = data.find(b">")
            hex_part = data[:eod] if eod != -1 else data
            cleaned = re.sub(rb"[\x00\t\n\x0c\r ]+", b"", hex_part)
            if len(cleaned) % 2 == 1:
                cleaned += b"0"
            try:
                data = bytes.fromhex(cleaned.decode("ascii"))
            except (ValueError, UnicodeDecodeError):
                _emit_pdf_diagnostic("stream_decode_failed:asciihex")
                return None
        elif filter_name in (b"FlateDecode", b"Fl"):
            try:
                decompressor = zlib.decompressobj()
                out = decompressor.decompress(data, _MAX_DECOMPRESSED_STREAM_BYTES + 1)
                if len(out) > _MAX_DECOMPRESSED_STREAM_BYTES:
                    _emit_pdf_diagnostic("stream_decode_failed:flate_size_limit")
                    return None
                tail = decompressor.flush(_MAX_DECOMPRESSED_STREAM_BYTES - len(out) + 1)
                if len(out) + len(tail) > _MAX_DECOMPRESSED_STREAM_BYTES:
                    _emit_pdf_diagnostic("stream_decode_failed:flate_size_limit")
                    return None
                data = out + tail
            except zlib.error:
                _emit_pdf_diagnostic("stream_decode_failed:flate")
                return None
            parm_bytes = decode_parms_list[filter_idx]
            decode_parms_entries = _parse_top_level_dict(parm_bytes) if parm_bytes else entries
            predictor = _dict_int(decode_parms_entries, b"Predictor")
            if predictor is not None and predictor != 1:
                _emit_pdf_diagnostic("stream_decode_failed:unsupported_predictor")
                return None
        else:
            _emit_pdf_diagnostic("stream_decode_failed:unsupported_filter")
            return None
    return data


def _unpack_object_stream(
    obj: _PdfObject,
    objects: dict[int, _PdfObject],
    *,
    obj_order: dict[int, int] | None = None,
    stream_order: int = 0,
) -> None:
    """Unpack embedded non-stream indirect objects from a PDF 1.5+ ``/Type /ObjStm``."""

    if obj.raw_stream is None:
        return
    obj_entries = _parse_top_level_dict(obj.dictionary)
    count = _dict_int(obj_entries, b"N")
    first = _dict_int(obj_entries, b"First")
    if count is None or first is None or count <= 0 or first < 0:
        _emit_pdf_diagnostic("objstm_parse_failed")
        return
    decoded = _decode_stream(obj.dictionary, obj.raw_stream, objects=objects)
    if decoded is None:
        return
    if first > len(decoded):
        _emit_pdf_diagnostic("objstm_parse_failed")
        return
    header_tokens = decoded[:first].split()
    if len(header_tokens) < count * 2:
        _emit_pdf_diagnostic("objstm_parse_failed")
        return
    entries: list[tuple[int, int]] = []
    for idx in range(count):
        try:
            embedded_num = int(header_tokens[idx * 2])
            rel_offset = int(header_tokens[idx * 2 + 1])
        except ValueError:
            _emit_pdf_diagnostic("objstm_parse_failed")
            return
        entries.append((embedded_num, rel_offset))
    for idx, (embedded_num, rel_offset) in enumerate(entries):
        start = first + rel_offset
        end = first + entries[idx + 1][1] if idx + 1 < len(entries) else len(decoded)
        if start < first or end < start or end > len(decoded):
            continue
        if obj_order is not None and obj_order.get(embedded_num, -1) > stream_order:
            continue
        body = decoded[start:end].strip()
        dict_bytes = b""
        if body.startswith(b"<<"):
            dict_end = _scan_dictionary(body, 0)
            dict_bytes = body[:dict_end]
        objects[embedded_num] = _PdfObject(
            obj_num=embedded_num,
            dictionary=dict_bytes,
            body=body,
            raw_stream=None,
        )
        if obj_order is not None:
            obj_order[embedded_num] = stream_order


def _find_endstream(content: bytes, stream_start: int) -> int:
    """Find ``endstream`` delimiter, preferring one followed by ``endobj``."""

    first_idx = content.find(b"endstream", stream_start)
    if first_idx == -1:
        return -1
    search_pos = first_idx
    while search_pos != -1:
        after = _skip_ws_and_comments(content, search_pos + 9)
        if content[after : after + 6] == b"endobj":
            return search_pos
        search_pos = content.find(b"endstream", search_pos + 9)
    return first_idx


def _scan_gap_before_object(
    content: bytes, start: int, target: int
) -> tuple[int | None, bool, int]:
    """Scan non-object gap ``content[start:target]`` for trailer ``/Root`` and active skips.

    Returns ``(trailer_root, target_inside_non_object, resume_pos)``. When ``target`` falls
    inside a PDF ``%`` comment, literal/hex string, array, or ``trailer << ... >>`` dictionary
    that started in the gap, ``target_inside_non_object`` is ``True`` and ``resume_pos`` points
    immediately past that construct.
    """

    root_num: int | None = None
    pos = start
    total_len = len(content)
    while pos < target:
        byte = content[pos]
        if byte in _WHITESPACE_BYTES:
            pos += 1
            continue
        if byte == 0x25:  # '%' comment until CR or LF
            pos += 1
            while pos < total_len and content[pos] not in (0x0A, 0x0D):
                pos += 1
            if pos > target:
                next_pos = pos + 1 if pos < total_len else total_len
                return root_num, True, next_pos
            continue
        if byte == 0x28:
            pos = _scan_literal_string(content, pos)
            if pos > target:
                return root_num, True, pos
            continue
        if content[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(content, pos)
            if pos > target:
                return root_num, True, pos
            continue
        if byte == 0x3C:
            pos = _scan_hex_string(content, pos)
            if pos > target:
                return root_num, True, pos
            continue
        if byte == 0x5B:
            pos = _scan_array(content, pos)
            if pos > target:
                return root_num, True, pos
            continue
        if byte == 0x2F:
            pos = _scan_name(content, pos)
            if pos > target:
                return root_num, True, pos
            continue
        end = pos
        while (
            end < target
            and content[end] not in _WHITESPACE_BYTES
            and content[end] not in _DELIMITER_BYTES
        ):
            end += 1
        if end == pos:
            pos += 1
            continue
        word = content[pos:end]
        pos = end
        if word == b"trailer":
            dict_start = _skip_ws_and_comments(content, pos)
            if content[dict_start : dict_start + 2] == b"<<":
                dict_end = _scan_dictionary(content, dict_start)
                entries = _parse_top_level_dict(content[dict_start:dict_end])
                root_raw = entries.get(b"Root")
                if root_raw is not None:
                    parsed_root = _parse_indirect_ref(root_raw)
                    if parsed_root is not None:
                        root_num = parsed_root
                pos = dict_end
            else:
                pos = dict_start
            if pos > target:
                return root_num, True, pos
    return root_num, False, target


def _parse_pdf_document(content: bytes) -> tuple[dict[int, _PdfObject], int | None]:
    """Scan indirect PDF objects, streams, and the active trailer ``/Root`` in file order."""

    objects: dict[int, _PdfObject] = {}
    obj_order: dict[int, int] = {}
    objstms: list[tuple[int, _PdfObject]] = []
    trailer_root: int | None = None
    seq = 0
    length = len(content)
    cursor = 0
    while cursor < length:
        match = _INDIRECT_OBJ_RE.search(content, cursor)
        if match is None:
            gap_root, _, _ = _scan_gap_before_object(content, cursor, length)
            if gap_root is not None:
                trailer_root = gap_root
            break
        obj_start = match.start(1)
        gap_root, skipped, resume_pos = _scan_gap_before_object(content, cursor, obj_start)
        if gap_root is not None:
            trailer_root = gap_root
        if skipped:
            cursor = resume_pos
            continue
        obj_num = int(match.group(1))
        pos = _skip_ws_and_comments(content, match.end())
        if content[pos : pos + 2] == b"<<":
            dict_end = _scan_dictionary(content, pos)
            dict_bytes = content[pos:dict_end]
            after_dict = _skip_ws_and_comments(content, dict_end)
            if content[after_dict : after_dict + 6] == b"stream":
                eol_pos = after_dict + 6
                if content[eol_pos : eol_pos + 2] == b"\r\n":
                    stream_start = eol_pos + 2
                elif content[eol_pos : eol_pos + 1] in (b"\n", b"\r"):
                    stream_start = eol_pos + 1
                else:
                    cursor = after_dict + 6
                    continue
                raw_stream: bytes | None = None
                endstream_end: int | None = None
                dict_entries = _parse_top_level_dict(dict_bytes)
                declared_len = _dict_int(dict_entries, b"Length")
                if declared_len is not None:
                    candidate_end = stream_start + declared_len
                    if candidate_end <= length:
                        check_pos = candidate_end
                        if content[check_pos : check_pos + 2] == b"\r\n":
                            check_pos += 2
                        elif content[check_pos : check_pos + 1] in (b"\n", b"\r"):
                            check_pos += 1
                        if content[check_pos : check_pos + 9] == b"endstream":
                            raw_stream = content[stream_start:candidate_end]
                            endstream_end = check_pos + 9
                if raw_stream is None or endstream_end is None:
                    end_idx = _find_endstream(content, stream_start)
                    if end_idx == -1:
                        break
                    raw_slice = content[stream_start:end_idx]
                    if raw_slice.endswith(b"\r\n"):
                        raw_slice = raw_slice[:-2]
                    elif raw_slice.endswith((b"\n", b"\r")):
                        raw_slice = raw_slice[:-1]
                    raw_stream = raw_slice
                    endstream_end = end_idx + 9
                pdf_obj = _PdfObject(
                    obj_num=obj_num,
                    dictionary=dict_bytes,
                    body=dict_bytes,
                    raw_stream=raw_stream,
                )
                seq += 1
                objects[obj_num] = pdf_obj
                obj_order[obj_num] = seq
                obj_type = _dict_name(dict_entries, b"Type")
                if obj_type == b"ObjStm":
                    objstms.append((seq, pdf_obj))
                elif obj_type == b"XRef":
                    root_raw = dict_entries.get(b"Root")
                    if root_raw is not None:
                        parsed_root = _parse_indirect_ref(root_raw)
                        if parsed_root is not None:
                            trailer_root = parsed_root
                next_pos = _skip_ws_and_comments(content, endstream_end)
                if content[next_pos : next_pos + 6] == b"endobj":
                    cursor = next_pos + 6
                else:
                    cursor = endstream_end
                continue
            seq += 1
            objects[obj_num] = _PdfObject(
                obj_num=obj_num,
                dictionary=dict_bytes,
                body=dict_bytes,
                raw_stream=None,
            )
            obj_order[obj_num] = seq
            if content[after_dict : after_dict + 6] == b"endobj":
                cursor = after_dict + 6
            else:
                cursor = after_dict
            continue

        body_end, after_endobj = _find_endobj(content, pos)
        body = content[pos:body_end].strip()
        seq += 1
        objects[obj_num] = _PdfObject(
            obj_num=obj_num,
            dictionary=b"",
            body=body,
            raw_stream=None,
        )
        obj_order[obj_num] = seq
        cursor = after_endobj

    for stream_order, objstm in objstms:
        if obj_order.get(objstm.obj_num) != stream_order:
            continue
        _unpack_object_stream(objstm, objects, obj_order=obj_order, stream_order=stream_order)

    return objects, trailer_root


def _parse_pdf_objects(content: bytes) -> dict[int, _PdfObject]:
    """Scan indirect PDF objects and streams in file order without regex-bleeding into streams."""

    objects, _ = _parse_pdf_document(content)
    return objects


def _resolve_ref(value: bytes, objects: dict[int, _PdfObject]) -> _PdfObject | None:
    obj_num = _parse_indirect_ref(value)
    if obj_num is None:
        return None
    return objects.get(obj_num)


def _resolve_dict_bytes(value: bytes, objects: dict[int, _PdfObject]) -> bytes:
    start = _skip_ws_and_comments(value, 0)
    if value[start : start + 2] == b"<<":
        return value[start:]
    target = _resolve_ref(value, objects)
    if target is not None and target.dictionary:
        return target.dictionary
    return b""


def _form_xobjects_from_dict(dict_bytes: bytes, objects: dict[int, _PdfObject]) -> dict[bytes, int]:
    entries = _parse_top_level_dict(dict_bytes)
    resources_raw = entries.get(b"Resources")
    if resources_raw is None:
        return {}
    resources_dict = _resolve_dict_bytes(resources_raw, objects)
    if not resources_dict:
        return {}
    xobject_raw = _parse_top_level_dict(resources_dict).get(b"XObject")
    if xobject_raw is None:
        return {}
    xobject_dict = _resolve_dict_bytes(xobject_raw, objects)
    if not xobject_dict:
        return {}
    forms: dict[bytes, int] = {}
    for name, ref_raw in _parse_top_level_dict(xobject_dict).items():
        target = _resolve_ref(ref_raw, objects)
        if (
            target is not None
            and target.raw_stream is not None
            and _dict_name(_parse_top_level_dict(target.dictionary), b"Subtype") == b"Form"
        ):
            forms[name] = target.obj_num
    return forms


def _page_form_xobjects(page_obj: _PdfObject, objects: dict[int, _PdfObject]) -> dict[bytes, int]:
    """Resolve Form XObjects on a page, inheriting ``/Resources`` up ``/Parent`` nodes."""

    current: _PdfObject | None = page_obj
    visited: set[int] = set()
    while current is not None and current.obj_num not in visited:
        visited.add(current.obj_num)
        entries = _parse_top_level_dict(current.dictionary)
        if b"Resources" in entries:
            return _form_xobjects_from_dict(current.dictionary, objects)
        parent_raw = entries.get(b"Parent")
        current = _resolve_ref(parent_raw, objects) if parent_raw is not None else None
    return {}


def _font_cmaps_from_dict(
    dict_bytes: bytes,
    objects: dict[int, _PdfObject],
    *,
    decode_compressed: bool = True,
    cmap_cache: dict[int, _ToUnicodeCMap | None],
) -> dict[bytes, _ToUnicodeCMap]:
    entries = _parse_top_level_dict(dict_bytes)
    resources_raw = entries.get(b"Resources")
    if resources_raw is None:
        return {}
    resources_dict = _resolve_dict_bytes(resources_raw, objects)
    if not resources_dict:
        return {}
    font_raw = _parse_top_level_dict(resources_dict).get(b"Font")
    if font_raw is None:
        return {}
    font_dict = _resolve_dict_bytes(font_raw, objects)
    if not font_dict:
        return {}
    cmaps: dict[bytes, _ToUnicodeCMap] = {}
    for font_name, font_ref_raw in _parse_top_level_dict(font_dict).items():
        font_entry_dict = _resolve_dict_bytes(font_ref_raw, objects)
        if not font_entry_dict:
            continue
        tu_raw = _parse_top_level_dict(font_entry_dict).get(b"ToUnicode")
        if tu_raw is None:
            continue
        tu_obj = _resolve_ref(tu_raw, objects)
        if tu_obj is None or tu_obj.raw_stream is None:
            continue
        if tu_obj.obj_num not in cmap_cache:
            decoded = _decode_stream(
                tu_obj.dictionary,
                tu_obj.raw_stream,
                decode_compressed=decode_compressed,
                objects=objects,
            )
            cmap_cache[tu_obj.obj_num] = (
                _parse_tounicode_cmap(decoded) if decoded is not None else None
            )
        cmap = cmap_cache[tu_obj.obj_num]
        if cmap is not None:
            cmaps[font_name] = cmap
    return cmaps


def _page_font_cmaps(
    page_obj: _PdfObject,
    objects: dict[int, _PdfObject],
    *,
    decode_compressed: bool = True,
    cmap_cache: dict[int, _ToUnicodeCMap | None],
) -> dict[bytes, _ToUnicodeCMap]:
    """Resolve ``/ToUnicode`` font CMaps on a page, inheriting ``/Resources`` up ``/Parent``."""

    current: _PdfObject | None = page_obj
    visited: set[int] = set()
    while current is not None and current.obj_num not in visited:
        visited.add(current.obj_num)
        entries = _parse_top_level_dict(current.dictionary)
        if b"Resources" in entries:
            return _font_cmaps_from_dict(
                current.dictionary,
                objects,
                decode_compressed=decode_compressed,
                cmap_cache=cmap_cache,
            )
        parent_raw = entries.get(b"Parent")
        current = _resolve_ref(parent_raw, objects) if parent_raw is not None else None
    return {}


def _collect_page_object_numbers(
    objects: dict[int, _PdfObject],
    *,
    root_obj_num: int | None = None,
) -> tuple[list[int], bool]:
    """Return ``(page_obj_nums, has_page_tree)`` in ``/Pages`` tree order when available."""

    catalog_root: int | None = None
    if root_obj_num is not None:
        root_obj = objects.get(root_obj_num)
        if root_obj is not None and root_obj.dictionary:
            root_entries = _parse_top_level_dict(root_obj.dictionary)
            pages_raw = root_entries.get(b"Pages")
            if pages_raw is not None:
                catalog_root = _parse_indirect_ref(pages_raw)
    if catalog_root is None:
        for obj in objects.values():
            if not obj.dictionary:
                continue
            entries = _parse_top_level_dict(obj.dictionary)
            if _dict_name(entries, b"Type") == b"Catalog":
                pages_raw = entries.get(b"Pages")
                if pages_raw is not None:
                    parsed_pages = _parse_indirect_ref(pages_raw)
                    if parsed_pages is not None:
                        catalog_root = parsed_pages
                        break

    ordered_pages: list[int] = []
    visited: set[int] = set()

    if catalog_root is not None:
        root_node = objects.get(catalog_root)
        if root_node is not None and root_node.dictionary:
            root_type = _dict_name(_parse_top_level_dict(root_node.dictionary), b"Type")
            if root_type in (b"Pages", b"Page"):
                stack: list[int] = [catalog_root]
                while stack:
                    node_num = stack.pop()
                    if node_num in visited:
                        continue
                    visited.add(node_num)
                    node = objects.get(node_num)
                    if node is None or not node.dictionary:
                        continue
                    node_entries = _parse_top_level_dict(node.dictionary)
                    node_type = _dict_name(node_entries, b"Type")
                    if node_type == b"Page":
                        ordered_pages.append(node_num)
                        continue
                    if node_type == b"Pages":
                        kids_raw = node_entries.get(b"Kids")
                        if kids_raw is None:
                            continue
                        kids_target = _resolve_ref(kids_raw, objects)
                        kids_bytes = kids_target.body if kids_target is not None else kids_raw
                        for kid_num in reversed(_extract_indirect_refs(kids_bytes)):
                            if kid_num not in visited:
                                stack.append(kid_num)
                return ordered_pages, True

    direct_pages = [
        obj.obj_num
        for obj in objects.values()
        if obj.dictionary and _dict_name(_parse_top_level_dict(obj.dictionary), b"Type") == b"Page"
    ]
    return direct_pages, bool(direct_pages)


def _page_content_streams(
    objects: dict[int, _PdfObject],
    *,
    decode_compressed: bool = True,
    root_obj_num: int | None = None,
    cmap_cache: dict[int, _ToUnicodeCMap | None] | None = None,
) -> tuple[list[tuple[bytes, dict[bytes, int], dict[bytes, _ToUnicodeCMap]]], bool]:
    """Return ``([(stream_bytes, form_xobjects, font_cmaps), ...], has_page_tree)``."""

    resolved_cache = cmap_cache if cmap_cache is not None else {}
    page_nums, has_page_tree = _collect_page_object_numbers(objects, root_obj_num=root_obj_num)
    if has_page_tree:
        pages: list[tuple[bytes, dict[bytes, int], dict[bytes, _ToUnicodeCMap]]] = []
        for page_num in page_nums:
            page_obj = objects[page_num]
            entries = _parse_top_level_dict(page_obj.dictionary)
            contents_raw = entries.get(b"Contents")
            if contents_raw is None:
                continue
            stream_nums: list[int] = []
            direct_ref_num = _parse_indirect_ref(contents_raw)
            if direct_ref_num is not None:
                target = objects.get(direct_ref_num)
                if target is not None:
                    if target.raw_stream is not None:
                        stream_nums.append(target.obj_num)
                    else:
                        body_start = _skip_ws_and_comments(target.body, 0)
                        if target.body[body_start : body_start + 1] == b"[":
                            stream_nums.extend(_extract_indirect_refs(target.body))
            else:
                contents_start = _skip_ws_and_comments(contents_raw, 0)
                if contents_raw[contents_start : contents_start + 1] == b"[":
                    stream_nums.extend(_extract_indirect_refs(contents_raw))

            decoded_parts: list[bytes] = []
            for stream_num in stream_nums:
                stream_obj = objects.get(stream_num)
                if stream_obj is None or stream_obj.raw_stream is None:
                    continue
                decoded = _decode_stream(
                    stream_obj.dictionary,
                    stream_obj.raw_stream,
                    decode_compressed=decode_compressed,
                    objects=objects,
                )
                if decoded is not None:
                    decoded_parts.append(decoded)
            if decoded_parts:
                forms = _page_form_xobjects(page_obj, objects)
                fonts = _page_font_cmaps(
                    page_obj,
                    objects,
                    decode_compressed=decode_compressed,
                    cmap_cache=resolved_cache,
                )
                pages.append((b"\n".join(decoded_parts), forms, fonts))
        return pages, True

    # Fallback only for minimal synthetic PDF fixtures that omit a /Type /Page tree.
    fallback_streams: list[tuple[bytes, dict[bytes, int], dict[bytes, _ToUnicodeCMap]]] = []
    for obj in objects.values():
        if obj.raw_stream is None:
            continue
        if _is_non_content_stream_dict(_parse_top_level_dict(obj.dictionary)):
            continue
        decoded = _decode_stream(
            obj.dictionary,
            obj.raw_stream,
            decode_compressed=decode_compressed,
            objects=objects,
        )
        if decoded is not None:
            fallback_streams.append((decoded, {}, {}))
    return fallback_streams, False


def _unescape_pdf_literal_bytes(raw: bytes) -> bytes:
    decoded = bytearray()
    index = 0
    length = len(raw)
    while index < length:
        current = raw[index]
        if current == 92 and index + 1 < length:
            index += 1
            escaped = raw[index]
            if escaped in (10, 13):
                if escaped == 13 and index + 1 < length and raw[index + 1] == 10:
                    index += 1
                index += 1
                continue
            if 48 <= escaped <= 55:
                octal = bytes([escaped])
                while len(octal) < 3 and index + 1 < length and 48 <= raw[index + 1] <= 55:
                    index += 1
                    octal += bytes([raw[index]])
                decoded.append(int(octal, 8) & 0xFF)
                index += 1
                continue
            decoded.append(
                {
                    ord("n"): 10,
                    ord("r"): 13,
                    ord("t"): 9,
                    ord("b"): 8,
                    ord("f"): 12,
                    ord("("): 40,
                    ord(")"): 41,
                    ord("\\"): 92,
                }.get(escaped, escaped)
            )
        else:
            decoded.append(current)
        index += 1
    return bytes(decoded)


def _decode_pdf_bytes_as_text(raw: bytes) -> str:
    if raw.startswith(b"\xfe\xff"):
        return raw[2:].decode("utf-16-be", errors="ignore")
    return raw.decode("latin-1")


def _decode_text_bytes(raw: bytes, cmap: _ToUnicodeCMap | None = None) -> str:
    if cmap is not None:
        return cmap.decode(raw)
    return _decode_pdf_bytes_as_text(raw)


def _decode_hex_bytes(raw: bytes) -> bytes:
    parsed = _parse_hex_token_bytes(raw)
    return parsed if parsed is not None else b""


def _inline_image_expected_bytes(dict_bytes: bytes) -> int | None:
    """Return expected uncompressed inline-image payload byte length when unambiguous."""

    entries = _parse_top_level_dict(b"<<" + dict_bytes + b">>")
    if b"F" in entries or b"Filter" in entries:
        return None
    width = _dict_int(entries, b"W")
    if width is None:
        width = _dict_int(entries, b"Width")
    height = _dict_int(entries, b"H")
    if height is None:
        height = _dict_int(entries, b"Height")
    if width is None or height is None or width <= 0 or height <= 0:
        return None

    image_mask_raw = entries.get(b"IM") or entries.get(b"ImageMask")
    is_mask = image_mask_raw is not None and image_mask_raw.strip() == b"true"
    if is_mask:
        components = 1
        bpc = _dict_int(entries, b"BPC")
        if bpc is None:
            bpc = _dict_int(entries, b"BitsPerComponent")
        if bpc is None:
            bpc = 1
    else:
        cs_name = _dict_name(entries, b"CS")
        if cs_name is None:
            cs_name = _dict_name(entries, b"ColorSpace")
        if cs_name is None or cs_name not in _INLINE_IMAGE_COLOR_COMPONENTS:
            return None
        components = _INLINE_IMAGE_COLOR_COMPONENTS[cs_name]
        bpc = _dict_int(entries, b"BPC")
        if bpc is None:
            bpc = _dict_int(entries, b"BitsPerComponent")
        if bpc is None:
            return None
    if bpc not in (1, 2, 4, 8, 16):
        return None
    row_bytes = (width * bpc * components + 7) // 8
    return row_bytes * height


def _skip_inline_image(stream: bytes, pos: int) -> int:
    """Skip from immediately after ``BI`` through the matching ``EI`` operator."""

    length = len(stream)
    dict_start = pos
    id_start = length
    while pos < length:
        pos = _skip_ws_and_comments(stream, pos)
        if pos >= length:
            return length
        byte = stream[pos]
        if byte == 0x28:
            pos = _scan_literal_string(stream, pos)
        elif stream[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(stream, pos)
        elif byte == 0x3C:
            pos = _scan_hex_string(stream, pos)
        elif byte == 0x5B:
            pos = _scan_array(stream, pos)
        elif byte == 0x2F:
            pos = _scan_name(stream, pos)
        else:
            end = pos
            while (
                end < length
                and stream[end] not in _WHITESPACE_BYTES
                and stream[end] not in _DELIMITER_BYTES
            ):
                end += 1
            if end == pos:
                pos += 1
                continue
            word = stream[pos:end]
            if word == b"ID":
                id_start = pos
                pos = end
                break
            pos = end
    else:
        return length

    expected_len = _inline_image_expected_bytes(stream[dict_start:id_start])

    if stream[pos : pos + 2] == b"\r\n":
        pos += 2
    elif pos < length and stream[pos] in _WHITESPACE_BYTES:
        pos += 1

    if expected_len is not None and pos + expected_len <= length:
        after_data = pos + expected_len
        while after_data < length and stream[after_data] in _WHITESPACE_BYTES:
            after_data += 1
        if stream[after_data : after_data + 2] == b"EI":
            after_ei = after_data + 2
            if (
                after_ei >= length
                or stream[after_ei] in _WHITESPACE_BYTES
                or stream[after_ei] in _DELIMITER_BYTES
            ):
                return after_ei

    search = pos
    while search < length:
        ei_pos = stream.find(b"EI", search)
        if ei_pos == -1:
            return length
        before_ok = ei_pos == pos or stream[ei_pos - 1] in _WHITESPACE_BYTES
        after = ei_pos + 2
        after_ok = (
            after >= length
            or stream[after] in _WHITESPACE_BYTES
            or stream[after] in _DELIMITER_BYTES
        )
        if before_ok and after_ok:
            return after
        search = ei_pos + 2
    return length


def _tokenize_content_stream(
    stream: bytes,
    *,
    max_array_depth: int = _MAX_CONTENT_ARRAY_DEPTH,
) -> list[_Token]:
    """Tokenize a PDF content stream iteratively, skipping comments, dicts, and inline images."""

    root_tokens: list[_Token] = []
    array_stack: list[list[_Token]] = []
    current_tokens = root_tokens
    depth_exceeded = False
    length = len(stream)
    pos = 0
    while pos < length:
        pos = _skip_ws_and_comments(stream, pos)
        if pos >= length:
            break
        byte = stream[pos]
        if byte == 0x28:  # '(' literal string
            end = _scan_literal_string(stream, pos)
            inner = stream[pos + 1 : end - 1] if end > pos + 1 and stream[end - 1] == 0x29 else b""
            current_tokens.append(("bytes", _unescape_pdf_literal_bytes(inner)))
            pos = end
        elif stream[pos : pos + 2] == b"<<":
            pos = _scan_dictionary(stream, pos)
            current_tokens.append(("dict", None))
        elif byte == 0x3C:  # '<' hex string
            end = _scan_hex_string(stream, pos)
            inner = stream[pos + 1 : end - 1] if end > pos + 1 and stream[end - 1] == 0x3E else b""
            current_tokens.append(("bytes", _decode_hex_bytes(inner)))
            pos = end
        elif byte == 0x5B:  # '[' array
            if len(array_stack) >= max_array_depth:
                if not depth_exceeded:
                    depth_exceeded = True
                    _emit_pdf_diagnostic("array_depth_limit")
                pos = _scan_array(stream, pos)
                continue
            new_array: list[_Token] = []
            current_tokens.append(("array", new_array))
            array_stack.append(current_tokens)
            current_tokens = new_array
            pos += 1
        elif byte == 0x5D:  # ']' end of array
            if array_stack:
                current_tokens = array_stack.pop()
            pos += 1
        elif byte == 0x2F:  # '/Name'
            end = _scan_name(stream, pos)
            current_tokens.append(("name", _decode_pdf_name(stream[pos + 1 : end])))
            pos = end
        elif byte in (0x29, 0x3E, 0x7B, 0x7D):
            pos += 1
        else:
            end = pos
            while (
                end < length
                and stream[end] not in _WHITESPACE_BYTES
                and stream[end] not in _DELIMITER_BYTES
            ):
                end += 1
            word = stream[pos:end]
            pos = end
            if word == b"BI" and not array_stack:
                pos = _skip_inline_image(stream, pos)
                continue
            try:
                num = float(word)
            except ValueError:
                current_tokens.append(("op", word))
            else:
                if math.isfinite(num):
                    current_tokens.append(("num", num))
                else:
                    current_tokens.append(("op", word))
    return root_tokens


def _join_tj_array(elements: list[_Token], cmap: _ToUnicodeCMap | None = None) -> str:
    parts: list[str] = []
    for kind, value in elements:
        if kind == "bytes" and isinstance(value, bytes):
            parts.append(_decode_text_bytes(value, cmap))
        elif (
            kind == "num"
            and isinstance(value, float)
            and value <= _TJ_SPACE_THRESHOLD
            and parts
            and parts[-1]
            and not parts[-1][-1].isspace()
        ):
            parts.append(" ")
    return "".join(parts)


def _extract_rendered_text_from_stream(
    stream: bytes,
    *,
    objects: dict[int, _PdfObject],
    form_xobjects: dict[bytes, int],
    visited_forms: frozenset[int],
    font_cmaps: dict[bytes, _ToUnicodeCMap] | None = None,
    initial_cmap: _ToUnicodeCMap | None = None,
    initial_render_mode: int = 0,
    decode_compressed: bool = True,
    cmap_cache: dict[int, _ToUnicodeCMap | None] | None = None,
    budget: _ExtractionBudget | None = None,
    form_depth: int = 0,
) -> str:
    """Evaluate PDF text objects (``BT ... ET``) and visible text-showing operators."""

    active_budget = budget if budget is not None else _ExtractionBudget()
    if active_budget.exhausted:
        return ""
    tokens = _tokenize_content_stream(stream)
    resolved_fonts = font_cmaps if font_cmaps is not None else {}
    resolved_cache = cmap_cache if cmap_cache is not None else {}
    lines: list[str] = []
    current_line: list[str] = []
    operands: list[_Token] = []
    in_text = False
    render_mode = initial_render_mode
    current_cmap = initial_cmap
    gstate_stack: list[tuple[int, _ToUnicodeCMap | None]] = []
    last_tm_x: float | None = None
    last_tm_y: float | None = None

    def flush_line() -> None:
        if current_line:
            joined = "".join(current_line)
            if joined.strip():
                lines.append(joined)
            current_line.clear()

    def append_space_separator() -> None:
        if (
            current_line
            and current_line[-1]
            and not current_line[-1][-1].isspace()
            and active_budget.consume_chars(1)
        ):
            current_line.append(" ")

    def append_visible_text(piece: str) -> None:
        if not piece:
            return
        if not active_budget.consume_chars(len(piece)):
            return
        current_line.append(piece)

    for kind, value in tokens:
        if active_budget.exhausted:
            break
        if kind != "op":
            operands.append((kind, value))
            continue

        op = value
        if op == b"q":
            gstate_stack.append((render_mode, current_cmap))
        elif op == b"Q":
            if gstate_stack:
                render_mode, current_cmap = gstate_stack.pop()
        elif op == b"BT":
            in_text = True
            last_tm_x = None
            last_tm_y = None
        elif op == b"ET":
            in_text = False
            last_tm_x = None
            last_tm_y = None
            flush_line()
        elif op == b"Tf":
            if (
                len(operands) >= 2
                and operands[-2][0] == "name"
                and isinstance(operands[-2][1], bytes)
            ):
                current_cmap = resolved_fonts.get(operands[-2][1])
        elif op == b"Tr":
            if operands and operands[-1][0] == "num" and isinstance(operands[-1][1], float):
                candidate = operands[-1][1]
                if math.isfinite(candidate) and candidate.is_integer():
                    mode_int = int(candidate)
                    if mode_int in _VALID_TEXT_RENDER_MODES:
                        render_mode = mode_int
                    else:
                        active_budget.report_once("invalid_render_mode")
                else:
                    active_budget.report_once("invalid_render_mode")
            else:
                active_budget.report_once("invalid_render_mode")
        elif op in (b"Td", b"TD"):
            if (
                len(operands) >= 2
                and operands[-2][0] == "num"
                and operands[-1][0] == "num"
                and isinstance(operands[-2][1], float)
                and isinstance(operands[-1][1], float)
            ):
                dx = operands[-2][1]
                dy = operands[-1][1]
                if dy != 0.0:
                    flush_line()
                elif dx != 0.0:
                    append_space_separator()
            else:
                flush_line()
        elif op == b"Tm":
            if (
                len(operands) >= 6
                and operands[-2][0] == "num"
                and operands[-1][0] == "num"
                and isinstance(operands[-2][1], float)
                and isinstance(operands[-1][1], float)
            ):
                new_x = operands[-2][1]
                new_y = operands[-1][1]
                if last_tm_y is not None and abs(new_y - last_tm_y) > 1e-3:
                    flush_line()
                elif last_tm_x is not None and abs(new_x - last_tm_x) > 1e-3:
                    append_space_separator()
                last_tm_x = new_x
                last_tm_y = new_y
            else:
                flush_line()
        elif op == b"T*":
            flush_line()
        elif op == b"Tj":
            if (
                in_text
                and render_mode not in _INVISIBLE_TEXT_RENDER_MODES
                and operands
                and operands[-1][0] == "bytes"
                and isinstance(operands[-1][1], bytes)
            ):
                append_visible_text(_decode_text_bytes(operands[-1][1], current_cmap))
        elif op == b"'":
            flush_line()
            if (
                in_text
                and render_mode not in _INVISIBLE_TEXT_RENDER_MODES
                and operands
                and operands[-1][0] == "bytes"
                and isinstance(operands[-1][1], bytes)
            ):
                append_visible_text(_decode_text_bytes(operands[-1][1], current_cmap))
        elif op == b'"':
            flush_line()
            if (
                in_text
                and render_mode not in _INVISIBLE_TEXT_RENDER_MODES
                and len(operands) >= 3
                and operands[-1][0] == "bytes"
                and isinstance(operands[-1][1], bytes)
            ):
                append_visible_text(_decode_text_bytes(operands[-1][1], current_cmap))
        elif op == b"TJ":
            if (
                in_text
                and render_mode not in _INVISIBLE_TEXT_RENDER_MODES
                and operands
                and operands[-1][0] == "array"
                and isinstance(operands[-1][1], list)
            ):
                append_visible_text(_join_tj_array(operands[-1][1], current_cmap))
        elif (
            op == b"Do"
            and operands
            and operands[-1][0] == "name"
            and isinstance(operands[-1][1], bytes)
        ):
            form_num = form_xobjects.get(operands[-1][1])
            if form_num is not None and form_num not in visited_forms:
                form_obj = objects.get(form_num)
                if form_obj is not None and form_obj.raw_stream is not None:
                    if not active_budget.consume_form_expansion(form_depth + 1):
                        operands.clear()
                        if active_budget.exhausted:
                            break
                        continue
                    decoded_form = _decode_stream(
                        form_obj.dictionary,
                        form_obj.raw_stream,
                        decode_compressed=decode_compressed,
                        objects=objects,
                    )
                    if decoded_form is not None:
                        flush_line()
                        form_entries = _parse_top_level_dict(form_obj.dictionary)
                        if b"Resources" in form_entries:
                            nested_forms = _form_xobjects_from_dict(form_obj.dictionary, objects)
                            nested_fonts = _font_cmaps_from_dict(
                                form_obj.dictionary,
                                objects,
                                decode_compressed=decode_compressed,
                                cmap_cache=resolved_cache,
                            )
                        else:
                            nested_forms = form_xobjects
                            nested_fonts = resolved_fonts
                        nested_text = _extract_rendered_text_from_stream(
                            decoded_form,
                            objects=objects,
                            form_xobjects=nested_forms,
                            visited_forms=visited_forms | {form_num},
                            font_cmaps=nested_fonts,
                            initial_cmap=current_cmap,
                            initial_render_mode=render_mode,
                            decode_compressed=decode_compressed,
                            cmap_cache=resolved_cache,
                            budget=active_budget,
                            form_depth=form_depth + 1,
                        )
                        if nested_text:
                            lines.append(nested_text)
        operands.clear()

    flush_line()
    return "\n".join(lines)


class UnsupportedDocumentFormatError(ValueError):
    """Raised when a provider receives bytes outside its narrow format support."""


class PdfPrimaryExtractionProvider:
    """Extract canonical v1 fields from small text-bearing PDF bytes.

    This is intentionally narrow: it validates PDF framing and reads rendered
    text operands from decoded PDF page content streams. It is suitable for
    committed smoke fixtures and dependency-free classifier fallback, not
    production OCR or layout reconstruction.
    """

    _PATTERNS: tuple[tuple[str, str, float], ...] = (
        ("strategy.asset_class", r"strategy asset class\s*[:\-]\s*([^;\n]+)", 0.93),
        ("terms.management_fee", r"management fee\s*[:\-]\s*([0-9]+(?:\.[0-9]+)?%)", 0.91),
        ("performance.net_return_1y", r"net return 1y\s*[:\-]\s*([0-9.-]+%)", 0.88),
        ("operations.aum", r"aum\s*[:\-]\s*([^\r\n]+)", 0.72),
        ("team.key_person_risk", r"key person risk\s*[:\-]\s*([^;\n]+)", 0.50),
    )
    _PAGE_PATTERN = re.compile(r"\bpage\s+(?P<page>[0-9]+)\b", re.IGNORECASE)

    @property
    def name(self) -> str:
        return "pdf-primary"

    def extract(self, source_doc_id: str, content: bytes) -> ExtractedDocumentResult:
        if not self._is_supported_pdf(content):
            raise UnsupportedDocumentFormatError("pdf-primary only supports PDF bytes")

        text = self._extract_literal_text(content)
        fields: list[ExtractedField] = []
        for key, pattern, confidence in self._PATTERNS:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if not match:
                continue
            fields.append(
                ExtractedField(
                    key=key,
                    value=cap_categorical_field_value(key, match.group(1).strip().rstrip(".")),
                    confidence=confidence,
                    source_doc_id=source_doc_id,
                    source_page=self._source_page_for_match(text=text, match_start=match.start()),
                    method=self.name,
                    location=SourceLocation(
                        source_doc_id=source_doc_id,
                        source_page=self._source_page_for_match(
                            text=text,
                            match_start=match.start(),
                        ),
                    ),
                    snippet=match.group(0).strip(),
                    snippet_metadata=SnippetMetadata(
                        kind="regex-match",
                        char_start=match.start(),
                        char_end=match.end(),
                    ),
                )
            )

        result = ExtractedDocumentResult(
            source_doc_id=source_doc_id,
            fields=tuple(fields),
            provider_name=self.name,
        )
        validate_extracted_document_result(result)
        return result

    @classmethod
    def visible_text(cls, content: bytes) -> str:
        """Return rendered text from decoded PDF page content streams.

        Ignores PDF comments (``% ...``), non-page streams (e.g. metadata),
        dictionary operands, invisible text rendering modes (``3 Tr``/``7 Tr``),
        and strings outside ``BT ... ET`` text-showing operators.
        """

        if not cls._is_supported_pdf(content):
            return ""
        objects, root_obj_num = _parse_pdf_document(content)
        cmap_cache: dict[int, _ToUnicodeCMap | None] = {}
        budget = _ExtractionBudget()
        streams, _ = _page_content_streams(
            objects,
            root_obj_num=root_obj_num,
            cmap_cache=cmap_cache,
        )
        pages: list[str] = []
        for stream_bytes, form_xobjects, font_cmaps in streams:
            if budget.exhausted:
                break
            rendered = _extract_rendered_text_from_stream(
                stream_bytes,
                objects=objects,
                form_xobjects=form_xobjects,
                visited_forms=frozenset(),
                font_cmaps=font_cmaps,
                cmap_cache=cmap_cache,
                budget=budget,
            )
            if rendered.strip():
                pages.append(rendered)
        return "\n".join(pages)

    @classmethod
    def _extract_literal_text(cls, content: bytes) -> str:
        if not cls._is_supported_pdf(content):
            return ""
        objects, root_obj_num = _parse_pdf_document(content)
        cmap_cache: dict[int, _ToUnicodeCMap | None] = {}
        budget = _ExtractionBudget()
        streams, has_page_tree = _page_content_streams(
            objects,
            decode_compressed=False,
            root_obj_num=root_obj_num,
            cmap_cache=cmap_cache,
        )
        rendered_pages: list[str] = []
        for stream_bytes, form_xobjects, font_cmaps in streams:
            if budget.exhausted:
                break
            rendered = _extract_rendered_text_from_stream(
                stream_bytes,
                objects=objects,
                form_xobjects=form_xobjects,
                visited_forms=frozenset(),
                font_cmaps=font_cmaps,
                decode_compressed=False,
                cmap_cache=cmap_cache,
                budget=budget,
            )
            if rendered.strip():
                rendered_pages.append(rendered)
        if rendered_pages or has_page_tree:
            return "\n".join(rendered_pages)

        # Compatibility fallback for minimal synthetic PDF streams without a /Page tree or BT/ET.
        chunks: list[str] = []
        for stream_bytes, _, _ in streams:
            if budget.exhausted:
                break
            for kind, value in _tokenize_content_stream(stream_bytes):
                if budget.exhausted:
                    break
                if kind == "bytes" and isinstance(value, bytes):
                    decoded = _decode_pdf_bytes_as_text(value)
                    if decoded.strip() and budget.consume_chars(len(decoded)):
                        chunks.append(decoded)
                elif kind == "array" and isinstance(value, list):
                    joined = _join_tj_array(value)
                    if joined.strip() and budget.consume_chars(len(joined)):
                        chunks.append(joined)
        return "\n".join(chunks)

    @staticmethod
    def _is_supported_pdf(content: bytes) -> bool:
        if not content.startswith(b"%PDF-"):
            return False
        return b"%%EOF" in content

    @staticmethod
    def _decode_pdf_literal(raw: bytes) -> str:
        return _decode_pdf_bytes_as_text(_unescape_pdf_literal_bytes(raw))

    @classmethod
    def _source_page_for_match(cls, *, text: str, match_start: int) -> int:
        page = 0
        for match in cls._PAGE_PATTERN.finditer(text[:match_start]):
            page = int(match.group("page"))
        return page
