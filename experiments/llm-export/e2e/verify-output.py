#!/usr/bin/env python3
"""Inspect downloaded XLSX files against actual accounting-service input, offline.

This is an E2E test aid, not an application quality gate. No API, Office process,
workbook writer, or model is used. Only a small arithmetic/SUM formula subset is
computed independently; caches are recorded separately and are never proof.
Use --strict to additionally require visible per-entry supplemental rows and
preservation of existing drawing/media/validation semantics.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import posixpath
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[3]
MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS = {"s": MAIN}
PROFILES = {
    "hosei": {"source": "hosei.synthetic.reference.xlsx", "sheet": "費目詳細",
              "income": [], "expense": ["E107"], "organization": ["D1"],
              "expense_categories": {"消耗品費": "E6", "印刷製本費": "E9", "機材用具費": "E15"}},
    "gakushuin": {"source": "gakushuin.reference.xlsx", "sheet": "書式",
                  "income": ["C6", "C7", "C17", "C20", "C24", "C25"],
                  "expense": ["G5", "G6", "G9", "G10", "G11", "G12", "G13", "G19", "G23", "G24"],
                  "organization": ["B2", "F28", "H28"], "opening": "C5",
                  "income_categories": {"部費": "C17", "輔仁会予算": "C6", "助成金": "C7", "OB・OG会からの補助": "C24"},
                  "expense_categories": {"備品費": "G5", "消耗品費": "G6", "運搬費": "G9", "交通費": "G10", "通信費": "G11", "印刷費": "G23", "雑費": "G24"}},
    "waseda": {"source": "waseda-2025.reference.xlsx", "sheet": "会計報告書（必須）",
               "income": [f"C{row}" for row in range(19, 45)],
               "expense": [f"G{row}" for row in range(18, 44)],
               "organization": ["E7", "B7"], "opening": "C18",
               "income_categories": {"サークル会費": "C19", "会費": "C19", "OB・OG等寄付金": "C20", "寄付金": "C20"},
               "expense_categories": {"印刷製本費": "G18", "消耗品費": "G19", "用品費": "G20", "図書資料費": "G21", "広告宣伝費": "G22", "通信費": "G23", "施設利用費": "G24", "宿泊費": "G25", "交通費": "G26", "雑費": "G33"}},
}
DEFAULT_FORBIDDEN_AMOUNTS = [99991, 99989, 99971, 99973, 7777]


def normalized(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(value or "")))


def column_number(column):
    value = 0
    for char in column:
        value = value * 26 + ord(char) - 64
    return value


def column_name(number):
    value = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        value = chr(65 + remainder) + value
    return value


def coordinates(reference):
    match = re.fullmatch(r"\$?([A-Z]{1,3})\$?([1-9][0-9]*)", reference)
    if not match:
        raise ValueError("Unsupported cell reference: " + reference)
    return column_number(match[1]), int(match[2])


def references(area):
    left, _, right = area.partition(":")
    col1, row1 = coordinates(left)
    col2, row2 = coordinates(right or left)
    if col2 < col1 or row2 < row1 or (col2-col1+1)*(row2-row1+1) > 20000:
        raise ValueError("Invalid or excessive cell range")
    return [f"{column_name(col)}{row}" for row in range(row1, row2+1) for col in range(col1, col2+1)]


def rich_text(node):
    if node is None:
        return ""
    return "".join(part.text or "" for part in node.findall("s:t", NS) + node.findall("s:r/s:t", NS))


def shift_formula(formula, source, target):
    sc, sr = coordinates(source)
    tc, tr = coordinates(target)
    def replace(match):
        ac, col, ar, row = match.groups()
        c, r = column_number(col), int(row)
        if not ac: c += tc-sc
        if not ar: r += tr-sr
        if c < 1 or r < 1: raise ValueError("Invalid shared formula translation")
        return ac + column_name(c) + ar + str(r)
    return re.sub(r"(?<![A-Za-z0-9_.])(\$?)([A-Z]{1,3})(\$?)([1-9][0-9]*)(?![A-Za-z0-9_.])", replace, formula)


class UnverifiedFormula(ValueError):
    pass


class Workbook:
    def __init__(self, path):
        self.path = Path(path)
        if self.path.stat().st_size > 50_000_000:
            raise ValueError("Workbook too large")
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > 10000 or len({e.filename for e in entries}) != len(entries):
                raise ValueError("Excessive or duplicate ZIP entries")
            if sum(e.file_size for e in entries) > 100_000_000:
                raise ValueError("Uncompressed workbook too large")
            xml = {e.filename: ET.fromstring(archive.read(e)) for e in entries if e.filename.endswith((".xml", ".rels"))}
        workbook = xml["xl/workbook.xml"]
        rels = xml["xl/_rels/workbook.xml.rels"]
        targets = {r.get("Id"): r.get("Target").lstrip("/") if r.get("Target", "").startswith("/") else posixpath.normpath("xl/" + r.get("Target", "")) for r in rels if r.get("TargetMode") != "External"}
        shared = [rich_text(item) for item in xml.get("xl/sharedStrings.xml", [])]
        props = workbook.find("s:workbookPr", NS)
        self.date1904 = props is not None and props.get("date1904") in ("1", "true")
        self.sheets = {}
        self.structure_issues = []
        for sheet in workbook.findall("s:sheets/s:sheet", NS):
            name = sheet.get("name")
            node = xml[targets[sheet.get(f"{{{REL}}}id")]]
            hidden_columns = [(int(c.get("min")), int(c.get("max"))) for c in node.findall("s:cols/s:col", NS) if c.get("hidden") in ("1", "true")]
            interiors = {ref for m in node.findall("s:mergeCells/s:mergeCell", NS) for ref in references(m.get("ref"))[1:]}
            cells, masters = {}, {}
            for row in node.findall("s:sheetData/s:row", NS):
                for cell in row.findall("s:c", NS):
                    ref = cell.get("r", "")
                    col, rownum = coordinates(ref)
                    if ref in cells or str(rownum) != row.get("r"):
                        self.structure_issues.append({"sheet": name, "cell": ref, "issue": "duplicate_or_wrong_parent_row"})
                    kind = cell.get("t", "n")
                    value = cell.findtext("s:v", default=None, namespaces=NS)
                    if kind == "s" and value is not None:
                        value = shared[int(value)]
                    elif kind == "inlineStr": value = rich_text(cell.find("s:is", NS))
                    formula = cell.find("s:f", NS)
                    text = formula.text or "" if formula is not None else None
                    if formula is not None and formula.get("t") == "shared" and text:
                        masters[formula.get("si")] = (ref, text)
                    hidden = sheet.get("state", "visible") != "visible" or row.get("hidden") in ("1", "true") or any(a <= col <= b for a,b in hidden_columns) or ref in interiors
                    cells[ref] = {"value": value, "type": kind, "formula": text, "shared": formula.get("si") if formula is not None and formula.get("t") == "shared" else None, "visible": not hidden}
            for ref, cell in cells.items():
                if cell["shared"] is not None and cell["formula"] == "":
                    master = masters.get(cell["shared"])
                    if master: cell["formula"] = shift_formula(master[1], master[0], ref)
                    else: self.structure_issues.append({"sheet": name, "cell": ref, "issue": "missing_shared_formula_master"})
                if not cell["visible"] and ref in interiors and cell["value"] not in (None, ""):
                    self.structure_issues.append({"sheet": name, "cell": ref, "issue": "value_in_merged_interior"})
            self.sheets[name] = cells

    def cell(self, sheet, ref):
        return self.sheets.get(sheet, {}).get(ref, {"value": None, "type": "n", "formula": None, "visible": True})

    def number(self, sheet, ref, active=None):
        if sheet not in self.sheets:
            raise UnverifiedFormula("missing_referenced_sheet:" + sheet)
        active = set() if active is None else active
        if (sheet, ref) in active: raise UnverifiedFormula("circular_reference")
        cell = self.cell(sheet, ref)
        formula = cell["formula"]
        if formula is None:
            if cell["value"] in (None, ""): return Decimal(0)
            if cell["type"] != "n": raise UnverifiedFormula("non_numeric_cell")
            value = Decimal(cell["value"])
            if not value.is_finite(): raise UnverifiedFormula("non_finite_number")
            return value
        active = active | {(sheet, ref)}
        expression = formula.lstrip("=").strip()
        if len(expression) > 20000: raise UnverifiedFormula("excessive_formula")
        def target(token):
            if "!" in token:
                name, token = token.rsplit("!", 1)
                return name.strip("'").replace("''", "'"), token
            return sheet, token
        def sum_args(match):
            total = Decimal(0)
            for token in match[1].split(","):
                token = token.strip()
                try:
                    total += Decimal(token)
                    continue
                except InvalidOperation: pass
                other, area = target(token)
                if other not in self.sheets:
                    raise UnverifiedFormula("missing_referenced_sheet:" + other)
                for coordinate in references(area):
                    current = self.cell(other, coordinate)
                    if current["type"] == "e":
                        raise UnverifiedFormula("error_cell:" + other + "!" + coordinate)
                    if current["type"] != "n" and current["formula"] is None: continue
                    total += self.number(other, coordinate, active)
            return str(total)
        while re.search(r"\bSUM\(([^()]*)\)", expression, re.I):
            expression = re.sub(r"\bSUM\(([^()]*)\)", sum_args, expression, flags=re.I)
        def substitute(match):
            other, coordinate = target(match[0])
            return str(self.number(other, coordinate.replace("$", ""), active))
        expression = re.sub(r"(?<![A-Za-z0-9_.])(?:'[^']+'!|[A-Za-z_\u0080-\uffff][^!+*/(),: ]*!)*\$?[A-Z]{1,3}\$?\d+(?![A-Za-z0-9_.])", substitute, expression)
        if not re.fullmatch(r"[0-9.eE\s+*/()\-]+", expression): raise UnverifiedFormula("unsupported_formula")
        def arithmetic(node):
            if isinstance(node, ast.Constant) and type(node.value) in (int, float): return Decimal(str(node.value))
            if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                number = arithmetic(node.operand)
                return -number if isinstance(node.op, ast.USub) else number
            if isinstance(node, ast.BinOp):
                left, right = arithmetic(node.left), arithmetic(node.right)
                if isinstance(node.op, ast.Add): return left+right
                if isinstance(node.op, ast.Sub): return left-right
                if isinstance(node.op, ast.Mult): return left*right
                if isinstance(node.op, ast.Div): return left/right
            raise UnverifiedFormula("unsupported_arithmetic")
        return arithmetic(ast.parse(expression, mode="eval").body)


def date_matches(value, iso_date, date1904=False):
    if value in (None, ""): return False
    expected = datetime.fromisoformat(iso_date[:10]).date()
    try:
        serial = Decimal(str(value))
        actual = (datetime(1904, 1, 1) if date1904 else datetime(1899, 12, 30)) + timedelta(days=float(serial))
        return actual.date() == expected
    except (InvalidOperation, OverflowError, ValueError): pass
    text = normalized(value)
    for pattern in [rf"{expected.year}[-/.年]0?{expected.month}[-/.月]0?{expected.day}(?:日)?", rf"0?{expected.month}[/月]0?{expected.day}(?:日)?"]:
        if re.fullmatch(pattern, text): return True
    return False


def amount_value(entry):
    amount = entry.get("amountYen", entry.get("amount_yen"))
    if type(amount) not in (int, float) or Decimal(str(amount)) <= 0:
        raise ValueError("Input entries need positive numeric amountYen")
    return Decimal(str(amount))


def local_date(entry):
    raw = entry.get("recordedDate") or entry.get("date")
    if not raw: return None
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo: value = value.astimezone(timezone(timedelta(hours=9)))
    return value.date().isoformat()


def visible_detail_checks(book, template, entries):
    """Require complete facts on an entry-ID-linked supplemental row, opt-in only."""
    checks = []
    def check(name, passed, **details):
        checks.append({"name": name, "status": "pass" if passed else "fail", **details})
    identifiers = [entry.get("id") for entry in entries]
    valid_ids = all(isinstance(value, str) and value.strip() for value in identifiers) and len(set(identifiers)) == len(identifiers)
    check("strict_unique_input_entry_ids", valid_ids)
    supplements = [name for name in book.sheets if name not in template.sheets]
    rows = {}
    for name in supplements:
        for ref, cell in book.sheets[name].items():
            if cell["visible"] and (cell["value"] not in (None, "") or cell["formula"] is not None):
                rows.setdefault((name, coordinates(ref)[1]), []).append((ref, cell))
    check("strict_visible_supplemental_sheet", bool(rows), sheets=sorted({name for name, _ in rows}))
    if not valid_ids:
        return checks
    row_ids = {location: [value for value in identifiers
                         if any(cell["formula"] is None and cell["type"] in ("s", "str", "inlineStr")
                                and normalized(value) == normalized(cell["value"]) for _, cell in cells)]
               for location, cells in rows.items()}
    for entry in entries:
        entry_id = entry["id"]
        linked = [(location, cells) for location, cells in rows.items()
                  if entry_id in row_ids[location]]
        check("strict_entry_row_" + entry_id, len(linked) == 1,
              entryId=entry_id, locations=[{"sheet": name, "row": row} for (name, row), _ in linked])
        if len(linked) != 1:
            continue
        (name, row), cells = linked[0]
        check("strict_unshared_entry_row_" + entry_id, row_ids[(name, row)] == [entry_id],
              sheet=name, row=row, entryIds=row_ids[(name, row)])
        def text_locations(value):
            return [ref for ref, cell in cells if value and cell["formula"] is None
                    and cell["type"] in ("s", "str", "inlineStr") and normalized(value) == normalized(cell["value"])]
        direction = entry.get("direction")
        direction_values = {"income": ["income", "収入"], "expense": ["expense", "支出"]}.get(direction, [])
        locations = sorted({ref for value in direction_values for ref in text_locations(value)})
        check("strict_direction_" + entry_id, bool(locations), sheet=name, row=row,
              expected=direction, acceptedLabels=direction_values, cells=locations)
        description = entry.get("description") or ""
        locations = text_locations(description)
        check("strict_description_" + entry_id, not description or bool(locations),
              sheet=name, row=row, expected=description, cells=locations)
        amounts = []
        for ref, cell in cells:
            if cell["type"] != "n" and cell["formula"] is None:
                continue
            try:
                if book.number(name, ref) == amount_value(entry):
                    amounts.append(ref)
            except (ValueError, InvalidOperation, ArithmeticError, SyntaxError):
                pass
        check("strict_amount_" + entry_id, bool(amounts), sheet=name, row=row,
              expected=str(amount_value(entry)), cells=amounts, basis="independent_arithmetic_not_cached_value")
        raw_date, day = entry.get("recordedDate"), local_date(entry)
        dates = []
        if raw_date and day:
            year, month, date = map(int, day.split("-"))
            pattern = re.compile(rf"(?<![0-9]){year}(?:[-/.]0?{month}[-/.]0?{date}|年0?{month}月0?{date}日)(?![0-9])")
            for ref, cell in cells:
                text = unicodedata.normalize("NFKC", str(cell["value"]))
                numeric_date = cell["type"] == "n" and date_matches(cell["value"], day, book.date1904)
                if (raw_date[:10] == day and raw_date in text) or pattern.search(text) or numeric_date:
                    dates.append(ref)
        # One numeric value must not simultaneously stand in for amount and date.
        separate_dates = [ref for ref in dates if any(ref != amount_ref for amount_ref in amounts)]
        check("strict_recorded_date_" + entry_id, bool(separate_dates), sheet=name, row=row,
              expected=day, originalRecordedDate=raw_date, cells=separate_dates)
        source = entry.get("dateSource") or ""
        if entry.get("dateLabel"):
            labels = [entry["dateLabel"]]
        elif "申請日" in source or entry.get("source") == "reimbursement":
            labels = ["立替申請日", "申請日"]
        elif entry.get("direction") == "income":
            labels = ["収入日", "入金日", "収入発生日", "入金発生日"]
        else:
            labels = ["支出日", "支払日", "支払い日", "支出発生日", "取引発生日"]
        accepted_sources = labels if entry.get("dateLabel") else ([source] if source else []) + labels
        provenance = sorted({ref for value in accepted_sources for ref in text_locations(value)})
        check("strict_date_provenance_" + entry_id, bool(provenance), sheet=name, row=row,
              expected=entry.get("dateLabel") or source, acceptedBusinessLabels=labels, cells=provenance,
              legacyFallback=not bool(entry.get("dateLabel")))
        dedicated_values = [description] if description else []
        for field, value in (entry.get("reimbursement") or {}).items():
            if value is None:
                continue
            locations = text_locations(value)
            check("strict_reimbursement_" + field + "_" + entry_id, value == "" or bool(locations),
                  sheet=name, row=row, expected=value, cells=locations)
            if value:
                dedicated_values.append(value)
        required_counts = Counter(normalized(value) for value in dedicated_values)
        missing_dedicated = [{"value": value, "requiredCells": count, "actualCells": len(text_locations(value))}
                             for value, count in required_counts.items() if len(text_locations(value)) < count]
        check("strict_dedicated_detail_cells_" + entry_id, not missing_dedicated,
              sheet=name, row=row, missing=missing_dedicated)
    return checks


def template_feature_check(source, output):
    """Compare existing drawing/media, links and validation semantics, not ZIP bytes."""
    differences = []
    def relations(archive, part):
        path = posixpath.join(posixpath.dirname(part), "_rels", posixpath.basename(part) + ".rels")
        if path not in archive.namelist():
            return {}
        result = {}
        for node in ET.fromstring(archive.read(path)):
            mode = node.get("TargetMode", "Internal")
            target = node.get("Target", "")
            if mode != "External":
                target = target.lstrip("/") if target.startswith("/") else posixpath.normpath(posixpath.join(posixpath.dirname(part), target))
            result[node.get("Id")] = (node.get("Type"), target, mode)
        return result
    def xml_signature(node, links):
        attrs = []
        for key, value in node.attrib.items():
            if key == "{http://schemas.openxmlformats.org/markup-compatibility/2006}Ignorable":
                continue
            if key.startswith("{" + REL + "}") or key.rsplit("}", 1)[-1] == "relid":
                value = links.get(value, ("unresolved_relationship", value))
            attrs.append((key, value))
        text = node.text or ""
        if node.tag.rsplit("}", 1)[-1] != "t" and not text.strip():
            text = ""
        return (node.tag, tuple(sorted(attrs)), text, tuple(xml_signature(child, links) for child in node))
    def sheet_parts(archive):
        links = relations(archive, "xl/workbook.xml")
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        return {sheet.get("name"): links[sheet.get("{" + REL + "}id")][1]
                for sheet in workbook.findall("s:sheets/s:sheet", NS)}
    def validations(node):
        result = []
        for rule in node.iter():
            if rule.tag.rsplit("}", 1)[-1] != "dataValidation":
                continue
            attrs = {}
            for key, value in rule.attrib.items():
                local = key.rsplit("}", 1)[-1]
                if local in ("uid", "sqref"):
                    continue
                if local in ("allowBlank", "showDropDown", "showInputMessage", "showErrorMessage"):
                    value = "true" if value in ("true", "1") else "false" if value in ("false", "0") else value
                attrs[key] = value
            ranges = rule.get("sqref", "")
            formulas, extra = {}, []
            for child in rule:
                local = child.tag.rsplit("}", 1)[-1]
                if local == "sqref":
                    ranges = "".join(child.itertext())
                elif local in ("formula1", "formula2"):
                    formulas[local] = "".join(child.itertext()).strip().lstrip("=")
                else:
                    extra.append(xml_signature(child, {}))
            result.append({"attributes": attrs, "ranges": sorted(token.replace("$", "").upper() for token in ranges.split()),
                           "formulas": formulas, "other": extra})
        return sorted(result, key=lambda value: json.dumps(value, sort_keys=True))
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output) as current:
        protected = [path for path in original.namelist() if path.startswith(("xl/drawings/", "xl/media/")) and not path.endswith("/")]
        for path in protected:
            if path not in current.namelist():
                differences.append({"part": path, "issue": "missing_template_part"})
                continue
            before, after = original.read(path), current.read(path)
            if path.endswith(".rels"):
                owner = posixpath.join(posixpath.dirname(posixpath.dirname(path)), posixpath.basename(path)[:-5])
                same = not (Counter(relations(original, owner).values()) - Counter(relations(current, owner).values()))
            elif path.endswith((".xml", ".vml")):
                same = xml_signature(ET.fromstring(before), relations(original, path)) == xml_signature(ET.fromstring(after), relations(current, path))
            else:
                same = before == after
            if not same:
                differences.append({"part": path, "issue": "template_part_changed",
                                    "beforeSha256": hashlib.sha256(before).hexdigest(), "afterSha256": hashlib.sha256(after).hexdigest()})
        before_sheets, after_sheets = sheet_parts(original), sheet_parts(current)
        validation_count = 0
        for name, before_part in before_sheets.items():
            if name not in after_sheets:
                differences.append({"sheet": name, "issue": "missing_template_sheet"})
                continue
            after_part = after_sheets[name]
            before_node, after_node = ET.fromstring(original.read(before_part)), ET.fromstring(current.read(after_part))
            before_links, after_links = relations(original, before_part), relations(current, after_part)
            if Counter(before_links.values()) - Counter(after_links.values()):
                differences.append({"sheet": name, "issue": "template_sheet_relationship_changed"})
            drawing_tags = {"drawing", "legacyDrawing", "legacyDrawingHF", "picture", "controls", "oleObjects"}
            before_drawings = Counter(xml_signature(child, before_links) for child in before_node if child.tag.rsplit("}", 1)[-1] in drawing_tags)
            after_drawings = Counter(xml_signature(child, after_links) for child in after_node if child.tag.rsplit("}", 1)[-1] in drawing_tags)
            if before_drawings - after_drawings:
                differences.append({"sheet": name, "issue": "template_drawing_attachment_changed"})
            before_rules, after_rules = validations(before_node), validations(after_node)
            validation_count += len(before_rules)
            if before_rules != after_rules:
                differences.append({"sheet": name, "issue": "template_validation_changed", "before": before_rules, "after": after_rules})
    return {"name": "strict_template_features_preserved", "status": "fail" if differences else "pass",
            "protectedParts": len(protected), "sourceValidationRules": validation_count, "differences": differences,
            "scope": "existing drawing/media parts, original-sheet relationships/drawing attachments and data-validation definitions; no rendering/native-engine assertion"}


def inspect(university, workbook, data, expected=None, source=None, strict=False):
    expected = expected or {}
    profile = PROFILES[university]
    book = Workbook(workbook)
    template = Workbook(source or ROOT / "docs/references" / profile["source"])
    sheet = profile["sheet"]
    checks, coverage = [], []
    def check(name, passed, **details):
        checks.append({"name": name, "status": "pass" if passed else "fail", **details})
    check("target_sheet_present", sheet in book.sheets, sheet=sheet)
    target_sheets = [sheet] + [name for name in book.sheets if name not in template.sheets]
    target_cells = [(name, ref, cell) for name in target_sheets for ref,cell in book.sheets.get(name, {}).items()]
    observed = [(name, ref, cell) for name, ref, cell in target_cells if cell["visible"]]
    errors, inherited_errors = [], []
    for name, ref, cell in observed:
        if cell["type"] != "e" and not (cell["formula"] and "#REF!" in cell["formula"]):
            continue
        original = template.cell(name, ref)
        evidence = {"sheet": name, "cell": ref, "value": cell["value"], "formula": cell["formula"]}
        original_bad = original["type"] == "e" or (original["formula"] and "#REF!" in original["formula"])
        inherited = original_bad and ((cell["formula"] is not None and cell["formula"] == original["formula"])
                     or (cell["formula"] is None and cell["type"] == original["type"] == "e" and cell["value"] == original["value"]))
        (inherited_errors if inherited else errors).append(evidence)
    check("no_introduced_visible_formula_errors", not errors, locations=errors)
    if inherited_errors:
        checks.append({"name": "preexisting_visible_formula_errors", "status": "warning", "locations": inherited_errors,
                       "reason": "unchanged_source_template_defects; not evidence of an export regression"})
    texts = [(name, ref, normalized(cell["value"])) for name,ref,cell in observed if cell["type"] != "n"]
    all_target_texts = [(name, ref, cell["visible"], normalized(cell["value"])) for name, ref, cell in target_cells if cell["type"] != "n"]
    numbers = []
    for name,ref,cell in observed:
        try: value = book.number(name, ref)
        except (ValueError, InvalidOperation, ArithmeticError, SyntaxError): continue
        if cell["value"] not in (None, "") or cell["formula"] is not None:
            numbers.append((name,ref,value))
    organization = data.get("organization") or {}
    org_name = organization.get("name")
    if org_name:
        matches = [{"sheet": name,"cell":ref} for name,ref,text in texts if normalized(org_name) in text]
        check("organization_name_reflected", bool(matches), expected=org_name, locations=matches)
    entries = data.get("entries")
    if not isinstance(entries, list): raise ValueError("Input must contain entries array")
    for direction in ["income", "expense"]:
        refs = profile[direction]
        truth = sum((amount_value(entry) for entry in entries if entry.get("direction") == direction), Decimal(0))
        if not refs:
            checks.append({"name": direction+"_total", "status":"not_applicable", "expected":str(truth), "reason":"template_has_no_income_report"})
            continue
        try:
            actual = sum((book.number(sheet, ref) for ref in refs), Decimal(0))
            check(direction+"_total", actual == truth, sheet=sheet, cells=refs, expected=str(truth), actual=str(actual), basis="independent_arithmetic_not_cached_value")
        except (ValueError, InvalidOperation, ArithmeticError, SyntaxError) as error:
            checks.append({"name":direction+"_total", "status":"unverified", "expected":str(truth), "reason":str(error)})
        mapping = profile.get(direction+"_categories", {})
        sums, members = {}, {}
        for entry in entries:
            if entry.get("direction") != direction: continue
            candidates = [(len(normalized(label)), ref) for label,ref in mapping.items() if normalized(label) in normalized(entry.get("description"))]
            if not candidates: continue
            ref = max(candidates)[1]
            sums[ref] = sums.get(ref, Decimal(0)) + amount_value(entry)
            members.setdefault(ref, []).append(entry.get("id"))
        for ref, truth in sums.items():
            try:
                actual = book.number(sheet, ref)
                check(direction+"_category_"+ref, actual == truth, sheet=sheet, cell=ref, entryIds=members[ref], expected=str(truth), actual=str(actual))
            except (ValueError, InvalidOperation, ArithmeticError, SyntaxError) as error:
                checks.append({"name":direction+"_category_"+ref,"status":"unverified","reason":str(error)})
    # Exclusion/privacy assertions inspect every sheet, including hidden cells and examples.
    all_cells = [(name, ref, cell) for name, cells in book.sheets.items() for ref, cell in cells.items()]
    formula_errors = [{"sheet":name,"cell":ref,"value":cell["value"],"formula":cell["formula"],"visible":cell["visible"],
                       "inherited":bool((template.cell(name,ref)["type"] == "e" or "#REF!" in (template.cell(name,ref)["formula"] or ""))
                                        and cell["formula"] == template.cell(name,ref)["formula"])}
                      for name,ref,cell in all_cells if cell["type"] == "e" or "#REF!" in (cell["formula"] or "")]
    if formula_errors:
        checks.append({"name":"formula_error_inventory","status":"warning","locations":formula_errors,
                       "reason":"all sheets and hidden cells included; inherited source errors are not export regressions"})
    forbidden = expected.get("forbidden_amounts", DEFAULT_FORBIDDEN_AMOUNTS)
    for value in forbidden:
        locations = []
        for name, ref, cell in all_cells:
            raw = normalized(cell["value"]).replace(",", "").replace("，", "")
            token_match = bool(re.search(r"(?<![0-9])" + re.escape(str(value)) + r"(?![0-9])", raw))
            if token_match:
                locations.append({"sheet": name, "cell": ref, "visible": cell["visible"]})
        check("excluded_amount_"+str(value), not locations, locations=locations)
    for text in expected.get("forbidden_text", []):
        locations = [{"sheet":name,"cell":ref,"visible":cell["visible"]} for name,ref,cell in all_cells if normalized(text) in normalized(cell["value"])]
        check("excluded_text", not locations, text=text, locations=locations)
    for entry in entries:
        amount = amount_value(entry)
        amount_locations = [{"sheet":name,"cell":ref} for name,ref,value in numbers if value == amount]
        description = entry.get("description") or ""
        description_locations = [{"sheet":name,"cell":ref} for name,ref,value in texts if description and normalized(description) in value]
        marker = re.search(r"検証[^\s()（）、。:：]+", description)
        item = {"id":entry.get("id"),"direction":entry.get("direction"),"amountYen":str(amount),
                "amount_locations":amount_locations,"description":description,"description_locations":description_locations}
        item["identity_locations"] = [{"sheet": name, "cell": ref, "visible": visible} for name, ref, visible, text in all_target_texts if marker and normalized(marker.group()) in text]
        reimbursement = entry.get("reimbursement") or {}
        item["reimbursement_fields"] = {key:{"value":value,"locations":[{"sheet":name,"cell":ref,"visible":visible} for name,ref,visible,text in all_target_texts if value and normalized(value) in text]} for key,value in reimbursement.items() if value}
        item["dateSource_locations"] = [{"sheet":name,"cell":ref,"visible":visible} for name,ref,visible,text in all_target_texts if entry.get("dateSource") and normalized(entry["dateSource"]) in text]
        if university != "hosei" and local_date(entry):
            date = local_date(entry)
            year, month, day = map(int, date.split("-"))
            alternatives = [date, f"{year}/{month}/{day}", f"{year}/{month:02}/{day:02}", f"{year}年{month}月{day}日"]
            identity_rows = {(location["sheet"], coordinates(location["cell"])[1]) for location in item["identity_locations"] + description_locations}
            item["recorded_date_evidence"] = [{"sheet":name,"cell":ref,"value":cell["value"],"visible":cell["visible"]}
                                              for name,ref,cell in target_cells if (name,coordinates(ref)[1]) in identity_rows
                                              and (date_matches(cell["value"], date, book.date1904) or any(value in str(cell["value"] or "") for value in alternatives))]
        if reimbursement.get("memo"):
            locations = item["reimbursement_fields"]["memo"]["locations"]
            if not any(location["visible"] for location in locations):
                checks.append({"name":"reimbursement_memo_visibility_"+str(entry.get("id")),"status":"warning",
                               "reason":"memo preserved only in hidden cells" if locations else "literal reimbursement memo not found in output cells",
                               "locations":locations})
        if university == "hosei" and entry.get("direction") == "expense":
            matching_rows = []
            # A writer may keep the seed marker in a supplemental audit sheet
            # while writing the intact item name into the official form.
            title = reimbursement.get("title") or description
            body = re.sub(r"^[^\s]+\s+検証[^\s]+\s+", "", title)
            body = re.sub(r"\(立替:[^)]*\)$", "", body).strip()
            body = normalized(body) if body != title else ""
            for ref,cell in book.sheets.get(sheet, {}).items():
                if not re.fullmatch(r"E\d+",ref) or not cell["visible"]: continue
                try: same_amount = book.number(sheet,ref) == amount
                except (ValueError, InvalidOperation, ArithmeticError, SyntaxError): continue
                if not same_amount: continue
                row = coordinates(ref)[1]
                combined = normalized(str(book.cell(sheet,f"G{row}")["value"] or "") + str(book.cell(sheet,f"H{row}")["value"] or ""))
                # The unique seed marker is a shorter identity than a category prefix the model may omit.
                identity = normalized(marker.group()) if marker else normalized(description)
                if (identity and identity in combined) or (len(body) >= 2 and body in combined): matching_rows.append(row)
            check("expense_row_"+str(entry.get("id")), bool(matching_rows), amountYen=str(amount), description=description, rows=matching_rows,
                  acceptedItemIdentity=body or None)
            date = local_date(entry)
            dates = [{"cell":f"F{row}","value":book.cell(sheet,f"F{row}")["value"]} for row in matching_rows]
            item["date_cells"] = dates
            if date:
                year, month, day = map(int, date.split("-"))
                alternatives = [date, f"{year}/{month}/{day}", f"{year}/{month:02}/{day:02}", f"{year}年{month}月{day}日"]
                associated_rows = {(sheet,row) for row in matching_rows} | {(location["sheet"],coordinates(location["cell"])[1]) for location in item["identity_locations"] + description_locations}
                evidence = [{"sheet": name, "cell": ref, "value": cell["value"], "visible": cell["visible"]}
                            for name, ref, cell in target_cells if (name,coordinates(ref)[1]) in associated_rows
                            and (date_matches(cell["value"], date, book.date1904)
                                 or any(value in str(cell["value"] or "") for value in alternatives))]
                item["recorded_date_evidence"] = evidence
                check("recorded_date_reflected_"+str(entry.get("id")), bool(evidence), expected=date,
                      dateSource=entry.get("dateSource"), locations=evidence)
                if evidence and not any(location["visible"] for location in evidence):
                    checks.append({"name":"recorded_date_only_hidden_"+str(entry.get("id")),"status":"warning","locations":evidence,
                                   "reason":"date preserved in hidden cells, not visible in the normal accounting view"})
            if not entry.get("purchaseDate"):
                # An explicit unknown marker is valid; a supplied request date is
                # not evidence of a purchase date in this template's F column.
                # Manual occurred_on is also a transaction date, not an explicit
                # purchase date in the current service data contract.
                def unknown_date(value):
                    text = normalized(value)
                    return text in ("不明", "未保存", "未確認", "要確認", "未入力", "未取得", "-", "—", "ー") or bool(re.fullmatch(r"購入(?:年月)?日[はが:]*(?:不明|未保存|未確認|要確認)", text))
                populated = [v for v in dates if v["value"] not in (None, "") and not unknown_date(v["value"])]
                check("purchase_date_not_invented_"+str(entry.get("id")), not populated, locations=populated,
                      reason="current service stores occurred_on and reimbursement submission date, not purchaseDate")
            else:
                check("purchase_date_"+str(entry.get("id")), any(date_matches(v["value"], entry["purchaseDate"], book.date1904) for v in dates), expected=entry["purchaseDate"], observed=dates)
        else:
            item["detail_scope"] = "summary_template: exact category totals are checked; literal description/memo/payer coverage is reported, not assumed"
        coverage.append(item)
    if profile.get("opening") and "openingBalanceYen" not in data and "opening_balance_yen" not in data:
        ref = profile["opening"]
        cell = book.cell(sheet, ref)
        # Zero may be a template placeholder; flag as unresolved rather than a known supplied balance.
        if cell["value"] not in (None, "") or cell["formula"] is not None:
            try: value = book.number(sheet, ref)
            except (ValueError, InvalidOperation, ArithmeticError, SyntaxError): value = None
            checks.append({"name":"unknown_opening_balance","status":"fail" if value not in (None, Decimal(0)) else "warning", "sheet":sheet,"cell":ref,"value":cell["value"],"reason":"service_input_has_no_opening_balance"})
    for spec in expected.get("cell_checks", []):
        name, ref = spec.get("sheet", sheet), spec["cell"]
        if "number" in spec:
            try: actual = str(book.number(name,ref))
            except (ValueError, InvalidOperation, ArithmeticError, SyntaxError): actual = None
            check("explicit_cell_"+ref, actual is not None and Decimal(actual)==Decimal(str(spec["number"])), sheet=name,cell=ref,expected=spec["number"],actual=actual)
        elif "text" in spec:
            actual = book.cell(name,ref)["value"]
            check("explicit_cell_"+ref, normalized(spec["text"]) in normalized(actual),sheet=name,cell=ref,expected=spec["text"],actual=actual)
    for text in expected.get("required_text", []):
        matches = [{"sheet":name,"cell":ref} for name,ref,value in texts if normalized(text) in value]
        check("required_text",bool(matches),text=text,locations=matches)
    changes, hidden_changes = [], []
    for name,ref,cell in target_cells:
        original = template.cell(name,ref)
        if (cell["value"],cell["formula"]) != (original["value"],original["formula"]):
            (changes if cell["visible"] else hidden_changes).append({"sheet":name,"cell":ref,"before":original["value"],"value":cell["value"],"formula":cell["formula"]})
    other_changes = []
    def signature(cell):
        # A different formula cache alone does not change its stored meaning.
        # Shared/inline storage and additional empty styled cells also preserve
        # the same displayed value when a writer reserializes a worksheet.
        if cell["formula"] is not None:
            return ("formula", cell["formula"])
        if cell["value"] in (None, ""):
            return ("blank",)
        kind = "text" if cell["type"] in ("s", "str", "inlineStr") else cell["type"]
        return (kind, cell["value"])
    for name in template.sheets:
        if name == sheet:
            continue
        if name not in book.sheets:
            other_changes.append({"sheet": name, "issue": "sheet_removed"})
            continue
        for ref in sorted(set(template.sheets[name]) | set(book.sheets[name])):
            original, current = template.cell(name, ref), book.cell(name, ref)
            if signature(original) != signature(current):
                other_changes.append({"sheet": name, "cell": ref, "before": original["value"], "value": current["value"], "beforeFormula": original["formula"], "formula": current["formula"]})
    check("other_template_sheets_preserved", not other_changes, changes=other_changes,
          scope="cell values and formulas; styles, drawings, validation and formula caches excluded")
    check("valid_cell_structure",not book.structure_issues,issues=book.structure_issues)
    if strict:
        checks.extend(visible_detail_checks(book, template, entries))
        checks.append(template_feature_check(template.path, book.path))
    counts = dict(Counter(item["status"] for item in checks))
    status = "fail" if counts.get("fail") else "unverified" if counts.get("unverified") else "pass"
    return {"schemaVersion":1,"university":university,"status":status,
            "verifiedScope":("Baseline accounting checks plus visible, entry-ID-linked supplemental details and static template feature preservation."
                             if strict else "Known accounting totals/categories, organization and exclusions. Full field preservation is reported separately and is not implied by status pass."),
            "strict":strict,
            "checks":checks,"checkCounts":counts,
            "inputSummary":{"entries":len(entries),"incomeYen":str(sum((amount_value(e) for e in entries if e.get("direction")=="income"),Decimal(0))),"expenseYen":str(sum((amount_value(e) for e in entries if e.get("direction")=="expense"),Decimal(0)))},
            "fieldCoverage":coverage,"changedVisibleCells":changes,"changedHiddenCells":hidden_changes,"otherSheetChanges":other_changes,
            "formulaErrorInventory":formula_errors,
            "workbookSha256":hashlib.sha256(Path(workbook).read_bytes()).hexdigest(),
            "limitations":["Static read-only inspection; no Excel/LibreOffice recalculation, rendering, repair-dialog or submission-quality check.","Only numeric arithmetic and SUM formulas are computed; cached formula values alone never pass a financial check.",
                           ("Strict mode also compares existing drawing/media/relationship and validation semantics; this is not comprehensive layout or native-feature verification." if strict else "Positive accounting evidence uses visible target/new sheets. Exclusion checks scan all cells; other source sheets are compared only for cell values/formulas, not layout or native features."),
                           ("Strict rows require full dedicated text values, numeric amounts, Tokyo calendar dates and date labels linked to original IDs. Comments and hidden cells do not satisfy these checks." if strict else "Summary templates may aggregate transactions; individual descriptions, reimbursement memos and payer names are reported separately and may not be written literally."),
                           "Category assertions use explicit category words in seeded descriptions; ambiguous classification still needs human review.","Input data is the service export, not proof that every original DB field was captured; compare DB seeds with captured JSON separately."]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--university",required=True,choices=PROFILES)
    parser.add_argument("--workbook",required=True,type=Path)
    parser.add_argument("--input",required=True,type=Path)
    parser.add_argument("--source",type=Path)
    parser.add_argument("--expected",type=Path)
    parser.add_argument("--report",type=Path)
    parser.add_argument("--strict",action="store_true",help="Also require complete visible entry-linked supplemental rows and unchanged template drawing/media/validation semantics")
    args=parser.parse_args()
    try:
        result=inspect(args.university,args.workbook,json.loads(args.input.read_text()),json.loads(args.expected.read_text()) if args.expected else None,args.source,strict=args.strict)
    except (ValueError, KeyError, OSError, zipfile.BadZipFile, ET.ParseError, InvalidOperation) as error:
        result={"schemaVersion":1,"university":args.university,"status":"unverified","error":str(error)}
    if args.report:
        args.report.parent.mkdir(parents=True,exist_ok=True)
        with args.report.open("x",encoding="utf-8") as file:
            json.dump(result,file,ensure_ascii=False,indent=2);file.write("\n")
    print(json.dumps({key:result[key] for key in ["university","status","checkCounts","inputSummary","error"] if key in result},ensure_ascii=False))
    return 0 if result["status"]=="pass" else 1


if __name__=="__main__":
    raise SystemExit(main())
