"""LoadClass payload parsers (US1.5, US1.7 support).

The booking executor needs to pick a concrete class instance out of a
LoadClass.ashx response and track ``SegundosHastaPublicacion`` to
align firing time. The client keeps the HTTP surface pure (raw dict);
parsing lives here so tests can drive it with synthetic payloads.

Vocabulary anchored on the Spanish field names WodBuster exposes:

- ``Data[]`` is a per-day list of *time-slot buckets*, not of
  individual class instances. Each bucket carries:

  - ``Data[i].Hora`` — ``HH:MM:SS`` start time for the bucket.
  - ``Data[i].Valores[]`` — list of concrete class instances at that
    time. Each entry wraps the payload under a ``Valor`` key.

- ``Data[i].Valores[j].Valor`` — the concrete class instance:

  - ``Id`` — integer or opaque instance id (the executor passes this to
    ``inscribir``). ``0`` when the row is a placeholder rather than a
    bookable instance.
  - ``Nombre`` — class-type label (``"WOD"``, ``"Cross Training"``).
  - ``HoraComienzo`` — ``HH:MM:SS`` start time (matches the parent
    bucket's ``Hora``).
  - ``TipoEstado`` — ``Inscribible`` / ``Borrable`` / ``Avisable``.
  - ``Plazas`` — total capacity (int).
  - ``AtletasEnListaDeEspera`` — waitlist length (int).

- ``SegundosHastaPublicacion`` — float. Positive means the reservation
  window is still in the future; negative means already open.

The nested shape was confirmed empirically by the
``/rules/api/classes/debug`` endpoint after an early implementation
tried to walk ``Data[]`` as if each entry were a class instance and
silently returned no slots. :func:`_iter_class_instances` isolates
that walk so both the executor and the picker read it the same way.
"""

from __future__ import annotations

import re
from calendar import monthrange
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

# Enumerated string values observed in Phase 0. Kept as a Literal so
# call sites match on typed variants rather than string equality.
ClassStatus = Literal[
    "Inscribible",  # bookable — has free places
    "Borrable",  # already enrolled — cancel-able
    "Avisable",  # full — "notify me" available
    "Unknown",  # any other / missing status value
]

# What a past class says about the operator (ADR-0013). One value per
# upstream athlete list. The "removed after the class began" category of
# ADR-0015 is derived from 'cancelled' plus a state instant, not stored
# here, so this vocabulary keeps saying only what WodBuster said.
AttendanceState = Literal["attended", "cancelled", "no_show"]


@dataclass(frozen=True)
class ClassSlot:
    """One bookable class instance parsed from a LoadClass payload."""

    id: int | str
    nombre: str
    hora_comienzo: str  # HH:MM (truncated from HH:MM:SS at parse time)
    tipo_estado: ClassStatus
    plazas: int | None
    waitlist_length: int | None


