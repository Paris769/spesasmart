"""Validazione GTIN per lo scanner, con le regole pertinenti di scraping/ean.py."""


def canonical_barcode(raw: str) -> str:
    code = raw.strip()
    if not code.isascii() or not code.isdigit() or len(code) not in (8, 12, 13, 14):
        raise ValueError("Barcode EAN/UPC non valido")
    total = sum(int(digit) * (3 if i % 2 == 0 else 1)
                for i, digit in enumerate(reversed(code[:-1])))
    if (10 - total % 10) % 10 != int(code[-1]):
        raise ValueError("Checksum barcode non valido")
    if len(code) == 14:
        if not code.startswith("0"):
            raise ValueError("Formato GTIN non supportato")
        code = code[1:]
    canonical = code.zfill(13)
    if canonical.startswith("2"):
        raise ValueError("Codice interno o a peso variabile non supportato")
    return canonical


def barcode_candidates(raw: str) -> list[str]:
    canonical = canonical_barcode(raw)
    candidates = {raw.strip(), canonical, "0" + canonical}
    if canonical.startswith("0"):
        candidates.add(canonical[1:])
    if canonical.startswith("00000"):
        candidates.add(canonical[5:])
    return sorted(candidates)
