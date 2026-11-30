"""Pages of one PDF that show the same purchase: a card payment slip next to its receipt, or a
receipt scanned twice. The receipt (or the first scan) is kept; the other page is the duplicate."""
from __future__ import annotations

from .learnings import org_key, supplier_key
from .models import PageKind, PageState

KINDS = (PageKind.RECEIPT, PageKind.PAYMENT_SLIP)


def same_purchase(a: PageState, b: PageState) -> bool:
    da, db = a.draft, b.draft
    if da is None or db is None or not da.date or da.date != db.date:
        return False
    if da.amount is None or db.amount is None or abs(da.amount - db.amount) > 0.005:
        return False
    if (da.currency or "SEK") != (db.currency or "SEK"):
        return False
    org_a = org_key(a.recognition.supplier_org_number if a.recognition else None)
    org_b = org_key(b.recognition.supplier_org_number if b.recognition else None)
    if org_a and org_b:
        return org_a == org_b
    name_a, name_b = supplier_key(da.supplier_name), supplier_key(db.supplier_name)
    if name_a and name_b:
        return name_a in name_b or name_b in name_a
    return True


def find_duplicates(pages: list[PageState]) -> dict[int, int]:
    """{index of a duplicate page: index of the page it duplicates}."""
    candidates = [p for p in pages if not p.deleted and p.draft is not None and p.recognition is not None
                  and p.recognition.page_kind in KINDS]
    out: dict[int, int] = {}
    for i, a in enumerate(candidates):
        for b in candidates[i + 1:]:
            if a.index in out or b.index in out or not same_purchase(a, b):
                continue
            a_slip = a.recognition.page_kind is PageKind.PAYMENT_SLIP
            b_slip = b.recognition.page_kind is PageKind.PAYMENT_SLIP
            if a_slip and not b_slip:
                out[a.index] = b.index
            else:
                out[b.index] = a.index
    return out
