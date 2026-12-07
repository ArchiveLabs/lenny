"""Archive hides a book and keeps everything; delete removes the book and its history.

Archive is the reversible choice: patrons can no longer find, read or borrow the book,
but its files, row, loans and members-only reads stay, and restore brings it back.
Delete is for good: files, row, loans and reads all go.
These tests run on the real (SQLite) schema, not mocks, because what matters is
what the database keeps.
"""

import os
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

os.environ.setdefault("TESTING", "true")
os.environ.setdefault("LENNY_SEED", "test-seed-for-unit-tests-only-32b!")

NOW = datetime.now(timezone.utc)
HDRS = {"X-Admin-Internal-Secret": "x", "Authorization": "Bearer t"}


@pytest.fixture
def library():
    """Book 101 (borrowable) with an active loan, a past loan and a members-only read;
    book 102 untouched beside it."""
    from lenny.core.db import Base, engine, session
    from lenny.core.models import FormatEnum, Item, Loan, SubscriptionRead
    Base.metadata.create_all(engine)
    session.remove()
    book = Item(openlibrary_edition=101, formats=FormatEnum.EPUB, encrypted=True, loan_duration_days=3)
    other = Item(openlibrary_edition=102, formats=FormatEnum.EPUB)
    session.add_all([book, other]); session.commit()
    active = Loan(item_id=book.id, patron_email_hash="a" * 64, due_date=NOW + timedelta(days=7))
    past = Loan(item_id=book.id, patron_email_hash="b" * 64, due_date=NOW - timedelta(days=3),
                returned_at=NOW - timedelta(days=5))
    read = SubscriptionRead(item_id=book.id, patron_email_hash="c" * 64, device_class="desktop",
                            day=date.today(), opens=2, first_seen=NOW, last_seen=NOW)
    session.add_all([active, past, read]); session.commit()
    yield session, book, other, active, past
    session.rollback()
    for model in (SubscriptionRead, Loan, Item):
        session.query(model).delete()
    session.commit()
    session.remove()


def archive(olid):
    from lenny.core.api import LennyAPI
    with patch("lenny.core.api.s3") as s3:
        LennyAPI.archive(olid)
    return s3


def delete(olid):
    from lenny.core.api import LennyAPI
    with patch("lenny.core.api.s3") as s3:
        s3.get_keys.return_value = [f"{olid}.epub", f"{olid}0.epub"]
        LennyAPI.delete(olid)
    return s3


# --- archive ---------------------------------------------------------------------------

def test_archive_keeps_files_row_loans_and_reads_and_returns_the_active_loan(library):
    from lenny.core.models import Item, Loan, SubscriptionRead
    session, book, other, active, past = library
    past_returned = past.returned_at
    s3 = archive(101)

    session.expire_all()
    row = session.get(Item, book.id)
    assert row is not None and row.archived_at is not None
    assert (row.encrypted, row.loan_duration_days) == (True, 3)            # settings untouched
    assert session.query(Loan).filter(Loan.item_id == book.id).count() == 2
    assert session.get(Loan, active.id).returned_at is not None            # patron no longer holds it
    assert session.get(Loan, past.id).returned_at.replace(tzinfo=None) == past_returned.replace(tzinfo=None)
    assert session.query(SubscriptionRead).filter(SubscriptionRead.item_id == book.id).count() == 1
    s3.delete_object.assert_not_called()                                   # the book's files stay
    assert session.get(Item, other.id).archived_at is None


def test_an_archived_book_is_gone_for_patrons_and_catalog_counts_but_listed_as_archived(library):
    from lenny.core.models import Item
    from lenny.routes.admin_dashboard import _books
    archive(101)

    assert Item.exists(101) is None and Item.exists(102) is not None
    assert [i.openlibrary_edition for i in Item.get_many()] == [102]
    assert Item.count() == 1 and set(Item.get_all()) == {102}
    assert _books()["total"] == 1
    assert [i.openlibrary_edition for i in Item.get_many(archived=True)] == [101]
    assert set(Item.get_all(archived=True)) == {101} and set(Item.get_all(archived=None)) == {101, 102}


