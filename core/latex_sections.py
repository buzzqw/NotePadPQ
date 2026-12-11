"""Spostamento di blocchi sezione nel sorgente LaTeX (structure drag&drop).

Logica pura e testabile: dato il testo e le sezioni ``(kind, title, line0)``
(come da ``latex_parser.extract_sections``), lo spostamento riguarda solo
sezioni **sorelle** (stesso livello, stesso scope padre): il blocco di una
sezione include le sue sottosezioni e va dalla sua riga alla riga della
prossima sezione sorella (o alla fine dello scope padre). È la semantica di
TeXstudio quando si trascina una voce nell'albero della struttura.
"""

from __future__ import annotations

SECTION_LEVELS = {
    "part": 1,
    "chapter": 2,
    "section": 3,
    "subsection": 4,
    "subsubsection": 5,
    "paragraph": 6,
    "subparagraph": 7,
}


def section_level(kind: str) -> int:
    return SECTION_LEVELS.get(kind.rstrip("*"), 0)


def sibling_scope(
    sections: list[tuple[str, str, int]],
    src_idx: int,
    line_count: int,
) -> tuple[int, int, list[int]] | None:
    """(scope_start_line, scope_end_line, sibling_indices) per `src_idx`.

    Lo scope è delimitato dalle sezioni di livello inferiore prima/dopo;
    le sorelle sono le sezioni contigue di pari livello in mezzo.
    None se `src_idx` non è una sezione valida.
    """
    if not (0 <= src_idx < len(sections)):
        return None
    level = section_level(sections[src_idx][0])
    if level == 0:
        return None
    scope_start_idx = 0
    for i in range(src_idx - 1, -1, -1):
        if section_level(sections[i][0]) < level:
            scope_start_idx = i + 1
            break
    scope_end_idx = len(sections)
    for i in range(src_idx + 1, len(sections)):
        if section_level(sections[i][0]) < level:
            scope_end_idx = i
            break
    siblings = [
        i for i in range(scope_start_idx, scope_end_idx)
        if section_level(sections[i][0]) == level
    ]
    if src_idx not in siblings:
        return None
    scope_start_line = sections[scope_start_idx][2] if scope_start_idx < len(sections) else line_count
    scope_end_line = (
        sections[scope_end_idx][2] if scope_end_idx < len(sections) else line_count)
    return scope_start_line, scope_end_line, siblings


def move_section_text(
    text: str,
    sections: list[tuple[str, str, int]],
    src_idx: int,
    dst_before_idx: int,
) -> tuple[str, int]:
    """Muove il blocco di `src_idx` prima di `dst_before_idx` (indice originale).

    `dst_before_idx` deve essere una sorella (o scope_end = dopo l'ultima
    sorella): valori fuori scope sono clampati allo scope. Restituisce
    (nuovo_testo, riga_0based_di_inizio_della_sezione_spostata).
    No-op se la destinazione coincide con la posizione attuale.
    """
    lines = text.splitlines(keepends=True)
    scope = sibling_scope(sections, src_idx, len(lines))
    if scope is None:
        return text, 0
    scope_start_line, scope_end_line, siblings = scope
    src_pos = siblings.index(src_idx)

    # Posizione tra le sorelle: quante sorelle hanno indice originale
    # minore di dst_before_idx (funziona anche se dst cade su una
    # sotto-sezione: conta come "dopo la sorella che la contiene").
    dst_pos = sum(1 for i in siblings if i < dst_before_idx)
    if dst_pos in (src_pos, src_pos + 1):
        return text, lines and sections[src_idx][2] or 0

    # Blocchi sorella contigui: [sibling_start, next_sibling_start|scope_end)
    starts = [sections[i][2] for i in siblings] + [scope_end_line]
    blocks = [lines[starts[k]:starts[k + 1]] for k in range(len(siblings))]

    order = list(range(len(blocks)))
    moved = order.pop(src_pos)
    adj = dst_pos - 1 if dst_pos > src_pos else dst_pos
    order.insert(adj, moved)

    prefix = lines[:starts[0]]
    suffix = lines[scope_end_line:]
    new_lines = list(prefix)
    new_start = None
    for idx in order:
        if idx == moved:
            new_start = len(new_lines)
        new_lines.extend(blocks[idx])
    new_lines.extend(suffix)
    return "".join(new_lines), (new_start if new_start is not None else sections[src_idx][2])
