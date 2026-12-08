"""Перепроверить запланированные привязки по истории и иерархии ГАР."""

import argparse
import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from src.code_service.services.v2.normalize import HOUSE_PATTERN, house_key, street_kind, text
from tools.catalog.import_gar import house_number, records
from tools.catalog.reconcile_street_order import apply

RESOLUTION = "gar_reviewed_locality"
LOCALITY_NOTE = re.compile(r"\s*([^()]+?)\s*((?:\([^()]+\)\s*)+)")
ADDRESS_TYPES = (
    ("г", "город"),
    ("с", "село"),
    ("д", "деревня"),
    ("п", "пос", "поселок"),
    ("пгт", "п.г.т", "поселок городского типа"),
    ("рп", "рабочий поселок"),
    ("г.о", "городской округ"),
    ("м.о", "муниципальный округ"),
    ("р-н", "район"),
    ("обл", "область"),
)

type GarRow = dict[str, str]


@dataclass(frozen=True)
class HouseEvidence:
    """Точный дом и свидетельства о его населённом пункте."""

    number: str
    street: GarRow
    locality: GarRow
    parents: tuple[tuple[GarRow, ...], ...]
    previous_types: tuple[GarRow, ...]


def key(value: str) -> str:
    """Убрать различия регистра и пробелов без подстановки псевдонимов городов."""
    value = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return " ".join(value.split()).rstrip(".")


def labels(node: GarRow, *, typed: bool = False) -> set[str]:
    """Получить допустимые буквальные формы имени и явно указанного типа."""
    name = node["NAME"]
    kind = key(node["TYPENAME"])
    variants = next((group for group in ADDRESS_TYPES if kind in group), (kind,))
    result = set() if typed else {key(name)}
    for form in (*variants, node["TYPENAME"]):
        if form:
            result.update((key(f"{form} {name}"), key(f"{form.rstrip('.')}. {name}"), key(f"{name} {form}")))
    return result


def snapshot(directory: Path, family: str) -> Path:
    """Выбрать единственный файл семейства внутри одного регионального снимка."""
    paths = list(directory.glob(f"AS_{family}_2*.XML"))
    if len(paths) != 1:
        raise ValueError(f"Expected exactly one {family} snapshot for region {directory.name}")
    return paths[0]


def exact_number(value: str) -> str | None:
    """Сохранить разделители и не склеивать разные группы цифр в номере."""
    literal = key(value)
    if not re.fullmatch(r"[а-яa-z0-9 .№/‐‑‒–—−-]+", literal) or re.search(r"\d[ .№]+\d", literal):
        return None
    canonical = house_key(literal)
    return canonical if re.fullmatch(HOUSE_PATTERN, canonical) else None


def active_paths(path: Path, wanted: set[int]) -> dict[int, tuple[int, ...]]:
    """Оставить единственные непротиворечивые действующие пути нужных объектов."""
    found: dict[int, list[tuple[int, ...]]] = defaultdict(list)
    for row in records(path):
        object_id = int(row["OBJECTID"])
        if object_id in wanted and row.get("ISACTIVE") == "1":
            ids = tuple(int(part) for part in row["PATH"].split("."))
            if not ids or ids[-1] != object_id or len(set(ids)) != len(ids):
                raise ValueError(f"Invalid {path.name} hierarchy path for object {object_id}")
            parent = int(row.get("PARENTOBJID") or 0)
            if parent and (len(ids) < 2 or ids[-2] != parent):
                raise ValueError(f"Parent mismatch in {path.name} for object {object_id}")
            found[object_id].append(ids)
    return {oid: paths[0] for oid, paths in found.items() if len(paths) == 1}