def test_an_archived_book_still_holds_its_edition_for_imports_and_preload(library):
    """Bulk import and preload treat it as held, so they never try to add it twice."""
    from lenny.core.bulk_import.batches import existing_olids
    from lenny.core.preload.service import existing_among
    archive(101)
    assert existing_olids([101, 102]) == [101, 102]
    assert existing_among([101, 102]) == {101, 102}


def test_the_admin_loan_list_keeps_the_loans_and_says_the_book_is_archived(library):
    from lenny.core import admin_loans
    archive(101)

    with patch.object(admin_loans, "_resolve_titles", return_value={101: "Archived Book", 102: "Other"}):
        rows, total = admin_loans.query_loans_for_admin(status="all")
    assert total == 2
    assert {r["book_title"] for r in rows} == {"Archived Book"}
    assert all(r["book_archived"] for r in rows)
    assert all(r["status"] != "active" for r in rows)


def test_members_only_read_stats_keep_the_book_and_mark_it_archived(library):
    from lenny.routes.subscriptions import _book_stats
    archive(101)
    with patch("lenny.routes.subscriptions.LennyAPI._enrich_items", return_value={}):
        out = _book_stats(date.today() - timedelta(days=1), date.today(), 1, 25, "opens")
    assert out["total"] == 1
    assert out["items"][0]["olid"] == "OL101M" and out["items"][0]["archived"] is True


def test_archiving_twice_is_not_found(library):
    from lenny.core.api import LennyAPI
    from lenny.core.exceptions import ItemNotFoundError
    archive(101)
    with pytest.raises(ItemNotFoundError):
        LennyAPI.archive(101)


def test_a_borrow_holding_the_book_from_before_the_archive_is_refused(library):
    """A request loaded the book, then an admin archived it before the borrow took its lock."""
    from lenny.core.exceptions import ItemNotFoundError
    from lenny.core.models import Item, Loan
    session, book, *_ = library
    stale = Item.exists(101)
    archive(101)
    with pytest.raises(ItemNotFoundError):
        stale.borrow("new-patron@example.org")
    assert session.query(Loan).filter(Loan.item_id == book.id, Loan.returned_at.is_(None)).count() == 0


def test_adding_an_archived_book_is_refused_with_restore_it_instead(library):
    from lenny.core.api import LennyAPI
    from lenny.core.exceptions import ItemExistsError
    from lenny.core.models import Item
    session, *_ = library
    archive(101)
    with patch.object(LennyAPI, "upload_files", return_value=1) as upload, \
         pytest.raises(ItemExistsError, match="archived. Restore it instead"):
        LennyAPI.add(101, files=[])
    upload.assert_not_called()                                            # nothing written to S3
    assert session.query(Item).filter(Item.openlibrary_edition == 101).count() == 1


def test_moving_a_book_onto_an_archived_books_edition_is_refused(library):
    from lenny.core.api import LennyAPI
    from lenny.core.exceptions import ItemExistsError
    archive(101)
    with patch("lenny.core.api.s3"), pytest.raises(ItemExistsError, match="archived"):
        LennyAPI.rename_item(102, 101)


def test_adding_a_live_book_again_is_still_refused(library):
    from lenny.core.api import LennyAPI
    from lenny.core.exceptions import ItemExistsError
    with patch.object(LennyAPI, "upload_files", return_value=1), \
         pytest.raises(ItemExistsError, match="already exists"):
        LennyAPI.add(102, files=[])


# --- restore ---------------------------------------------------------------------------

def test_restore_brings_the_book_back_as_it_was(library):
    from lenny.core.api import LennyAPI
    from lenny.core.models import Item, Loan
    session, book, *_ = library
    archive(101)
    LennyAPI.restore(101)

    session.expire_all()
    item = Item.exists(101)
    assert item.id == book.id and item.archived_at is None
    assert (item.encrypted, item.loan_duration_days) == (True, 3)
    assert session.query(Loan).filter(Loan.item_id == book.id).count() == 2
    assert item.borrow("new-patron@example.org").item_id == book.id      # lendable again


def test_restoring_a_live_or_unknown_book_is_not_found(library):
    from lenny.core.api import LennyAPI
    from lenny.core.exceptions import ItemNotFoundError
    for olid in (102, 999):
        with pytest.raises(ItemNotFoundError):
            LennyAPI.restore(olid)


