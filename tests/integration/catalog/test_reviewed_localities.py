import gzip
import hashlib
import json
import sqlite3
import sys
import uuid
import xml.etree.ElementTree as ET
from contextlib import ExitStack, closing

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from src.code_service.services.v2.catalog_update import TABLES, migrate
from src.code_service.services.v2.normalize import text
from src.code_service.services.v2.postgres import PostgresCatalog
from tools.catalog.build_catalog import SCHEMA, index_streets
from tools.catalog.build_catalog_patch import build
from tools.catalog.build_postgres_catalog import load
from tools.catalog.compact_catalog import compact
from tools.catalog.reconcile_reviewed_localities import main, mappings

CANONICAL = "gar:synthetic-house"
PLAN = [{"source": old, "target": CANONICAL, "guid": "synthetic-house"} for old in ("historical", "note")]


def write_xml(region, family, rows):
    root = ET.Element("ROOT")
    for row in rows:
        ET.SubElement(root, "ROW", row)
    ET.ElementTree(root).write(region / f"AS_{family}_20260101.XML", encoding="utf-8")


def node(oid, name, kind, level, **override: str):
    return {
        "OBJECTID": str(oid),
        "OBJECTGUID": f"node-{oid}",
        "ID": str(oid * 10 + 1),
        "NAME": name,
        "TYPENAME": kind,
        "LEVEL": str(level),
        "ISACTUAL": "1",
        "ISACTIVE": "1",
        **override,
    }


@pytest.fixture
def reviewed(tmp_path):
    full, legacy, gar = (tmp_path / name for name in ("full.db", "codes.db", "gar"))
    region = gar / "99"
    region.mkdir(parents=True)
    write_xml(
        region, "HOUSES", [node(50, "", "", 10, OBJECTGUID="synthetic-house", HOUSENUM="12", ADDNUM1="1", ADDTYPE1="1")]
    )
    write_xml(
        region,
        "ADDR_OBJ",
        [
            node(1, "Учебная область", "обл", 1),
            node(20, "Учебный район", "р-н", 2),
            node(21, "Учебный округ", "г.о.", 3),
            node(30, "Лазурное", "пгт", 6, PREVID="300", STARTDATE="2022-01-01"),
            node(
                30,
                "Лазурное",
                "с",
                6,
                ID="300",
                NEXTID="301",
                ISACTUAL="0",
                ISACTIVE="0",
                STARTDATE="2020-01-01",
                ENDDATE="2022-01-01",
            ),
            node(40, "Полевая", "ул", 8),
        ],
    )
    write_xml(
        region, "ADM_HIERARCHY", [{"OBJECTID": "50", "PARENTOBJID": "40", "PATH": "1.20.30.40.50", "ISACTIVE": "1"}]
    )
    write_xml(region, "MUN_HIERARCHY", [{"OBJECTID": "30", "PARENTOBJID": "21", "PATH": "1.21.30", "ISACTIVE": "1"}])

    addresses = {
        CANONICAL: ("Лазурное", "Полевая"),
        "historical": ("Учебный округ, с. Лазурное", "Полевая"),
        "note": ("Учебный район", "Полевая (пгт Лазурное)"),
    }
    codes = [
        (CANONICAL, "1", "fixture", "TEST-ONE"),
        ("historical", "1", "fixture", "TEST-ONE"),
        ("historical", "2", "fixture", "TEST-TWO"),
        ("note", "2", "fixture-extra", "TEST-TWO"),
    ]
    with closing(sqlite3.connect(legacy)) as src, src:
        src.execute("CREATE TABLE codes(id INTEGER PRIMARY KEY,city,street_type,street,house,entrance,code_type,code)")
        src.executemany(
            "INSERT INTO codes VALUES(?,?,?,?,?,?,?,?)",
            [
                (i, addresses[bid][0], "улица", addresses[bid][1], "12 корп. 1", *code)
                for i, (bid, *code) in enumerate(codes, 1)
            ],
        )
    with closing(sqlite3.connect(full)) as db, db:
        db.executescript(SCHEMA)
        db.execute(
            "INSERT INTO metadata VALUES('build',?),('building_redirects',?)",
            (
                json.dumps(
                    {"source_sha256": hashlib.sha256(legacy.read_bytes()).hexdigest(), "normalization_schema": 8}
                ),
                json.dumps({"previous-button": "historical"}),
            ),
        )
        for bid, (city, street) in addresses.items():
            guid = "synthetic-house" if bid == CANONICAL else None
            db.execute(
                "INSERT INTO buildings VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    bid,
                    guid,
                    f"{city}, ул {street}, дом 12к1",
                    city,
                    street,
                    "12к1",
                    text(street),
                    text(city),
                    "99",
                    text(city),
                ),
            )
            db.execute("INSERT INTO aliases VALUES(?,?,?,?)", (bid, text(city), text(street), "12к1"))
        db.executemany("INSERT INTO codes VALUES(?,?,?,?)", codes)
        db.executemany(
            "INSERT INTO provenance VALUES(?,?,'unresolved')", [(i, bid) for i, (bid, *_) in enumerate(codes, 1)]
        )
        index_streets(db)
    return full, legacy, gar


