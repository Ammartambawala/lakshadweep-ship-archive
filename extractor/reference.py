"""Reference data: ports and vessels, with the spellings seen in the sources.

Names in the sources are inconsistent ("L/Sea", "Lakshadweep Sea", "C/PANI",
"Cheriyapanii", "KDM", "Kadmath"). Everything is matched on a key made of the
letters only, so punctuation and spacing do not matter. Add a spelling here when
the validator reports an unknown port or vessel.
"""

from __future__ import annotations

import re

# code: (name, mainland?, aliases)
PORTS: dict[str, tuple[str, bool, list[str]]] = {
    "KOCHI": ("Kochi", True, ["KCH", "COK", "COCHIN", "KOCHIN", "ERNAKULAM", "KOCHI FWB", "COCHI", "KOCHI (NCC)"]),
    "BPR": ("Beypore", True, ["BEYPORE", "BEYP", "BYP"]),
    "MNG": ("Mangaluru", True, ["MANGALORE", "MANGALURU", "MLR"]),
    "KVT": ("Kavaratti", False, ["KAVARATTI", "KAVARATHI", "KAVARATI"]),
    "AGT": ("Agatti", False, ["AGATTI", "AGATHI", "AGATTHI", "AGATHY"]),
    "KDT": ("Kadmat", False, ["KADMAT", "KADMATH", "KDM", "KADAMATH", "KADMAT ISLAND"]),
    "AMN": ("Amini", False, ["AMINI", "AMENI"]),
    "AND": ("Androth", False, ["ANDROTH", "ANDROTT", "ANDROT", "ANDRETH"]),
    "KLP": ("Kalpeni", False, ["KALPENI", "KALPANI"]),
    "MCY": ("Minicoy", False, ["MINICOY", "MINICOI", "MCOY"]),
    "CHT": ("Chetlat", False, ["CHETLAT", "CHETLATH", "CHETHLATH", "CHETLATH ISLAND"]),
    "KLT": ("Kiltan", False, ["KILTAN", "KILTHAN", "KILTHAN ISLAND", "KLTN"]),
    "BTR": ("Bitra", False, ["BITRA"]),
    "BNG": ("Bangaram", False, ["BANGARAM"]),
    "SUH": ("Suheli", False, ["SUHELI"]),
}

# code: (display name, type, aliases)
VESSELS: dict[str, tuple[str, str, list[str]]] = {
    # Passenger ships
    "KAVARATTI": ("MV Kavaratti", "ship", ["KAVARATTI", "M V KAVARATTI"]),
    "ARABIAN_SEA": ("MV Arabian Sea", "ship", ["ARABIAN SEA", "A/SEA", "A SEA", "ASEA"]),
    "LAKSHADWEEP_SEA": ("MV Lakshadweep Sea", "ship", ["LAKSHADWEEP SEA", "L/SEA", "L SEA", "LSEA", "LAK SEA", "LAKSEA"]),
    "CORALS": ("MV Corals", "ship", ["CORALS", "CORAL"]),
    "LAGOONS": ("MV Lagoons", "ship", ["LAGOONS", "LAGOON", "LAGNS"]),
    "AMINDIVI": ("MV Amindivi", "ship", ["AMINDIVI"]),
    "MINICOY": ("MV Minicoy", "ship", ["MINICOY"]),
    "BHARAT_SEEMA": ("MV Bharat Seema", "ship", ["BHARAT SEEMA", "BHARATH SEEMA"]),
    # High speed craft
    "VALIYAPANI": ("HSC Valiyapani", "hsc", ["VALIYAPANI", "VALIYA PANI", "V/PANI", "VALIYAPANII"]),
    "CHERIYAPANI": ("HSC Cheriyapani", "hsc", ["CHERIYAPANI", "CHERIYA PANI", "C/PANI", "CHERIYAPANII", "CHERIYAPANNI"]),
    "PARALI": ("HSC Parali", "hsc", ["PARALI"]),
    "BLUE_MARLIN": ("HSC Blue Marlin", "hsc", ["BLUE MARLIN", "BLUE MARLINE", "BLUE M", "B/MARLIN"]),
    "BLACK_MARLIN": ("HSC Black Marlin", "hsc", ["BLACK MARLIN", "BLACK MARLINE", "BLACK M", "BL/MARLIN"]),
    "SKIP_JACK": ("HSC Skip Jack", "hsc", ["SKIP JACK", "SKIPJACK", "SKIP J"]),
    "PITTI": ("HSC Pitti", "hsc", ["PITTI"]),
    "BITRA_HSC": ("HSC Bitra", "hsc", []),
    "LAKSHADWEEP_HSC": ("HSC Lakshadweep", "hsc", []),
}

PREFIX_RE = re.compile(r"^(?:M\s*\.?\s*V\s*\.?|H\s*\.?\s*S\s*\.?\s*C\s*\.?|HSC|MV)\s+", re.I)


def key(s: str) -> str:
    return re.sub(r"[^A-Z]", "", s.upper())


def _build(table, with_code=True):
    out = {}
    for code, (name, _x, aliases) in table.items():
        for a in [code, name, *aliases]:
            out[key(a)] = code
            out[key(PREFIX_RE.sub("", a))] = code
    return out


_PORT_KEYS = _build(PORTS)
_VESSEL_KEYS = _build(VESSELS)


def port_code(name: str | None) -> str | None:
    if not name:
        return None
    k = key(name)
    if k in _PORT_KEYS:
        return _PORT_KEYS[k]
    # "KOCHI FWB", "AGT N-ENTRANCE": try the first word.
    first = key(re.split(r"[\s(/,.-]+", name.strip())[0])
    return _PORT_KEYS.get(first)


def vessel_code(name: str | None) -> str | None:
    if not name:
        return None
    stripped = PREFIX_RE.sub("", name.strip())
    for cand in (name, stripped):
        k = key(cand)
        if k in _VESSEL_KEYS:
            return _VESSEL_KEYS[k]
    return None


def is_mainland(code: str) -> bool:
    return PORTS.get(code, ("", False, []))[1]


def vessel_type(code: str) -> str | None:
    v = VESSELS.get(code)
    return v[1] if v else None


def prompt_reference() -> str:
    """Compact reference list included in every extraction prompt."""
    ports = "; ".join(f"{c} = {n}" + (f" (also {', '.join(a[:4])})" if a else "") for c, (n, _m, a) in PORTS.items())
    vessels = "; ".join(f"{n}" + (f" (also {', '.join(a[:4])})" if a else "") for _c, (n, _t, a) in VESSELS.items())
    return f"Port codes: {ports}.\nPassenger vessels: {vessels}."