def parse_class_instance(row: Any) -> ClassSlot | None:
    """Convert a single class-instance dict into a :class:`ClassSlot`.

    Accepts either the wrapped form (``{"Valor": {...}}``) or a bare
    dict, so callers that already unwrapped ``Valor`` can pass the
    inner object. Returns ``None`` when the row is not a dict, when
    required fields are missing / of unexpected type, or when
    ``Id == 0`` (placeholder rows from the filtered calendar view).
    """
    if isinstance(row, dict) and isinstance(row.get("Valor"), dict):
        row = row["Valor"]
    if not isinstance(row, dict):
        return None
    raw_id = row.get("Id")
    if isinstance(raw_id, bool):
        return None
    if isinstance(raw_id, int):
        if raw_id <= 0:
            return None
    elif not isinstance(raw_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{111}", raw_id):
        return None
    nombre = row.get("Nombre")
    if not isinstance(nombre, str) or not nombre.strip():
        return None
    hora = row.get("HoraComienzo")
    if not isinstance(hora, str) or len(hora) < 5 or hora[2] != ":":
        return None

    return ClassSlot(
        id=raw_id,
        nombre=nombre.strip(),
        hora_comienzo=hora[:5],
        tipo_estado=_normalise_status(row.get("TipoEstado")),
        plazas=_optional_int(row.get("Plazas")),
        waitlist_length=_optional_int(row.get("AtletasEnListaDeEspera")),
    )


def extract_class_slots(payload: dict[str, Any]) -> list[ClassSlot]:
    """Return every parseable :class:`ClassSlot` from a LoadClass payload.

    Walks ``Data[i].Valores[j]`` and unwraps each ``Valor`` entry via
    :func:`parse_class_instance`. Malformed rows are dropped. Callers
    wanting a specific slot then filter by ``nombre`` + ``hora_comienzo``
    via :func:`find_matching_slot`.
    """
    return list(_iter_class_instances(payload))


def _iter_class_instances(payload: dict[str, Any]) -> Iterator[ClassSlot]:
    """Yield every parseable class instance under ``Data[].Valores[]``."""
    data = payload.get("Data")
    if not isinstance(data, list):
        return
    for bucket in data:
        if not isinstance(bucket, dict):
            continue
        valores = bucket.get("Valores")
        if not isinstance(valores, list):
            continue
        for entry in valores:
            parsed = parse_class_instance(entry)
            if parsed is not None:
                yield parsed


def find_matching_slot(
    slots: list[ClassSlot], *, class_type: str, class_time: str
) -> ClassSlot | None:
    """Return the first slot whose type + start time match, else ``None``.

    Matching is case-insensitive on ``class_type`` and exact on the
    ``HH:MM`` ``class_time``. The executor calls this once for the
    primary and again for the second shot; a missing return maps to
    the "class not visible" retry path (US1.7).
    """
    target_type = class_type.strip().lower()
    for slot in slots:
        if slot.nombre.lower() == target_type and slot.hora_comienzo == class_time:
            return slot
    return None


def extract_seconds_until_publication(payload: dict[str, Any]) -> float | None:
    """Return ``SegundosHastaPublicacion`` from the payload.

    ``None`` when the field is missing or not a number. Callers treat
    ``None`` as "server did not surface a countdown; fall back to the
    scheduler's own timer".
    """
    raw = payload.get("SegundosHastaPublicacion")
    if isinstance(raw, int | float) and not isinstance(raw, bool):
        return float(raw)
    return None


def _normalise_status(value: Any) -> ClassStatus:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped in ("Inscribible", "Borrable", "Avisable"):
            # Literal narrowing: mypy needs the explicit typed return here.
            return stripped  # type: ignore[return-value]
    return "Unknown"


def _optional_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


# ---------------------------------------------------------------------------
# Enrollment detection (booking success signal)
# ---------------------------------------------------------------------------
#
# The booking-result ``Res`` field and the per-slot ``TipoEstado`` marker
# both turned out to be unreliable against the live WodBuster API (the
# vocabularies in this module and in the client's ``Res`` classifier were
# educated guesses from the Spanish UI that Phase 0 never confirmed with a
# real response body). Empirically, a successful booking is expressed by
# the operator appearing in the target slot's ``AtletasEntrenando`` list —
# each athlete entry carries a ``Url`` of the form
# ``/athlete/athletes.aspx?gid=<idu-as-guid>``. This block turns that
# observation into the authoritative success signal for the executor.


@dataclass(frozen=True)
class SlotEnrollment:
    """Enrollment status of the operator in a single class instance."""

    found: bool  # the slot was identified in the payload
    enrolled: bool  # the operator is in AtletasEntrenando
    occupied: int  # number of enrolled athletes
    capacity: int | None  # Plazas, when present

    @property
    def is_full(self) -> bool:
        """True when the slot has no free places left."""
        return self.capacity is not None and self.occupied >= self.capacity


# The signed-in athlete's own identifier is not exposed by any JSON handler,
# but every authenticated ``/athlete/*`` page renders the top nav with the
# operator's avatar, whose CDN URL embeds their idu as a dashed GUID:
# ``.../static/atletas/<c0>/<c1>/<c2>/<guid>.jpg``. The avatar carries an
# ``inmenu`` class that distinguishes the logged-in operator from any other
# athlete on the page. Verified against prod (T005 spike, 2026-07-27).
_SELF_AVATAR_GUID_RE = re.compile(
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jpg"
)


def parse_self_idu(html: str) -> str | None:
    """Return the signed-in athlete's own 32-hex idu, or ``None``.

    Scans the authenticated page HTML for the top-nav avatar ``<img>``
    (marked with the ``inmenu`` class) and extracts the operator's idu
    from its CDN URL (``.../<guid>.jpg``), normalising the dashed GUID
    back to the dashless 32-hex form the API uses. Returns ``None`` when
    no menu avatar is present (for example an unauthenticated page).
    """
    for tag in re.findall(r"<img\b[^>]*>", html, flags=re.IGNORECASE):
        if "inmenu" not in tag.lower():
            continue
        match = _SELF_AVATAR_GUID_RE.search(tag)
        if match is not None:
            return match.group(1).replace("-", "").lower()
    return None


def operator_idu_to_guid(idu: str) -> str:
    """Format a 32-hex WodBuster ``idu`` as a dashed lowercase GUID.

    The ``idu`` travels through URLs without dashes, but the athlete
    ``Url`` in ``AtletasEntrenando`` carries the dashed GUID form. When
    the input is not a 32-hex string it is returned lower-cased and
    stripped so callers can still match on it verbatim.
    """
    normalised = idu.strip().replace("-", "").lower()
    if len(normalised) != 32:
        return idu.strip().lower()
    return (
        f"{normalised[0:8]}-{normalised[8:12]}-{normalised[12:16]}-"
        f"{normalised[16:20]}-{normalised[20:]}"
    )


def wodbuster_avatar_url(idu: str) -> str | None:
    """Return the WodBuster CDN avatar URL for an ``idu``, or ``None``.

    WodBuster serves each athlete's photo at
    ``https://cdn.wodbuster.com/static/atletas/<c0>/<c1>/<c2>/<guid>.jpg``,
    where ``guid`` is the dashed-lowercase form of the 32-hex ``idu`` and
    ``c0..c2`` are its first three characters (directory sharding). The
    user manages this photo in WodBuster; we only display it read-only.
    Returns ``None`` when ``idu`` is not a well-formed 32-hex identifier.
    """
    guid = operator_idu_to_guid(idu)
    if len(guid) != 36:
        return None
    return f"https://cdn.wodbuster.com/static/atletas/{guid[0]}/{guid[1]}/{guid[2]}/{guid}.jpg"


def read_target_enrollment(
    payload: dict[str, Any],
    *,
    slot_id: int | str,
    operator_idu: str,
    class_type: str | None = None,
    class_time: str | None = None,
) -> SlotEnrollment:
    """Return enrollment for the identified class.

    Numeric IDs remain stable. Opaque IDs can change between responses,
    so their class type and time must identify exactly one non-placeholder row
    that parses as a valid class.
    """
    guid = operator_idu_to_guid(operator_idu)
    raw = operator_idu.strip().lower()
    matches: list[dict[str, Any]] = []
    for valor in _iter_raw_valores(payload):
        if isinstance(slot_id, str):
            identifier = valor.get("Id")
            if type(identifier) is int and identifier == 0:
                continue
            nombre = valor.get("Nombre")
            hora = valor.get("HoraComienzo")
            if (
                not class_type
                or not class_time
                or not isinstance(nombre, str)
                or nombre.strip().lower() != class_type.strip().lower()
                or not isinstance(hora, str)
                or hora[:5] != class_time
            ):
                continue
        elif valor.get("Id") != slot_id or isinstance(valor.get("Id"), bool):
            continue
        matches.append(valor)
        if isinstance(slot_id, int):
            break
    if len(matches) == 1:
        valor = matches[0]
        atletas = valor.get("AtletasEntrenando")
        if isinstance(slot_id, str) and (
            parse_class_instance(valor) is None or not isinstance(atletas, list)
        ):
            return SlotEnrollment(found=False, enrolled=False, occupied=0, capacity=None)
        athletes = atletas if isinstance(atletas, list) else []
        enrolled = any(_athlete_is_operator(a, guid, raw) for a in athletes)
        return SlotEnrollment(
            found=True,
            enrolled=enrolled,
            occupied=len(athletes),
            capacity=_optional_int(valor.get("Plazas")),
        )
    return SlotEnrollment(found=False, enrolled=False, occupied=0, capacity=None)


def _athlete_is_operator(athlete: Any, guid: str, raw: str) -> bool:
    """True when an ``AtletasEntrenando`` entry belongs to the operator.

    Primary signal is the athlete ``Url`` (``?gid=<idu-guid>``); as a
    safety net any string field carrying the identifier also matches, so
    a future field rename does not silently break detection.
    """
    if not isinstance(athlete, dict):
        return False
    for value in athlete.values():
        if isinstance(value, str):
            lowered = value.lower()
            if guid in lowered or raw in lowered:
                return True
    return False


# ---------------------------------------------------------------------------
# Attendance history (ADR-0013)
# ---------------------------------------------------------------------------
#
# The same ``Data[].Valores[].Valor`` walk, read for a different purpose:
# not "can I book this" but "what did I end up doing". A past class
# carries three athlete lists, and which one the operator sits in is the
# whole signal:
#
# - ``AtletasEntrenando`` — trained.
# - ``AtletasBorradosVisibles`` — removed. The client bundle renders it
#   with the CSS class ``noentrenandoBorrados``.
# - ``AtletasNoEntrenandoVisibles`` — marked absent by a coach through
#   ``calendario_noentreno.ashx``. Rendered as ``noentrenando``. The
#   control is gated on ``MostrarAsistencia``, so at a gym with it
#   disabled this list stays empty and an absence arrives as a removal
#   instead (ADR-0015, Decision 5 handles that at read time).
#
# Each athlete entry also carries ``FechaEstado``, the instant the state
# was set: when the booking was made for a trained class, when the
# removal happened for a removed one.

_ATTENDANCE_LIST_STATES: tuple[tuple[str, AttendanceState], ...] = (
    # Order is precedence, not preference. An operator who booked,
    # removed themselves and booked again can appear in two lists; the
    # attending list is the one that describes how the class ended.
    ("AtletasEntrenando", "attended"),
    ("AtletasNoEntrenandoVisibles", "no_show"),
    ("AtletasBorradosVisibles", "cancelled"),
)

_FECHA_ESTADO_FORMAT = "%d/%m/%Y %H:%M:%S"


@dataclass(frozen=True)
class OperatorClassState:
    """What one past class says about the signed-in operator.

    Deliberately has no field able to hold another athlete's identity.
    The upstream entries carry ``DisplayName``, ``Url`` and ``UrlFoto``
    for every athlete in the class; none of them reaches this object,
    which is the storage-boundary expression of the data minimisation
    decision in ADR-0013.

    ``state_changed_at`` is naive: ``FechaEstado`` carries no timezone,
    and attaching one is the caller's job, where the operator timezone
    is already resolved.
    """

    class_id: int
    class_name: str
    class_type_id: int | None
    hora_comienzo: str  # HH:MM
    state: AttendanceState
    state_changed_at: datetime | None
    reservation_type: str | None
    capacity: int | None
    occupancy: int
    ever_full: bool


def _is_wall_time(value: str) -> bool:
    """True when ``value`` is a real ``HH:MM`` or ``HH:MM:SS`` clock time.

    Checking the shape is not enough. The previous version accepted any
    string with a colon in third position, so ``"99:99:00"`` reached
    persistence and raised there, taking the whole day's capture down
    with it instead of skipping one malformed class.
    """
    head = value.strip()[:5]
    if len(head) != 5 or head[2] != ":":
        return False
    hours, _, minutes = head.partition(":")
    if not (hours.isdigit() and minutes.isdigit()):
        return False
    return 0 <= int(hours) <= 23 and 0 <= int(minutes) <= 59


def parse_fecha_estado(value: Any) -> datetime | None:
    """Parse an upstream ``FechaEstado`` into a naive datetime.

    Returns ``None`` for a missing, non-string or unparseable value. A
    record without it still counts in the abandonment rate; it is only
    excluded from the cancellation lead-time bands, so failing softly
    here loses less than raising would.
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), _FECHA_ESTADO_FORMAT)
    except ValueError:
        return None


def read_operator_states(payload: dict[str, Any], *, operator_idu: str) -> list[OperatorClassState]:
    """Return one entry per class of this day where the operator appears.

    Walks every class instance once. A class where the operator is in
    none of the three lists yields nothing, which is a legitimate
    outcome and not an error: it is how a day the gym was open and the
    operator did not train is recorded.

    Malformed instances are skipped rather than raising, matching
    :func:`parse_class_instance`.
    """
    guid = operator_idu_to_guid(operator_idu)
    raw = operator_idu.strip().lower()
    states: list[OperatorClassState] = []

    for valor in _iter_raw_valores(payload):
        class_id = valor.get("Id")
        if not isinstance(class_id, int) or isinstance(class_id, bool) or class_id <= 0:
            continue
        nombre = valor.get("Nombre")
        if not isinstance(nombre, str) or not nombre.strip():
            continue
        hora = valor.get("HoraComienzo")
        if not isinstance(hora, str) or not _is_wall_time(hora):
            continue

        entry, state = _find_operator_entry(valor, guid, raw)
        if entry is None or state is None:
            continue

        attending = valor.get("AtletasEntrenando")
        states.append(
            OperatorClassState(
                class_id=class_id,
                class_name=nombre.strip(),
                class_type_id=_optional_int(valor.get("IdTipoEntrenamiento")),
                hora_comienzo=hora[:5],
                state=state,
                state_changed_at=parse_fecha_estado(entry.get("FechaEstado")),
                reservation_type=_optional_str(entry.get("TipoReserva")),
                capacity=_optional_int(valor.get("Plazas")),
                occupancy=len(attending) if isinstance(attending, list) else 0,
                ever_full=valor.get("AlgunMomentoLlena") is True,
            )
        )
    return states


def _find_operator_entry(
    valor: dict[str, Any], guid: str, raw: str
) -> tuple[dict[str, Any] | None, AttendanceState | None]:
    """Return the operator's own athlete entry and the state it implies."""
    for field, state in _ATTENDANCE_LIST_STATES:
        candidates = valor.get(field)
        if not isinstance(candidates, list):
            continue
        for athlete in candidates:
            if isinstance(athlete, dict) and _athlete_is_operator(athlete, guid, raw):
                return athlete, state
    return None, None


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _iter_raw_valores(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Yield each raw ``Valor`` object under ``Data[].Valores[]``."""
    data = payload.get("Data")
    if not isinstance(data, list):
        return
    for bucket in data:
        if not isinstance(bucket, dict):
            continue
        valores = bucket.get("Valores")
        if not isinstance(valores, list):
            continue
        for entry in valores:
            if isinstance(entry, dict) and isinstance(entry.get("Valor"), dict):
                yield entry["Valor"]


__all__ = [
    "AttendanceState",
    "ClassSlot",
    "ClassStatus",
    "OperatorClassState",
    "SlotEnrollment",
    "extract_class_slots",
    "extract_seconds_until_publication",
    "find_matching_slot",
    "operator_idu_to_guid",
    "parse_class_instance",
    "parse_fecha_estado",
    "parse_self_idu",
    "read_operator_states",
    "read_target_enrollment",
    "wodbuster_avatar_url",
]


# The points page identifies its fields with ASP.NET control ids. The
# ``body_ctl00_`` prefix is generated by the page's control tree, so the
# suffix is matched rather than the whole id: a gym whose page nests the
# controls differently still resolves.
_PAID_UNTIL_RE = re.compile(
    r'id="[^"]*CtlPagadoHasta"[^>]*>\s*([0-3]?\d/[01]?\d/\d{4})\s*<', re.IGNORECASE
)
_PERIOD_TEXT_RE = re.compile(r'id="[^"]*CtlPeriodo"[^>]*>\s*([^<]*)<', re.IGNORECASE)
_BALANCE_RE = re.compile(r'data-id="puntosReserva"[^>]*>\s*(\d+)\s*<', re.IGNORECASE)

# Month names are read only to confirm that the derived period matches
# the one the gym printed. They never produce the dates themselves, so a
# page served in a language absent from this table degrades to the
# weaker day-only check rather than to a wrong range.
_MONTH_NAMES: dict[str, int] = {
    name: index
    for index, names in enumerate(
        (
            ("enero", "january"),
            ("febrero", "february"),
            ("marzo", "march"),
            ("abril", "april"),
            ("mayo", "may"),
            ("junio", "june"),
            ("julio", "july"),
            ("agosto", "august"),
            ("septiembre", "setiembre", "september"),
            ("octubre", "october"),
            ("noviembre", "november"),
            ("diciembre", "december"),
        ),
        start=1,
    )
    for name in names
}


@dataclass(frozen=True)
class PointsSummary:
    """What the gym's own points page states about this athlete.

    Both fields are read, never derived. The balance in particular is
    published by the gym, which is why the statistics page shows it as a
    fact while everything it computes about points stays an estimate
    (ADR-0015).

    ``period`` is ``None`` when the page's own wording does not confirm
    the derived range, because offering a wrong billing period is worse
    than offering none (FR-031).
    """

    balance: int | None
    period: tuple[date, date] | None


def read_points_summary(html: str) -> PointsSummary:
    """Read the points balance and the billing period from the page.

    The period end comes from the numeric "paid until" date rather than
    from the printed sentence, so the range does not depend on a
    localized month name. The start is derived as the day after the same
    point one month earlier, and is accepted only when the printed
    sentence agrees with it. A tariff that is not monthly therefore
    yields no period instead of a plausible-looking wrong one.
    """
    balance_match = _BALANCE_RE.search(html)
    balance = int(balance_match.group(1)) if balance_match else None

    paid_until = _PAID_UNTIL_RE.search(html)
    if paid_until is None:
        return PointsSummary(balance=balance, period=None)
    try:
        end = datetime.strptime(paid_until.group(1), "%d/%m/%Y").date()
    except ValueError:
        return PointsSummary(balance=balance, period=None)

    start = _day_after_one_month_earlier(end)
    printed = _PERIOD_TEXT_RE.search(html)
    if printed is None or not _period_matches(printed.group(1), start, end):
        return PointsSummary(balance=balance, period=None)
    return PointsSummary(balance=balance, period=(start, end))


def _day_after_one_month_earlier(end: date) -> date:
    """Return the first day of the period ending on ``end``.

    The day is clamped to the length of the earlier month so a period
    ending on the 31st does not ask for a 31st that does not exist.
    """
    year, month = (end.year, end.month - 1) if end.month > 1 else (end.year - 1, 12)
    day = min(end.day, monthrange(year, month)[1])
    return date(year, month, day) + timedelta(days=1)


def _period_matches(printed: str, start: date, end: date) -> bool:
    """Check the derived range against the sentence the gym printed.

    The days are digits and are always checked. The months are words:
    when both are recognised they are checked too, which is what catches
    a non-monthly tariff whose day numbers happen to line up.
    """
    days = [int(value) for value in re.findall(r"\d{1,2}", printed)]
    if days[:2] != [start.day, end.day]:
        return False
    months = [
        _MONTH_NAMES[word]
        for word in re.findall(r"[^\W\d_]+", printed.lower(), flags=re.UNICODE)
        if word in _MONTH_NAMES
    ]
    if len(months) != 2:
        return True
    return months == [start.month, end.month]
