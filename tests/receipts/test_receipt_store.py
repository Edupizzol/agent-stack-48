import pytest

from server.receipts import store as store_module
from server.receipts.model import Value, make_derived_receipt, make_source_receipt
from server.receipts.store import ReceiptNotFound, ReceiptStore, get_store


def _source():
    return make_source_receipt(
        source="bcb_ptax",
        method="GET",
        endpoint="/olinda/servico/PTAX/versao/v1/odata/CotacaoDolarDia",
        params={"date": "2025-03-14"},
        request_url="https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/CotacaoDolarDia",
        public_url=None,
        raw=b'{"value":[{"cotacaoVenda":5.7}]}',
        excerpt={"value": [{"cotacaoVenda": 5.7}]},
        values=[Value(label="ptax", amount=5.7, unit="BRL_per_USD", period="2025-03-14")],
    )


def _derived(inputs):
    return make_derived_receipt(
        source="spendproof",
        endpoint="convert_currency",
        params={"to_unit": "BRL"},
        inputs=inputs,
        code="amount * rate",
        result={"amount": 57.0, "unit": "BRL"},
        stdout="",
        values=[Value(label="converted", amount=57.0, unit="BRL", period="2025-03-14")],
    )


@pytest.fixture
def store(tmp_path):
    return ReceiptStore(str(tmp_path / "receipts.db"))


def test_save_and_get_round_trip(store):
    src = _source()
    der = _derived([src.id])
    store.save(src)
    store.save(der)
    assert store.get(src.id) == src
    assert store.get(der.id) == der
    assert store.get(der.id).derived.inputs == [src.id]


def test_hash_survives_storage(store):
    src = _source()
    store.save(src)
    assert store.get(src.id).response_sha256 == src.response_sha256


def test_get_missing_raises_receipt_not_found(store):
    with pytest.raises(ReceiptNotFound) as exc:
        store.get("rcpt_deadbeef")
    assert isinstance(exc.value, KeyError)
    assert exc.value.receipt_id == "rcpt_deadbeef"
    assert "rcpt_deadbeef" in str(exc.value)


def test_list_by_ids_keeps_requested_order(store):
    rs = [_source() for _ in range(5)]
    for r in rs:
        store.save(r)
    order = [rs[3].id, rs[0].id, rs[4].id, rs[0].id]
    assert [r.id for r in store.list_by_ids(order)] == order
    assert store.list_by_ids([]) == []


def test_list_by_ids_missing_raises(store):
    r = _source()
    store.save(r)
    with pytest.raises(ReceiptNotFound) as exc:
        store.list_by_ids([r.id, "rcpt_00000000"])
    assert exc.value.receipt_id == "rcpt_00000000"


def test_save_duplicate_id_rejected(store):
    r = _source()
    store.save(r)
    with pytest.raises(ValueError):
        store.save(r)


def test_creates_parent_dir_and_persists(tmp_path):
    path = tmp_path / "nested" / "dir" / "receipts.db"
    r = _source()
    ReceiptStore(str(path)).save(r)
    assert path.exists()
    assert ReceiptStore(str(path)).get(r.id) == r


def test_default_path_from_env(tmp_path, monkeypatch):
    path = tmp_path / "env" / "r.db"
    monkeypatch.setenv("SPENDPROOF_DB_PATH", str(path))
    s = ReceiptStore()
    assert s.path == str(path)
    assert path.exists()


def test_get_store_is_singleton(tmp_path, monkeypatch):
    monkeypatch.setenv("SPENDPROOF_DB_PATH", str(tmp_path / "single.db"))
    monkeypatch.setattr(store_module, "_store", None)
    a = get_store()
    assert a is get_store()
    assert a.path == str(tmp_path / "single.db")
