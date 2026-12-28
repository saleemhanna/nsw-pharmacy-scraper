from src.change_email import au_date, build_email, compare_names, group_stores, pending_changes
from src.mailer import recipients


def ch(reg, field, old, new, kind="modified", at="2026-12-27T19:31:29Z"):
    return {"detected_at": at, "change_type": kind, "registration_number": reg,
            "field_changed": field, "old_value": old, "new_value": new}


def row(reg, name, owners="", fi="", suburb="Guyra"):
    return {"registration_number": reg, "trading_name": name, "owners": owners, "financial_interests": fi,
            "address": "1 Main St", "suburb": suburb, "start_date": "2026-12-24"}


def test_one_entry_per_store_with_other_stores():
    current = [row("A", "Guyra Pharmacy", "New Pty Ltd", "Jo Bloggs"), row("B", "Other Pharmacy", "X", "JO BLOGGS")]
    stores = group_stores([ch("A", "owners", "Old Pty Ltd", "New Pty Ltd"),
                           ch("A", "financial_interests", "Al Smith", "Jo Bloggs"),
                           ch("A", "start_date", "2016-02-10", "2026-12-24")], current)
    assert len(stores) == 1 and stores[0]["kind"] == "owner"
    assert [r["registration_number"] for r in stores[0]["also"]["Jo Bloggs"]] == ["B"]
    subject, html, n = build_email([ch("A", "owners", "Old Pty Ltd", "New Pty Ltd")], current, "u", "28 Dec 2026")
    assert "1 ownership change" in subject and "Guyra Pharmacy" in html and "Old Pty Ltd" in html and n == 1


def test_trivial_edits_are_dropped():
    assert group_stores([ch("A", "suburb", "KANWAL", "Kanwal"),
                         ch("A", "financial_interests", "Bishwy Ghaly | M Deng", "Bishwy R Ghaly | M Deng")],
                        [row("A", "P")]) == []


def test_left_joined_stayed():
    assert compare_names("A One | B Two", "B Two | C Three") == (["A One"], ["C Three"], ["B Two"])
    assert compare_names("Kok Wah Ng", "Kok Wah Ng | Kok Weng Ng") == ([], ["Kok Weng Ng"], ["Kok Wah Ng"])


def test_chemist_warehouse_only_flagged_when_not_already_one():
    c = [ch("A", "owners", "Jo", "Pharmacy O2646 Pty Ltd")]
    assert group_stores(c, [row("A", "St Ives Pharmacy", "Pharmacy O2646 Pty Ltd")])[0]["cw"]
    assert not group_stores(c, [row("A", "Chemist Warehouse Belmore", "Pharmacy O2646 Pty Ltd")])[0]["cw"]


def test_added_removed_and_escaping():
    changes = [ch("N", "trading_name", "", "New <b> (X)", "added"), ch("R", "trading_name", "Epic (Y)", "", "removed")]
    subject, html, _ = build_email(changes, [row("N", "New <b>")], "u", "d")
    assert "1 new, 1 closed" in subject and "New &lt;b&gt;" in html and "Epic (Y)" in html


def test_first_email_covers_latest_batch_only():
    a, b = ch("A", "owners", "x", "y", at="2026-12-20"), ch("B", "owners", "x", "y", at="2026-12-27")
    assert pending_changes([a, b], "") == [b]
    assert pending_changes([a, b], "2026-12-19") == [a, b]
    assert pending_changes([a, b], "2026-12-27") == []


def test_several_recipients(monkeypatch):
    monkeypatch.setenv("EMAIL_TO", "a@example.com, b@example.com;\nc@example.com,")
    assert recipients() == ["a@example.com", "b@example.com", "c@example.com"]


def test_australian_dates():
    assert au_date("2026-12-24") == "24/12/2026" and au_date("") == ""
    _, html, _ = build_email([ch("A", "owners", "Old", "New")], [row("A", "P", "New")], "u", "28/12/2026")
    assert "24/12/2026" in html and "2026-12-24" not in html