# --- delete ----------------------------------------------------------------------------

def test_delete_removes_the_book_its_loans_its_reads_and_only_its_files(library):
    from lenny.core.models import Item, Loan, SubscriptionRead
    session, book, other, *_ = library
    s3 = delete(101)

    session.expire_all()
    assert session.query(Item).filter(Item.openlibrary_edition == 101).count() == 0
    assert session.query(Loan).filter(Loan.item_id == book.id).count() == 0
    assert session.query(SubscriptionRead).filter(SubscriptionRead.item_id == book.id).count() == 0
    # Only this book's file goes, never 1010's (an Open Library id it is a prefix of).
    assert [c.kwargs["Key"] for c in s3.delete_object.call_args_list] == ["101.epub"]
    assert session.get(Item, other.id) is not None


def test_an_archived_book_can_be_deleted_for_good_and_then_added_again(library):
    from lenny.core.api import LennyAPI
    from lenny.core.models import Item, Loan
    session, book, *_ = library
    archive(101)
    delete(101)
    assert Item.held(101) is None
    assert session.query(Loan).filter(Loan.item_id == book.id).count() == 0

    with patch.object(LennyAPI, "upload_files", return_value=1):
        item = LennyAPI.add(101, files=[])
    assert Item.exists(101).id == item.id


def test_deleting_twice_is_not_found(library):
    from lenny.core.api import LennyAPI
    from lenny.core.exceptions import ItemNotFoundError
    delete(101)
    with pytest.raises(ItemNotFoundError):
        LennyAPI.delete(101)


# --- routes ----------------------------------------------------------------------------

@pytest.fixture
def admin():
    from fastapi.testclient import TestClient
    from lenny.app import app
    with patch("lenny.routes.api.auth.verify_admin_internal_secret", return_value=True), \
         patch("lenny.routes.api.auth.verify_admin_token", return_value=True), \
         patch("lenny.core.api.s3") as s3:
        s3.get_keys.return_value = []
        yield TestClient(app)


def test_archive_and_restore_routes_report_each_book(library, admin):
    r = admin.post("/v1/api/admin/items/archive", json={"book_ids": ["OL101M", "999", "nope"]}, headers=HDRS)
    assert r.status_code == 200
    assert r.json() == {"archived": [101], "not_found": [999], "failed": {}, "invalid": ["nope"]}

    # Patrons lose it while it is archived.
    assert admin.get("/v1/api/items/101/access?files=1").status_code == 403   # nginx serves no file
    assert admin.get("/v1/api/items/101/read", follow_redirects=False).status_code == 404

    r = admin.post("/v1/api/admin/items/restore", json={"book_ids": ["101", "102"]}, headers=HDRS)
    assert r.json()["restored"] == [101] and r.json()["not_found"] == [102]
    assert admin.get("/v1/api/items/101/read", follow_redirects=False).status_code != 404


def test_admin_item_list_shows_archived_books_only_when_asked(library, admin):
    from lenny.core.api import LennyAPI
    archive(101)
    with patch.object(LennyAPI, "_enrich_items", side_effect=lambda items, **_: {
            i.openlibrary_edition: {"lenny": i} for i in items}):
        live = admin.get("/v1/api/admin/items", headers=HDRS).json()
        gone = admin.get("/v1/api/admin/items?archived=true", headers=HDRS).json()
    assert set(live) == {"102"} and set(gone) == {"101"}


def test_the_delete_route_removes_live_and_archived_books(library, admin):
    archive(102)
    assert admin.delete("/v1/api/admin/items/OL101M", headers=HDRS).status_code == 204
    assert admin.delete("/v1/api/admin/items/102", headers=HDRS).status_code == 204
    assert admin.delete("/v1/api/admin/items/101", headers=HDRS).status_code == 404


# --- members-only books ----------------------------------------------------------------
# A members-only book is live for Ghost members: it must never show as archived unless
# an admin archived it, and archiving or restoring other books must not move it.

