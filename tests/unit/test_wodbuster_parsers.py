"""Unit tests for LoadClass payload parsers (US1.5, US1.7 support).

Drives :mod:`wodbuster_worker.wodbuster_client.parsers` with
synthetic payloads shaped like the real Phase-0 LoadClass response:
``Data[]`` is a list of time-slot buckets, and each bucket carries a
``Valores[j].Valor`` object with the concrete class instance
(``Id``, ``Nombre``, ``HoraComienzo``, ...).

Covers the parsing edges the executor cares about: unwrapping the
``Valor`` layer, skipping placeholder rows (``Id == 0``), rejecting
malformed rows, matching a specific slot by class type and start
time, and reading the ``SegundosHastaPublicacion`` countdown.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from wodbuster_worker.wodbuster_client.parsers import (
    ClassSlot,
    extract_class_slots,
    extract_seconds_until_publication,
    find_matching_slot,
    operator_idu_to_guid,
    parse_class_instance,
    parse_self_idu,
    read_points_summary,
    read_target_enrollment,
    wodbuster_avatar_url,
)


def _valor(**overrides: Any) -> dict[str, Any]:
    """Build a valid class-instance object with sensible defaults."""
    base: dict[str, Any] = {
        "Id": 45654,
        "Nombre": "WOD",
        "HoraComienzo": "21:30:00",
        "TipoEstado": "Inscribible",
        "Plazas": 16,
        "AtletasEnListaDeEspera": 0,
    }
    base.update(overrides)
    return base


def _bucket(hora: str = "21:30:00", *instances: dict[str, Any]) -> dict[str, Any]:
    """Wrap ``instances`` under ``Valores[j].Valor`` inside a Data bucket."""
    return {
        "Hora": hora,
        "Valores": [{"Valor": inst} for inst in instances],
    }


# ---------------------------------------------------------------------------
# parse_class_instance
# ---------------------------------------------------------------------------


def test_parse_class_instance_unwraps_valor() -> None:
    """Wrapped form ``{"Valor": {...}}`` and bare dict both accepted."""
    inst = _valor()
    assert parse_class_instance({"Valor": inst}) == parse_class_instance(inst)


def test_parse_class_instance_full_row_returns_slot() -> None:
    slot = parse_class_instance(_valor())

    assert slot == ClassSlot(
        id=45654,
        nombre="WOD",
        hora_comienzo="21:30",
        tipo_estado="Inscribible",
        plazas=16,
        waitlist_length=0,
    )


def test_parse_class_instance_accepts_opaque_id() -> None:
    identifier = "A" * 111

    slot = parse_class_instance(_valor(Id=identifier))

    assert slot is not None
    assert slot.id == identifier


def test_parse_class_instance_truncates_hora_comienzo_to_hh_mm() -> None:
    slot = parse_class_instance(_valor(HoraComienzo="07:00:00"))
    assert slot is not None
    assert slot.hora_comienzo == "07:00"


def test_parse_class_instance_placeholder_id_is_skipped() -> None:
    """``Id == 0`` marks filtered-view placeholders; not bookable."""
    assert parse_class_instance(_valor(Id=0)) is None


@pytest.mark.parametrize("bad_id", [None, "not-an-int", "0", "", "A" * 110, -1, 0.5, True])
def test_parse_class_instance_rejects_non_positive_int_id(bad_id: Any) -> None:
    assert parse_class_instance(_valor(Id=bad_id)) is None


@pytest.mark.parametrize("bad_nombre", [None, "", "   ", 123])
def test_parse_class_instance_rejects_empty_or_missing_nombre(
    bad_nombre: Any,
) -> None:
    assert parse_class_instance(_valor(Nombre=bad_nombre)) is None


@pytest.mark.parametrize("bad_hora", [None, "", "21", "21:3", "2130", "not-a-time"])
def test_parse_class_instance_rejects_malformed_hora(bad_hora: Any) -> None:
    assert parse_class_instance(_valor(HoraComienzo=bad_hora)) is None


def test_parse_class_instance_non_dict_returns_none() -> None:
    assert parse_class_instance("not-a-dict") is None
    assert parse_class_instance(None) is None
    assert parse_class_instance([]) is None


def test_parse_class_instance_unknown_tipo_estado_is_normalised() -> None:
    slot = parse_class_instance(_valor(TipoEstado="SomeNewState"))
    assert slot is not None
    assert slot.tipo_estado == "Unknown"


def test_parse_class_instance_optional_int_fields_missing_return_none() -> None:
    slot = parse_class_instance(_valor(Plazas=None, AtletasEnListaDeEspera="x"))
    assert slot is not None
    assert slot.plazas is None
    assert slot.waitlist_length is None


def test_parse_class_instance_bool_is_not_treated_as_int() -> None:
    """``isinstance(True, int)`` is True in Python; guard against
    booleans sneaking in as capacity or id values."""
    assert parse_class_instance(_valor(Id=True)) is None
    slot = parse_class_instance(_valor(Plazas=True))
    assert slot is not None
    assert slot.plazas is None


# ---------------------------------------------------------------------------
# extract_class_slots
# ---------------------------------------------------------------------------


def test_extract_class_slots_walks_data_buckets_valores_valor() -> None:
    payload = {
        "Data": [
            _bucket("07:30:00", _valor(Id=1, Nombre="Cross Training", HoraComienzo="07:30:00")),
            _bucket("21:30:00", _valor(Id=2, Nombre="WOD", HoraComienzo="21:30:00")),
        ]
    }

    slots = extract_class_slots(payload)

    assert [s.id for s in slots] == [1, 2]
    assert [s.nombre for s in slots] == ["Cross Training", "WOD"]


def test_extract_class_slots_skips_placeholder_and_malformed() -> None:
    payload = {
        "Data": [
            _bucket(
                "21:30:00",
                _valor(Id=1),
                _valor(Id=0, Nombre="placeholder"),  # skipped
            ),
            {"Hora": "07:30:00", "Valores": "not-a-list"},  # bucket ignored
            "not-a-dict",  # bucket ignored
            _bucket(
                "20:30:00",
                _valor(Id=99, Nombre="Halterofilia", HoraComienzo="20:30:00"),
            ),
        ]
    }

    slots = extract_class_slots(payload)
    assert [s.id for s in slots] == [1, 99]


def test_extract_class_slots_missing_data_key_returns_empty() -> None:
    assert extract_class_slots({}) == []


def test_extract_class_slots_wrong_type_returns_empty() -> None:
    assert extract_class_slots({"Data": "not-a-list"}) == []


def test_extract_class_slots_accepts_bare_dict_in_valores() -> None:
    """Some payloads may omit the ``Valor`` wrapper — still parseable."""
    payload = {
        "Data": [
            {
                "Hora": "21:30:00",
                "Valores": [_valor(Id=42, Nombre="WOD", HoraComienzo="21:30:00")],
            },
        ]
    }
    slots = extract_class_slots(payload)
    assert len(slots) == 1
    assert slots[0].id == 42


# ---------------------------------------------------------------------------
# find_matching_slot
# ---------------------------------------------------------------------------


def _slot(**overrides: Any) -> ClassSlot:
    base: dict[str, Any] = {
        "id": 1,
        "nombre": "WOD",
        "hora_comienzo": "21:30",
        "tipo_estado": "Inscribible",
        "plazas": 16,
        "waitlist_length": 0,
    }
    base.update(overrides)
    return ClassSlot(**base)


def test_find_matching_slot_exact_match_returns_slot() -> None:
    slots = [
        _slot(id=1, nombre="Cross Training", hora_comienzo="07:30"),
        _slot(id=2, nombre="WOD", hora_comienzo="21:30"),
    ]
    match = find_matching_slot(slots, class_type="WOD", class_time="21:30")
    assert match is not None
    assert match.id == 2


def test_find_matching_slot_class_type_is_case_insensitive() -> None:
    slots = [_slot(nombre="Cross Training", hora_comienzo="07:30")]
    match = find_matching_slot(slots, class_type="cross training", class_time="07:30")
    assert match is not None


def test_find_matching_slot_time_must_match_exactly() -> None:
    slots = [_slot(nombre="WOD", hora_comienzo="21:30")]
    assert find_matching_slot(slots, class_type="WOD", class_time="21:00") is None


def test_find_matching_slot_no_match_returns_none() -> None:
    slots = [_slot(nombre="WOD", hora_comienzo="21:30")]
    assert find_matching_slot(slots, class_type="Halterofilia", class_time="21:30") is None


def test_find_matching_slot_returns_first_match_when_duplicates_exist() -> None:
    slots = [
        _slot(id=10, nombre="WOD", hora_comienzo="21:30"),
        _slot(id=11, nombre="WOD", hora_comienzo="21:30"),
    ]
    match = find_matching_slot(slots, class_type="WOD", class_time="21:30")
    assert match is not None
    assert match.id == 10


# ---------------------------------------------------------------------------
# extract_seconds_until_publication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (-233241.55, -233241.55),
        (0, 0.0),
        (1.5, 1.5),
        (5, 5.0),
    ],
)
def test_extract_seconds_until_publication_returns_float(value: Any, expected: float) -> None:
    assert extract_seconds_until_publication({"SegundosHastaPublicacion": value}) == expected


@pytest.mark.parametrize(
    "value",
    [None, "not-a-number", True, False, [1.0]],
)
def test_extract_seconds_until_publication_bad_types_return_none(value: Any) -> None:
    assert extract_seconds_until_publication({"SegundosHastaPublicacion": value}) is None


def test_extract_seconds_until_publication_missing_key_returns_none() -> None:
    assert extract_seconds_until_publication({}) is None


# ---------------------------------------------------------------------------
# operator_idu_to_guid
# ---------------------------------------------------------------------------


def test_operator_idu_to_guid_formats_32_hex() -> None:
    assert (
        operator_idu_to_guid("aae990e4fa584cfc894de204f0e37605")
        == "aae990e4-fa58-4cfc-894d-e204f0e37605"
    )


def test_operator_idu_to_guid_is_idempotent_on_dashed_input() -> None:
    guid = "aae990e4-fa58-4cfc-894d-e204f0e37605"
    assert operator_idu_to_guid(guid) == guid


def test_operator_idu_to_guid_passes_through_non_hex() -> None:
    assert operator_idu_to_guid("Not-An-Idu") == "not-an-idu"


def test_wodbuster_avatar_url_builds_sharded_cdn_path() -> None:
    assert (
        wodbuster_avatar_url("aae990e4fa584cfc894de204f0e37605")
        == "https://cdn.wodbuster.com/static/atletas/a/a/e/"
        "aae990e4-fa58-4cfc-894d-e204f0e37605.jpg"
    )


def test_wodbuster_avatar_url_none_for_malformed_idu() -> None:
    assert wodbuster_avatar_url("not-an-idu") is None


# ---------------------------------------------------------------------------
# read_target_enrollment
# ---------------------------------------------------------------------------

_IDU = "aae990e4fa584cfc894de204f0e37605"
_GUID = "aae990e4-fa58-4cfc-894d-e204f0e37605"


def _enrolled_payload(
    *, slot_id: int | str, athletes: list[dict[str, Any]], plazas: int | None = 12
) -> dict[str, Any]:
    valor: dict[str, Any] = {
        "Id": slot_id,
        "Nombre": "Cross Training",
        "HoraComienzo": "18:30:00",
        "AtletasEntrenando": athletes,
    }
    if plazas is not None:
        valor["Plazas"] = plazas
    return {"Data": [_bucket("18:30:00", valor)]}


def _me() -> dict[str, Any]:
    return {"Id": 94, "DisplayName": "Luque", "Url": f"/athlete/athletes.aspx?gid={_GUID}"}


def _stranger(i: int) -> dict[str, Any]:
    return {"Id": i, "DisplayName": f"S{i}", "Url": f"/athlete/athletes.aspx?gid=stranger-{i}"}


def test_read_target_enrollment_operator_present() -> None:
    payload = _enrolled_payload(slot_id=45872, athletes=[_stranger(1), _me(), _stranger(2)])
    result = read_target_enrollment(payload, slot_id=45872, operator_idu=_IDU)
    assert result.found is True
    assert result.enrolled is True
    assert result.occupied == 3
    assert result.capacity == 12
    assert result.is_full is False


def test_read_target_enrollment_operator_absent_and_full() -> None:
    payload = _enrolled_payload(
        slot_id=45872, athletes=[_stranger(i) for i in range(12)], plazas=12
    )
    result = read_target_enrollment(payload, slot_id=45872, operator_idu=_IDU)
    assert result.found is True
    assert result.enrolled is False
    assert result.occupied == 12
    assert result.is_full is True


def test_read_target_enrollment_slot_absent_returns_not_found() -> None:
    payload = _enrolled_payload(slot_id=45872, athletes=[_me()])
    result = read_target_enrollment(payload, slot_id=99999, operator_idu=_IDU)
    assert result.found is False
    assert result.enrolled is False


def test_read_target_enrollment_matches_unique_class_when_opaque_id_changes() -> None:
    payload = _enrolled_payload(slot_id="B" * 111, athletes=[_me()])

    result = read_target_enrollment(
        payload,
        slot_id="A" * 111,
        operator_idu=_IDU,
        class_type="Cross Training",
        class_time="18:30",
    )

    assert result.found is True
    assert result.enrolled is True


def test_read_target_enrollment_ignores_same_time_placeholder() -> None:
    payload = _enrolled_payload(slot_id="B" * 111, athletes=[_me()])
    payload["Data"][0]["Valores"].append(
        {"Valor": {"Id": 0, "Nombre": "Cross Training", "HoraComienzo": "18:30:00"}}
    )

    result = read_target_enrollment(
        payload,
        slot_id="A" * 111,
        operator_idu=_IDU,
        class_type="Cross Training",
        class_time="18:30",
    )

    assert result.found is True
    assert result.enrolled is True


@pytest.mark.parametrize("other_id", ["C" * 111, None, False])
def test_read_target_enrollment_rejects_ambiguous_class_match(other_id: str | bool | None) -> None:
    payload = _enrolled_payload(slot_id="B" * 111, athletes=[_me()])
    payload["Data"][0]["Valores"].append(
        {"Valor": {**payload["Data"][0]["Valores"][0]["Valor"], "Id": other_id}}
    )

    result = read_target_enrollment(
        payload,
        slot_id="A" * 111,
        operator_idu=_IDU,
        class_type="Cross Training",
        class_time="18:30",
    )

    assert result.found is False


@pytest.mark.parametrize("invalid_id", [None, False, "invalid"])
def test_read_target_enrollment_rejects_invalid_sole_match(invalid_id: str | bool | None) -> None:
    payload = _enrolled_payload(slot_id="B" * 111, athletes=[_me()])
    payload["Data"][0]["Valores"][0]["Valor"]["Id"] = invalid_id

    result = read_target_enrollment(
        payload,
        slot_id="A" * 111,
        operator_idu=_IDU,
        class_type="Cross Training",
        class_time="18:30",
    )

    assert not result.found
    assert not result.enrolled


def test_read_target_enrollment_matches_dashless_idu_in_any_field() -> None:
    athlete = {"Id": 94, "SomeField": _IDU}  # no Url; identifier elsewhere
    payload = _enrolled_payload(slot_id=45872, athletes=[athlete])
    result = read_target_enrollment(payload, slot_id=45872, operator_idu=_IDU)
    assert result.enrolled is True


def test_read_target_enrollment_missing_plazas_is_not_full() -> None:
    payload = _enrolled_payload(slot_id=45872, athletes=[_me()], plazas=None)
    result = read_target_enrollment(payload, slot_id=45872, operator_idu=_IDU)
    assert result.capacity is None
    assert result.is_full is False


# ---------------------------------------------------------------------------
# parse_self_idu — the add-gym self-idu discovery source (T005)
# ---------------------------------------------------------------------------


def test_parse_self_idu_reads_menu_avatar_guid() -> None:
    html = (
        '<nav><img class="avatar inmenu" '
        'src="https://cdn.wodbuster.com/static/atletas/a/a/e/'
        f'{_GUID}.jpg?t=6388420596108"></nav>'
    )
    assert parse_self_idu(html) == _IDU


def test_parse_self_idu_ignores_other_athlete_avatars() -> None:
    # A class-roster avatar (no ``inmenu`` class) must NOT be picked up;
    # only the logged-in operator's menu avatar counts.
    html = (
        '<img class="rosteravatar" '
        'src="https://cdn.wodbuster.com/static/atletas/b/b/b/'
        'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb.jpg">'
        '<img class="inmenu" '
        'src="https://cdn.wodbuster.com/static/atletas/a/a/e/'
        f'{_GUID}.jpg">'
    )
    assert parse_self_idu(html) == _IDU


def test_parse_self_idu_returns_none_without_menu_avatar() -> None:
    assert parse_self_idu("<html><body>no avatar</body></html>") is None
    # An avatar without the inmenu marker is not a self-identifier.
    assert (
        parse_self_idu(
            f'<img class="x" src="https://cdn.wodbuster.com/static/atletas/a/a/e/{_GUID}.jpg">'
        )
        is None
    )


# ---------------------------------------------------------------------------
# Points page (slice 7)
# ---------------------------------------------------------------------------

# Trimmed from the real page served on 2026-09-25. Only the three fields
# the parser reads are kept; nothing identifying the athlete is here.
_POINTS_PAGE = """
<div id="body_ctl00panelTarifa" class="content">
  <dl>
    <dd>Pagado hasta:</dd>
    <dt><span id="body_ctl00_CtlPagadoHasta">06/10/2026</span></dt>
    <dd>Periodo actual:</dd>
    <dt><span id="body_ctl00_CtlPeriodo">del 07 septiembre al 06 octubre</span></dt>
  </dl>
