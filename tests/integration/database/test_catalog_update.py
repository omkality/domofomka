import copy
import gzip
import hashlib
import json
import uuid

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from src.code_service.services.v2 import catalog_update
from src.code_service.services.v2.catalog_update import migrate
from tools.catalog.build_postgres_catalog import INDEXES, SCHEMA


@pytest.fixture
def patch_database(postgres_dsn):
    dsn = postgres_dsn
    name = "domofomka_catalog_build_patch_" + uuid.uuid4().hex[:12]
    info = conninfo_to_dict(dsn)
    info["dbname"] = name
    target = make_conninfo(**info)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        try:
            with psycopg.connect(target) as db:
                db.execute(SCHEMA)
                db.execute(
                    "INSERT INTO buildings VALUES('legacy',NULL,'old','city','street','1','street','city','77','city')"
                )
                db.execute("INSERT INTO codes VALUES('legacy','1','src','TEST-CODE')")
                db.execute("INSERT INTO provenance VALUES(1,'legacy','unresolved')")
                for statement in INDEXES:
                    db.execute(statement)
                db.execute(
                    """INSERT INTO metadata VALUES('source_catalog_sha256',%s),('build','{}'),
                        ('catalog_schema_version','1'),('publication_state','ready')""",
                    ("a" * 64,),
                )
            yield target
        finally:
            admin.execute(sql.SQL("DROP DATABASE {} WITH(FORCE)").format(sql.Identifier(name)))


def payload():
    before = ["legacy", None, "old", "city", "street", "1", "street", "city", "77", "city"]
    after = ["gar", "guid", "canonical", "city", "street", "1", "street", "city", "77", "city"]
    return {
        "source_revision": "a" * 64,
        "target_revision": "b" * 64,
        "source_counts": {"buildings": 1, "codes": 1, "provenance": 1, "metadata": 1},
        "target_counts": {"buildings": 1, "codes": 1, "provenance": 1, "metadata": 2},
        "changes": {
            "buildings": [[before, None], [None, after]],
            "codes": [[["legacy", "1", "src", "TEST-CODE"], None], [None, ["gar", "1", "src", "TEST-CODE"]]],
            "provenance": [[[1, "legacy", "unresolved"], [1, "gar", "gar_street_word_order"]]],
            "metadata": [
                [["build", "{}"], ["build", '{"normalization_schema":5}']],
                [None, ["building_redirects", '{"legacy":"gar"}']],
            ],
        },
    }


def snapshot(dsn):
    with psycopg.connect(dsn) as db:
        return {
            table: db.execute(sql.SQL("SELECT * FROM {} ORDER BY 1").format(sql.Identifier(table))).fetchall()
            for table in ["buildings", "codes", "provenance", "metadata", "entrances", "code_sources"]
        }


def test_catalog_patch_is_atomic_idempotent_and_reversible_with_foreign_keys(patch_database):
    original = snapshot(patch_database)
    assert migrate(patch_database, payload())["changed"]
    assert not migrate(patch_database, payload())["changed"]
    with psycopg.connect(patch_database) as db:
        assert db.execute("SELECT building_id FROM codes").fetchone()[0] == "gar"
    assert migrate(patch_database, payload(), True)["changed"]
    assert snapshot(patch_database) == original
    with psycopg.connect(patch_database) as db:
        assert db.execute("SELECT count(*) FROM pg_indexes WHERE indexname LIKE 'catalog_patch_%'").fetchone()[0] == 0


def test_prod_catalog_cli_applies_and_reverses_only_in_the_authorized_environment(
    patch_database, tmp_path, monkeypatch
):
    patch = tmp_path / "patch.json.gz"
    reviewed = payload()
    # Dev stores a physical street layout marker that this production fixture does not have.
    reviewed["source_counts"]["metadata"] += 1
    reviewed["target_counts"]["metadata"] += 1
    data = gzip.compress(json.dumps(reviewed).encode())
    patch.write_bytes(data)
    release = {"enabled": True, "environment": "prod", "patch_sha256": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(catalog_update, "manifest", lambda: release)
    monkeypatch.setenv("CATALOG_ADMIN_DSN", patch_database)
    monkeypatch.setattr("sys.argv", ["catalog_update", "apply", "--patch", str(patch)])
    original = snapshot(patch_database)

    monkeypatch.setenv("APP_ENVIRONMENT", "development")
    with pytest.raises(ValueError, match="different environment"):
        catalog_update.main()
    assert snapshot(patch_database) == original

    monkeypatch.setenv("APP_ENVIRONMENT", "production")
    catalog_update.main()
    assert snapshot(patch_database)["buildings"][0][0] == "gar"
    monkeypatch.setattr("sys.argv", ["catalog_update", "reverse", "--patch", str(patch)])
    catalog_update.main()
    assert snapshot(patch_database) == original


def test_bad_preimage_does_not_change_other_rows(patch_database):
    patch = payload()
    patch["changes"]["codes"][0][0][3] = "WRONG"
    original = snapshot(patch_database)
    with pytest.raises(ValueError, match="differs from the reviewed patch"):
        migrate(patch_database, patch)
    assert snapshot(patch_database) == original
    with psycopg.connect(patch_database) as db:
        assert db.execute("SELECT count(*) FROM pg_indexes WHERE indexname LIKE 'catalog_patch_%'").fetchone()[0] == 0


@pytest.mark.parametrize("table", ["codes", "metadata"])
def test_failed_postcondition_rolls_back_all_changes(patch_database, table):
    patch = copy.deepcopy(payload())
    patch["target_counts"][table] += 1
    original = snapshot(patch_database)
    with pytest.raises(ValueError, match="row count differs"):
        migrate(patch_database, patch)
    assert snapshot(patch_database) == original
    with psycopg.connect(patch_database) as db:
        assert db.execute("SELECT count(*) FROM pg_indexes WHERE indexname LIKE 'catalog_patch_%'").fetchone()[0] == 0