def continuous_history(current: GarRow, versions: list[GarRow]) -> tuple[GarRow, ...]:
    """Пройти только по взаимно связанным версиям одного объекта с соседними датами."""
    by_id = {row["ID"]: row for row in versions}
    if len(by_id) != len(versions):
        return ()
    history = []
    seen = {current["ID"]}
    while (previous := by_id.get(current.get("PREVID", ""))) and previous["ID"] not in seen:
        if (
            previous.get("NEXTID") != current["ID"]
            or previous["OBJECTID"] != current["OBJECTID"]
            or previous["OBJECTGUID"] != current["OBJECTGUID"]
            or key(previous["NAME"]) != key(current["NAME"])
            or previous.get("ISACTUAL") != "0"
        ):
            break
        start = date.fromisoformat(current["STARTDATE"][:10])
        end = date.fromisoformat(previous["ENDDATE"][:10])
        if date.fromisoformat(previous["STARTDATE"][:10]) > end or (start - end).days not in (0, 1):
            break
        history.append(previous)
        seen.add(previous["ID"])
        current = previous
    return tuple(history)


def address_evidence(
    directory: Path, wanted: set[str], annotated_names: set[str]
) -> tuple[dict[str, HouseEvidence], set[str]]:
    """Прочитать только относящиеся к согласованным кандидатам записи региона."""
    houses: dict[str, list[GarRow]] = defaultdict(list)
    for row in records(snapshot(directory, "HOUSES")):
        if row["OBJECTGUID"] in wanted and row.get("ISACTUAL") == row.get("ISACTIVE") == "1":
            houses[row["OBJECTGUID"]].append(row)
    object_ids = {int(rows[0]["OBJECTID"]) for rows in houses.values() if len(rows) == 1}
    admin = active_paths(snapshot(directory, "ADM_HIERARCHY"), object_ids)
    admin_nodes = {oid for path in admin.values() for oid in path[:-1]}
    municipal = active_paths(snapshot(directory, "MUN_HIERARCHY"), object_ids | admin_nodes)
    node_ids = admin_nodes | {oid for path in municipal.values() for oid in path if oid not in object_ids}
    versions: dict[int, list[GarRow]] = defaultdict(list)
    active: dict[int, list[GarRow]] = defaultdict(list)
    current_localities: dict[str, list[GarRow]] = defaultdict(list)
    literal_streets = set()
    for row in records(snapshot(directory, "ADDR_OBJ")):
        object_id = int(row["OBJECTID"])
        current = row.get("ISACTUAL") == row.get("ISACTIVE") == "1"
        if current and row["LEVEL"] in {"1", "2", "5", "6"}:
            current_localities[key(row["NAME"])].append(row)
        if current and row["LEVEL"] in {"7", "8"} and (name := key(row["NAME"])) in annotated_names:
            literal_streets.add(name)
        if object_id in node_ids:
            versions[object_id].append(row)
            if current:
                active[object_id].append(row)
    nodes = {oid: rows[0] for oid, rows in active.items() if len(rows) == 1}

    result = {}
    for guid, rows in houses.items():
        if len(rows) != 1 or not (path := admin.get(int(rows[0]["OBJECTID"]))):
            continue
        number = exact_number(house_number(rows[0]))
        if number is None or any(oid not in nodes for oid in path[:-1]):
            continue
        chain = [nodes[oid] for oid in path[:-1]]
        street = next((node for node in reversed(chain) if node["LEVEL"] == "8"), None)
        if street is None:
            street = next((node for node in reversed(chain) if node["LEVEL"] == "7"), None)
        if street is None:
            continue
        ancestors = chain[: chain.index(street)]
        locality = next((node for node in reversed(ancestors) if node["LEVEL"] in {"5", "6"}), None)
        if locality is None:
            locality = next(
                (
                    node
                    for node in reversed(ancestors)
                    if node["LEVEL"] in {"1", "2"} and key(node["TYPENAME"]) in {"г", "город"}
                ),
                None,
            )
        if locality is None:
            continue
        oid = int(locality["OBJECTID"])
        parents = [tuple(ancestors[: ancestors.index(locality)])]
        municipal_path = municipal.get(path[-1]) or municipal.get(oid, ())
        if oid in municipal_path:
            earlier = municipal_path[: municipal_path.index(oid)]
            if all(node_id in nodes for node_id in earlier):
                parents.append(tuple(nodes[node_id] for node_id in earlier))
        other_labels = {
            label
            for other in current_localities[key(locality["NAME"])]
            if other["OBJECTID"] != locality["OBJECTID"]
            for label in labels(other, typed=True)
        }
        history = tuple(
            row
            for row in continuous_history(locality, versions[oid])
            if labels(row, typed=True).isdisjoint(other_labels)
        )
        result[guid] = HouseEvidence(number, street, locality, tuple(parents), history)
    return result, literal_streets