def prepare_candidate(reviewed, tmp_path, monkeypatch):
    full, legacy, gar = reviewed
    plan, report, candidate = (tmp_path / name for name in ("plan.json", "report.json", "candidate.db"))
    plan.write_text(json.dumps({"links": PLAN}), encoding="utf8")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile",
            "--catalog",
            str(full),
            "--legacy",
            str(legacy),
            "--gar",
            str(gar),
            "--plan",
            str(plan),
            "--report",
            str(report),
            "--output",
            str(candidate),
        ],
    )
    main()
    return report, candidate


def test_reviewed_bindings_keep_source_rows_codes_and_old_buttons(reviewed, tmp_path, monkeypatch):
    full, legacy, _ = reviewed
    original = full.read_bytes(), legacy.read_bytes()
    report, candidate = prepare_candidate(reviewed, tmp_path, monkeypatch)
    proof = json.loads(report.read_text(encoding="utf8"))
    assert proof["summary"] == {"confirmed_groups": 2, "source_rows": 3, "skipped": {}}
    assert [link["resolution"] for link in proof["links"]] == [
        "gar_reviewed_locality_historical_type",
        "gar_reviewed_locality_parenthetical_locality",
    ]
    assert (full.read_bytes(), legacy.read_bytes()) == original
    with closing(sqlite3.connect(candidate)) as db:
        assert db.execute("SELECT id FROM buildings").fetchall() == [(CANONICAL,)]
        assert db.execute("SELECT source_id, building_id FROM provenance ORDER BY 1").fetchall() == [
            (i, CANONICAL) for i in range(1, 5)
        ]
        assert db.execute("SELECT DISTINCT building_id FROM aliases").fetchall() == [(CANONICAL,)]
        assert db.execute("SELECT count(*) FROM aliases").fetchone()[0] == 3
        stats = json.loads(db.execute("SELECT value FROM metadata WHERE key='build'").fetchone()[0])
        assert stats["reviewed_locality_linked_groups"] == 2
        assert stats["reviewed_locality_linked_source_rows"] == 3


def test_source_abbreviations_and_multiple_notes_stay_in_one_known_path(reviewed):
    full, legacy, gar = reviewed
    path = gar / "99" / "AS_ADDR_OBJ_20260101.XML"
    tree = ET.parse(path)
    tree.find("ROW[@OBJECTID='1']").set("NAME", "Учебная")
    tree.find("ROW[@ID='301']").set("TYPENAME", "п.")
    tree.write(path, encoding="utf-8")
    with closing(sqlite3.connect(full)) as db, closing(sqlite3.connect(legacy)) as src:
        src.execute("UPDATE codes SET city='Учебная область, Учебный округ, с. Лазурное' WHERE id IN (2,3)")
        src.execute("UPDATE codes SET street='Полевая (пос. Лазурное) (Учебный район)' WHERE id=4")
        links, result = mappings(db, src, gar, PLAN)
        assert [link["source"] for link in links] == ["historical", "note"]
        assert result["skipped"] == {}
        src.execute("UPDATE codes SET street='Полевая (пос. Лазурное) (Учебный округ)' WHERE id=4")
        links, result = mappings(db, src, gar, PLAN)
        assert [link["source"] for link in links] == ["historical"]
        assert result["skipped"] == {"note": "source_rows_disagree"}


@pytest.mark.parametrize("conflict", ["next_id", "guid", "dates", "homonym", "municipality"])
def test_historical_type_requires_continuous_identity_and_actual_parents(reviewed, conflict):
    full, legacy, gar = reviewed
    region = gar / "99"
    if conflict == "municipality":
        write_xml(
            region, "MUN_HIERARCHY", [{"OBJECTID": "30", "PARENTOBJID": "20", "PATH": "1.20.30", "ISACTIVE": "1"}]
        )
    else:
        path = region / "AS_ADDR_OBJ_20260101.XML"
        tree = ET.parse(path)
        previous = tree.find("ROW[@ID='300']")
        if conflict == "homonym":
            ET.SubElement(tree.getroot(), "ROW", node(70, "Лазурное", "село", 6))
        else:
            key, value = {
                "next_id": ("NEXTID", "900"),
                "guid": ("OBJECTGUID", "other-locality"),
                "dates": ("ENDDATE", "2021-12-19"),
            }[conflict]
            previous.set(key, value)
        tree.write(path, encoding="utf-8")
    with closing(sqlite3.connect(full)) as db, closing(sqlite3.connect(legacy)) as src:
        links, result = mappings(db, src, gar, PLAN)
    assert [link["source"] for link in links] == ["note"]
    assert result["skipped"] == {"historical": "source_rows_disagree"}