@pytest.fixture
def members_book(library):
    from lenny.core.models import FormatEnum, Item
    session, *_ = library
    book = Item(openlibrary_edition=103, formats=FormatEnum.EPUB, subscription=True)
    session.add(book); session.commit()
    return book


def editions(items):
    return sorted(i.openlibrary_edition for i in items)


def test_a_members_only_book_stays_in_the_library_until_someone_archives_it(library, members_book):
    from lenny.core.api import LennyAPI
    from lenny.core.models import Item
    archive(101)
    LennyAPI.restore(101)
    archive(102)

    assert Item.exists(103).archived_at is None
    assert editions(Item.get_many()) == [101, 103]
    assert editions(Item.get_many(access_mode="subscription")) == [103]
    assert editions(Item.get_many(archived=True)) == [102]
    assert Item.get_many(archived=True, access_mode="subscription") == []
    assert 103 in Item.get_all() and 103 not in Item.get_all(archived=True)


def test_archiving_and_restoring_a_members_only_book_keeps_it_members_only(library, members_book):
    from lenny.core.api import LennyAPI
    from lenny.core.models import Item
    archive(103)
    assert editions(Item.get_many(archived=True, access_mode="subscription")) == [103]
    assert Item.get_many(access_mode="subscription") == []

    LennyAPI.restore(103)
    item = Item.exists(103)
    assert item.archived_at is None and item.access_mode == "subscription"
    assert editions(Item.get_many(access_mode="subscription")) == [103]
    assert Item.get_many(archived=True) == []


def test_admin_item_list_keeps_members_only_books_in_the_library_tab(library, members_book, admin):
    from lenny.core.api import LennyAPI
    archive(101)
    with patch.object(LennyAPI, "_enrich_items", side_effect=lambda items, **_: {
            i.openlibrary_edition: {"lenny": i} for i in items}):
        get = lambda q: set(admin.get(f"/v1/api/admin/items{q}", headers=HDRS).json())
        assert get("") == {"102", "103"}
        assert get("?access_mode=subscription") == {"103"}
        assert get("?archived=true") == {"101"}
        assert get("?archived=true&access_mode=subscription") == set()


def test_admin_search_keeps_members_only_books_in_the_library_tab(library, members_book, admin):
    from types import SimpleNamespace
    from lenny.core.api import OpenLibrary
    archive(101)
    hits = [SimpleNamespace(olid=str(o), title=f"Book {o}", author_name=[]) for o in (101, 102, 103)]
    with patch.object(OpenLibrary, "search", return_value=hits):
        search = lambda q: sorted(i["edition_key"] for i in admin.get(
            f"/v1/api/admin/items/search?q=book{q}", headers=HDRS).json()["items"])
        assert search("") == ["OL102M", "OL103M"]
        assert search("&access_mode=subscription") == ["OL103M"]
        assert search("&archived=true") == ["OL101M"]
        assert search("&archived=true&access_mode=subscription") == []


def test_every_patron_request_for_an_archived_book_is_an_error_until_it_is_restored(library, admin):
    """Catalog entry, borrow, reader page, reader files: an archived book answers
    not found (the reader's file gate says 403). Restore brings each one back."""
    from lenny.core.api import LennyAPI
    archive(101)
    with patch.object(LennyAPI, "opds_feed", return_value={"metadata": {}}):
        gone = {
            "opds": admin.get("/v1/api/opds/101").status_code,
            "borrow": admin.get("/v1/api/items/101/borrow", follow_redirects=False).status_code,
            "borrow (post)": admin.post("/v1/api/items/101/borrow", follow_redirects=False).status_code,
            "read": admin.get("/v1/api/items/101/read", follow_redirects=False).status_code,
            "manifest": admin.get("/v1/api/items/101/readium/manifest.json").status_code,
            "file": admin.get("/v1/api/items/101/access?files=1").status_code,
        }
        assert gone == {"opds": 404, "borrow": 404, "borrow (post)": 404, "read": 404,
                        "manifest": 404, "file": 403}

        LennyAPI.restore(101)
        assert admin.get("/v1/api/opds/101").status_code == 200
        assert admin.get("/v1/api/items/101/borrow", follow_redirects=False).status_code != 404
        assert admin.get("/v1/api/items/101/read", follow_redirects=False).status_code != 404
