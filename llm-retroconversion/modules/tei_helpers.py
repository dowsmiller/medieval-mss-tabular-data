from __future__ import annotations

import re

from lxml import etree


TEI_NS = "http://www.tei-c.org/ns/1.0"
XML_NS = "http://www.w3.org/XML/1998/namespace"


def local_name(element: etree._Element) -> str:
    return etree.QName(element).localname if isinstance(element.tag, str) else ""


def namespace(element: etree._Element) -> str | None:
    return etree.QName(element).namespace if isinstance(element.tag, str) else None


def expected_locus_coordinates(locus: etree._Element) -> dict[str, str] | None:
    text = "".join(locus.itertext()).strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1].strip()
    match = re.fullmatch(
        r"(?:fols?\.?|ff?\.?)\s*([^\s,;()\-–—]+)"
        r"(?:\s*[-–—]\s*([^\s,;()\-–—]+))?",
        text,
        re.IGNORECASE,
    )
    if match is None:
        return None

    foliation = next(
        (
            ancestor
            for ancestor in locus.iterancestors()
            if local_name(ancestor) == "foliation"
            and namespace(ancestor) == TEI_NS
        ),
        None,
    )
    c_is_100 = foliation is not None and re.search(
        r"\bC\b[^.;:]{0,40}\b100\b",
        "".join(foliation.itertext()),
        re.IGNORECASE,
    )

    def normalize(value: str) -> str | None:
        c_number = re.fullmatch(r"C(\d+)", value, re.IGNORECASE)
        if c_number is None:
            return value
        if not c_is_100:
            return None
        return str(100 + int(c_number.group(1)))

    start = normalize(match.group(1))
    end = match.group(2)
    if start is None:
        return None
    if end is None:
        end = start
    elif len(end) == 1 and end.lower() in {"r", "v"}:
        abbreviated = re.fullmatch(r"(\d+)[rv]", start, re.IGNORECASE)
        if abbreviated:
            end = f"{abbreviated.group(1)}{end}"
    else:
        end = normalize(end)
    if end is None:
        return None
    return {"from": start, "to": end}