</div>
<div id="body_ctl00_CtlPuntosContainer">
  <a href="/athlete/puntos.aspx">Puntos: <span data-id="puntosReserva">
    12</span></a>
</div>
"""


def test_the_points_page_yields_the_balance_and_the_period() -> None:
    summary = read_points_summary(_POINTS_PAGE)

    assert summary.balance == 12
    assert summary.period == (date(2026, 9, 7), date(2026, 10, 6))


def test_the_period_end_comes_from_the_numeric_date_not_the_sentence() -> None:
    """A month name is a localized string. The range is derived from the
    "paid until" date, which is digits in every language."""
    page = _POINTS_PAGE.replace(
        "del 07 septiembre al 06 octubre", "from 07 September to 06 October"
    )

    assert read_points_summary(page).period == (date(2026, 9, 7), date(2026, 10, 6))


def test_a_tariff_that_is_not_monthly_yields_no_period() -> None:
    """CC-050: Offering a wrong billing period is worse than offering none
    (FR-031). A quarterly period's day numbers line up with a monthly
    one, so the month names are what catches it."""
    page = _POINTS_PAGE.replace("del 07 septiembre al 06 octubre", "del 07 julio al 06 octubre")

    assert read_points_summary(page).period is None


def test_a_period_ending_on_the_thirty_first_does_not_ask_for_a_missing_day() -> None:
    """31 March back one month is 31 February, which does not exist."""
    page = (
        '<span id="body_ctl00_CtlPagadoHasta">31/03/2026</span>'
        '<span id="body_ctl00_CtlPeriodo">del 01 marzo al 31 marzo</span>'
    )

    assert read_points_summary(page).period == (date(2026, 3, 1), date(2026, 3, 31))


def test_a_balance_without_a_period_still_reports_the_balance() -> None:
    page = '<span data-id="puntosReserva">7</span>'
    summary = read_points_summary(page)

    assert summary.balance == 7
    assert summary.period is None


def test_a_page_the_parser_does_not_recognise_yields_nothing() -> None:
    """Degrades to absence rather than to an error, so a markup change
    upstream costs the points block and not the page."""
    summary = read_points_summary("<html><body>anything at all</body></html>")

    assert summary.balance is None
    assert summary.period is None


def test_an_unparseable_paid_until_does_not_raise() -> None:
    page = (
        '<span data-id="puntosReserva">3</span>'
        '<span id="body_ctl00_CtlPagadoHasta">31/31/2026</span>'
    )
    summary = read_points_summary(page)

    assert summary.balance == 3
    assert summary.period is None