def in_path(parts: list[str], path: tuple[GarRow, ...]) -> bool:
    """Проверить поля от внешнего родителя к внутреннему в одной реальной иерархии."""
    remaining = iter(path)
    return all(any(part in labels(node) for node in remaining) for part in parts)


def source_reason(row: sqlite3.Row, evidence: HouseEvidence) -> str | None:
    """Подтвердить одно исходное описание точным номером, улицей и локальностью."""
    if exact_number(row["house"] or "") != evidence.number:
        return None
    if street_kind(row["street_type"] or "") != street_kind(evidence.street["TYPENAME"]):
        return None
    city = [key(part) for part in (row["city"] or "").split(",")]
    if not all(city):
        return None
    original = row["street"] or ""
    if note := LOCALITY_NOTE.fullmatch(original):
        locality, *parents = map(key, re.findall(r"\(([^()]+)\)", note[2]))
        if (
            key(note[1]) == key(evidence.street["NAME"])
            and locality in labels(evidence.locality)
            and any(in_path(city, path) and in_path(parents, path) for path in evidence.parents)
        ):
            return "parenthetical_locality"
    elif key(original) == key(evidence.street["NAME"]) and any(in_path(city[:-1], path) for path in evidence.parents):
        if city[-1] not in labels(evidence.locality, typed=True) and any(
            city[-1] in labels(version, typed=True) for version in evidence.previous_types
        ):
            return "historical_type"
    return None


def unique_target(db: sqlite3.Connection, target: sqlite3.Row, evidence: HouseEvidence) -> bool:
    """Проверить буквальные поля каталога и единственный GUID точного дома."""
    kind = street_kind(evidence.street["TYPENAME"])
    if (
        not kind
        or key(target["street"]) != key(evidence.street["NAME"])
        or key(target["city"]) != key(evidence.locality["NAME"])
        or target["street_key"] != text(evidence.street["NAME"])
        or target["city_key"] != text(evidence.locality["NAME"])
        or target["house"] != evidence.number
    ):
        return False
    matches = db.execute(
        "SELECT id, city, street, display FROM buildings "
        "WHERE guid IS NOT NULL AND city_key=? AND street_key=? AND house=?",
        (target["city_key"], target["street_key"], target["house"]),
    )
    same_kind = []
    for row in matches:
        address, separator, number = row["display"].rpartition(", дом ")
        city, street = row["city"] + ", ", " " + row["street"]
        if not (
            separator
            and exact_number(number) == evidence.number
            and address.startswith(city)
            and address.endswith(street)
        ):
            return False
        if street_kind(address[len(city) : -len(street)]) == kind:
            same_kind.append(row["id"])
    return same_kind == [target["id"]]


def source_rows(legacy: sqlite3.Connection, db: sqlite3.Connection, source: str) -> list[sqlite3.Row]:
    """Прочитать адресные поля каждой сохранённой строки источника."""
    ids = [row[0] for row in db.execute("SELECT source_id FROM provenance WHERE building_id=?", (source,))]
    rows = []
    for start in range(0, len(ids), 500):
        batch = ids[start : start + 500]
        placeholders = ",".join("?" for _ in batch)
        rows.extend(
            legacy.execute(f"SELECT city, street_type, street, house FROM codes WHERE id IN ({placeholders})", batch)
        )
    return rows if len(rows) == len(ids) else []