@pytest.mark.parametrize(
    "conflict",
    [
        "wrong_city",
        "missing_street",
        "wrong_type",
        "wrong_corpus",
        "literal_street",
        "literal_xml_only",
        "duplicate_guid",
    ],
)
def test_conflicting_annotation_or_ambiguous_house_stays_separate(reviewed, conflict):
    full, legacy, gar = reviewed
    with closing(sqlite3.connect(full)) as db, closing(sqlite3.connect(legacy)) as src:
        if conflict == "literal_street":
            db.execute(
                "INSERT INTO buildings SELECT 'literal','literal-guid',display,city,street,'61',"
                "street_key,city_key,region,lineage FROM buildings WHERE id='note'"
            )
        elif conflict == "literal_xml_only":
            path = gar / "99" / "AS_ADDR_OBJ_20260101.XML"
            tree = ET.parse(path)
            ET.SubElement(tree.getroot(), "ROW", node(71, "Полевая (пгт Лазурное)", "ул", 8))
            tree.write(path, encoding="utf-8")
        elif conflict == "duplicate_guid":
            db.execute(
                "INSERT INTO buildings SELECT 'second','another-guid',display,city,street,house,"
                "street_key,city_key,region,lineage FROM buildings WHERE id=?",
                (CANONICAL,),
            )
        else:
            field, value = {
                "wrong_city": ("city", "Другой город"),
                "missing_street": ("street", ""),
                "wrong_type": ("street_type", "переулок"),
                "wrong_corpus": ("house", "12к2"),
            }[conflict]
            src.execute(f"UPDATE codes SET {field}=? WHERE id=4", (value,))
        links, result = mappings(db, src, gar, PLAN)
    assert "note" not in {link["source"] for link in links}
    assert "note" in result["skipped"]


def test_candidate_requires_every_planned_binding_to_be_confirmed(reviewed, tmp_path, monkeypatch):
    _, _, gar = reviewed
    write_xml(gar / "99", "MUN_HIERARCHY", [])
    with pytest.raises(ValueError, match="Some planned bindings lack proof"):
        prepare_candidate(reviewed, tmp_path, monkeypatch)
    assert not (tmp_path / "candidate.db").exists()
    assert (tmp_path / "report.json").exists()


def test_candidate_rejects_a_different_source_revision(reviewed, tmp_path, monkeypatch):
    _, legacy, _ = reviewed
    with closing(sqlite3.connect(legacy)) as db, db:
        db.execute("DELETE FROM codes WHERE id=4")
    with pytest.raises(ValueError, match="Legacy source revision differs"):
        prepare_candidate(reviewed, tmp_path, monkeypatch)
    assert not (tmp_path / "report.json").exists()
    assert not (tmp_path / "candidate.db").exists()


@pytest.fixture
def catalog_databases(postgres_dsn):
    with psycopg.connect(postgres_dsn, autocommit=True) as db, ExitStack() as cleanup:
        targets = []
        for _ in range(2):
            name = "domofomka_catalog_build_review_" + uuid.uuid4().hex[:12]
            identifier = sql.Identifier(name)
            db.execute(sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(identifier))
            cleanup.callback(db.execute, sql.SQL("DROP DATABASE {} WITH (FORCE)").format(identifier))
            targets.append(make_conninfo(postgres_dsn, dbname=name))
        yield targets


def snapshot(dsn):
    with psycopg.connect(dsn) as db:
        return {
            table: set(db.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(table))).fetchall())
            for table in (*TABLES, "entrances", "code_sources")
        }


@pytest.mark.asyncio
async def test_reviewed_catalog_patch_matches_independent_load_and_rolls_back(
    reviewed, tmp_path, monkeypatch, catalog_databases
):
    full, _, _ = reviewed
    _, candidate = prepare_candidate(reviewed, tmp_path, monkeypatch)
    before, after = tmp_path / "before.db", tmp_path / "after.db"
    compact(full, before)
    compact(candidate, after)
    path = tmp_path / "catalog.json.gz"
    build(before, after, full, candidate, path)
    patch = json.loads(gzip.decompress(path.read_bytes()))
    source, target = catalog_databases
    for dsn, serving, offline in ((source, before, full), (target, after, candidate)):
        monkeypatch.setenv("CATALOG_BUILD_DSN", dsn)
        load(serving, offline, tmp_path / serving.stem)
    original, expected = snapshot(source), snapshot(target)

    assert migrate(source, patch)["changed"]
    assert snapshot(source) == expected
    reader = PostgresCatalog(source, revision=patch["target_revision"])
    try:
        for old in ("historical", "note", "previous-button"):
            building = await reader.building(old)
            assert building["id"] == CANONICAL
            assert (await reader.answer(building))["data"] == {
                "1": [["TEST-ONE", "fixture"]],
                "2": [["TEST-TWO", "fixture"], ["TEST-TWO", "fixture-extra"]],
            }
        for message in ("Лазурное, дом 12к1", "Лазурное, Полевая, дом 12к2"):
            assert not (await reader.resolve(message))["data"]
        assert (await reader.resolve("Лазурное, Полевая, дом 12к1"))["building_id"] == CANONICAL
    finally:
        await reader.close()
    assert migrate(source, patch, reverse=True)["changed"]
    assert snapshot(source) == original
    assert migrate(source, patch)["changed"]
    assert not migrate(source, patch)["changed"]
    assert snapshot(source) == expected
