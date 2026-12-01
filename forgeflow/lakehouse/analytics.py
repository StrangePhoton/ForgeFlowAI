"""Deterministic rankings and counts over validated LakeForge snapshots."""

from __future__ import annotations

from collections import Counter
from typing import Any

from forgeflow.lakehouse.models import (
    PRODUCT_ALARMS,
    PRODUCT_FLEET,
    PRODUCT_SITE,
    AnalyticsFinding,
    AnalyticsIntent,
    DataProductQueryResult,
    NamedCount,
    RankedRow,
)

_NO_CAUSE = (
    "These figures are recorded snapshot counts only. "
    "They do not diagnose assets or forecast faults."
)


def compute_analytics(
    intent: AnalyticsIntent, snapshot: DataProductQueryResult
) -> tuple[
    str,
    list[AnalyticsFinding],
    list[RankedRow],
    list[NamedCount],
]:
    if intent == "fleet_activity":
        return _fleet(snapshot)
    if intent == "site_activity":
        return _sites(snapshot)
    return _alarms(snapshot)


def _fleet(
    snapshot: DataProductQueryResult,
) -> tuple[str, list[AnalyticsFinding], list[RankedRow], list[NamedCount]]:
    rows = snapshot.rows
    ranked = sorted(
        rows,
        key=lambda row: (-_int(row["alarm_count"]), str(row["vehicle_id"])),
    )
    rankings = [
        RankedRow(
            entity_id=str(row["vehicle_id"]),
            label=str(row["vehicle_id"]),
            alarm_count=_int(row["alarm_count"]),
            event_count=_int(row["event_count"]),
            work_order_count=_int(row["work_order_count"]),
            timed_event_count=_int(row["timed_event_count"]),
        )
        for row in ranked
    ]
    findings = [
        _finding(
            snapshot,
            _fleet_statement(row),
            ["alarm_count", "event_count", "work_order_count"],
            str(row["vehicle_id"]),
        )
        for row in ranked
    ]
    total_alarms = sum(item.alarm_count or 0 for item in rankings)
    leader = rankings[0] if rankings else None
    if leader is None:
        summary = "The fleet activity snapshot contains no vehicle rows."
    else:
        summary = (
            f"{leader.entity_id} has the highest recorded alarm count "
            f"({leader.alarm_count}) among {len(rankings)} vehicles. "
            f"Recorded fleet alarm_count sum is {total_alarms}. {_NO_CAUSE}"
        )
    return summary, findings, rankings, []


def _sites(
    snapshot: DataProductQueryResult,
) -> tuple[str, list[AnalyticsFinding], list[RankedRow], list[NamedCount]]:
    ranked = sorted(
        snapshot.rows,
        key=lambda row: (-_int(row["alarm_count"]), str(row["site_id"])),
    )
    rankings = [
        RankedRow(
            entity_id=str(row["site_id"]),
            label=str(row["site_name"]),
            alarm_count=_int(row["alarm_count"]),
            event_count=_int(row["event_count"]),
            work_order_count=_int(row["work_order_count"]),
            vehicle_count=_int(row["vehicle_count"]),
        )
        for row in ranked
    ]
    findings = [
        _finding(
            snapshot,
            (
                f"{row['site_id']} ({row['site_name']}) recorded "
                f"vehicle_count={row['vehicle_count']}, "
                f"event_count={row['event_count']}, alarm_count={row['alarm_count']}, "
                f"work_order_count={row['work_order_count']}."
            ),
            ["vehicle_count", "event_count", "alarm_count", "work_order_count"],
            str(row["site_id"]),
        )
        for row in ranked
    ]
    if not rankings:
        summary = "The site activity snapshot contains no site rows."
    else:
        compared = "; ".join(
            (
                f"{item.entity_id} alarms={item.alarm_count} "
                f"events={item.event_count} vehicles={item.vehicle_count}"
            )
            for item in rankings
        )
        summary = f"Recorded site activity: {compared}. {_NO_CAUSE}"
    return summary, findings, rankings, []


def _alarms(
    snapshot: DataProductQueryResult,
) -> tuple[str, list[AnalyticsFinding], list[RankedRow], list[NamedCount]]:
    rows = snapshot.rows
    severity = Counter(str(row["severity"]) for row in rows)
    codes = Counter(str(row["alarm_code"]) for row in rows)
    by_vehicle = Counter(str(row["vehicle_id"]) for row in rows)
    rankings = [
        RankedRow(entity_id=vehicle_id, label=vehicle_id, alarm_count=count)
        for vehicle_id, count in sorted(by_vehicle.items(), key=lambda item: (-item[1], item[0]))
    ]
    distributions = [
        *[
            NamedCount(name=name, count=count)
            for name, count in sorted(severity.items(), key=lambda item: (-item[1], item[0]))
        ],
        *[
            NamedCount(name=f"code:{name}", count=count)
            for name, count in sorted(codes.items(), key=lambda item: (-item[1], item[0]))
        ],
    ]
    findings = [
        _finding(
            snapshot,
            f"Recorded severity {name} count is {count}.",
            ["severity"],
            None,
        )
        for name, count in sorted(severity.items(), key=lambda item: (-item[1], item[0]))
    ]
    findings.extend(
        _finding(
            snapshot,
            f"Recorded alarm_code {name} count is {count}.",
            ["alarm_code"],
            None,
        )
        for name, count in sorted(codes.items(), key=lambda item: (-item[1], item[0]))
    )
    findings.extend(
        _finding(
            snapshot,
            f"{vehicle_id} has {count} recorded alarm events.",
            ["vehicle_id"],
            vehicle_id,
        )
        for vehicle_id, count in sorted(by_vehicle.items(), key=lambda item: (-item[1], item[0]))
    )
    if not rows:
        summary = "The maintenance alarm snapshot contains no alarm rows."
    else:
        top = rankings[0]
        summary = (
            f"{len(rows)} recorded alarm events. {top.entity_id} has the highest recorded "
            f"alarm-event count ({top.alarm_count}). {_NO_CAUSE}"
        )
    return summary, findings, rankings, distributions


def _fleet_statement(row: dict[str, Any]) -> str:
    return (
        f"{row['vehicle_id']} recorded alarm_count={row['alarm_count']}, "
        f"event_count={row['event_count']}, work_order_count={row['work_order_count']}."
    )


def _finding(
    snapshot: DataProductQueryResult,
    statement: str,
    fields: list[str],
    entity_id: str | None,
) -> AnalyticsFinding:
    return AnalyticsFinding(
        statement=statement,
        product=snapshot.product,
        run_id=snapshot.run_id,
        snapshot_sha256=snapshot.snapshot_sha256,
        source_fields=fields,
        entity_id=entity_id,
    )


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("expected a non-boolean integer")
    return value


def product_for_intent(intent: AnalyticsIntent) -> str:
    if intent == "fleet_activity":
        return PRODUCT_FLEET
    if intent == "site_activity":
        return PRODUCT_SITE
    return PRODUCT_ALARMS