def mappings(
    db: sqlite3.Connection, legacy: sqlite3.Connection, gar: Path, plan: list[dict]
) -> tuple[list[dict], dict]:
    """Перепроверить список пар source/target и сохранить причину каждого отказа."""
    db.row_factory = legacy.row_factory = sqlite3.Row
    seen = set()
    targets: dict[str, set[str]] = defaultdict(set)
    annotated_names: dict[str, set[str]] = defaultdict(set)
    candidates = []
    skipped = {}
    for item in plan:
        source, target = item["source"], item["target"]
        if source in seen:
            raise ValueError(f"Duplicate source in binding plan: {source}")
        seen.add(source)
        old = db.execute("SELECT guid FROM buildings WHERE id=?", (source,)).fetchone()
        new = db.execute("SELECT * FROM buildings WHERE id=?", (target,)).fetchone()
        if (
            old is None
            or old["guid"] is not None
            or not new
            or not new["guid"]
            or not re.fullmatch(r"\d{2}", new["region"] or "")
        ):
            skipped[source] = "missing_or_incompatible_building"
            continue
        if "guid" in item and item["guid"] != new["guid"]:
            skipped[source] = "target_guid_changed"
            continue
        targets[new["region"]].add(new["guid"])
        raw = source_rows(legacy, db, source)
        annotated_names[new["region"]].update(
            key(row["street"]) for row in raw if row["street"] and LOCALITY_NOTE.fullmatch(row["street"])
        )
        candidates.append((source, new, raw))
    evidence = {
        region: address_evidence(gar / region, guids, annotated_names[region]) for region, guids in targets.items()
    }
    links = []
    for source, target, raw in candidates:
        official, literal_streets = evidence[target["region"]]
        facts = official.get(target["guid"])
        if not facts or not unique_target(db, target, facts):
            skipped[source] = "no_unique_official_house"
            continue
        reasons = {source_reason(row, facts) for row in raw}
        if len(reasons) != 1 or None in reasons:
            skipped[source] = "source_rows_disagree"
            continue
        reason = next(iter(reasons))
        if reason == "parenthetical_locality" and any(
            key(row["street"]) in literal_streets
            or db.execute(
                "SELECT 1 FROM buildings WHERE street_key=? AND region=? AND guid IS NOT NULL LIMIT 1",
                (text(row["street"]), target["region"]),
            ).fetchone()
            for row in raw
        ):
            skipped[source] = "literal_source_street_exists"
            continue
        links.append(
            {
                "source": source,
                "target": target["id"],
                "guid": target["guid"],
                "target_locality_guid": facts.locality["OBJECTGUID"],
                "resolution": f"{RESOLUTION}_{reason}",
                "source_rows": len(raw),
            }
        )
    return links, {
        "confirmed_groups": len(links),
        "source_rows": sum(link["source_rows"] for link in links),
        "skipped": skipped,
    }


def main() -> None:
    """Сохранить закрытый отчёт и при полном подтверждении собрать отдельную копию."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("catalog", "legacy", "gar", "plan", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text(encoding="utf8"))["links"]
    if not plan:
        raise ValueError("Binding plan is empty")
    with args.legacy.open("rb") as stream:
        legacy_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    with (
        closing(sqlite3.connect(args.catalog.resolve().as_uri() + "?mode=ro", uri=True)) as db,
        closing(sqlite3.connect(args.legacy.resolve().as_uri() + "?mode=ro", uri=True)) as legacy,
    ):
        build = json.loads(db.execute("SELECT value FROM metadata WHERE key='build'").fetchone()[0])
        if build.get("source_sha256") != legacy_sha256:
            raise ValueError("Legacy source revision differs")
        links, summary = mappings(db, legacy, args.gar, plan)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open("x", encoding="utf8") as report:
        json.dump({"summary": summary, "links": links}, report, ensure_ascii=False, indent=2)
    print(json.dumps({**summary, "skipped": dict(Counter(summary["skipped"].values()))}), flush=True)
    if args.output:
        if summary["skipped"]:
            raise ValueError("Some planned bindings lack proof; see the report")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        apply(args.catalog, args.output, links, resolution=RESOLUTION, schema_version=9)


if __name__ == "__main__":
    main()
