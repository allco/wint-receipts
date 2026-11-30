from datetime import date

from wint_receipts.core import checks
from wint_receipts.core.duplicates import find_duplicates
from wint_receipts.core.models import PageKind, PageState, ReceiptDraft, Recognition


def page(index, kind=PageKind.RECEIPT, amount=174.0, day=date(2026, 11, 14), org="556651-4583",
         supplier="Weindels Konditori", deleted=False):
    rec = Recognition(page_kind=kind, date=day.isoformat(), total=amount, currency="SEK",
                      supplier_name=supplier, supplier_org_number=org)
    return PageState(index=index, recognition=rec, deleted=deleted,
                     draft=ReceiptDraft(date=day, amount=amount, currency="SEK", supplier_name=supplier, pages=[index]))


def test_payment_slip_is_the_duplicate_of_its_receipt():
    pages = [page(0, amount=50), page(1, PageKind.PAYMENT_SLIP), page(2), page(3, amount=99)]
    assert find_duplicates(pages) == {1: 2}


def test_receipt_scanned_twice_keeps_the_first():
    assert find_duplicates([page(0), page(1, org=None, supplier="WEINDELS KONDITORI AB")]) == {1: 0}


def test_different_purchases_are_not_duplicates():
    assert find_duplicates([page(0), page(1, amount=175.0)]) == {}
    assert find_duplicates([page(0), page(1, day=date(2026, 11, 15))]) == {}
    assert find_duplicates([page(0), page(1, org="556000-0000")]) == {}
    assert find_duplicates([page(0), page(1, org=None, supplier="Mr Wok")]) == {}
    assert find_duplicates([page(0), page(1, deleted=True)]) == {}
    assert find_duplicates([page(0), page(1, PageKind.BACK_SIDE)]) == {}


def test_a_lone_payment_slip_warns_about_vat():
    p = page(0, PageKind.PAYMENT_SLIP)
    issues = checks.check(p.draft, None, p.recognition)
    assert any("payment slip" in i.message and i.level is checks.Level.WARNING for i in issues)
