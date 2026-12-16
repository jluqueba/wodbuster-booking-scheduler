"""Unit tests for :class:`BookingExecutor` (US1.3, US1.6, US1.7).

Drives the state machine end-to-end with:

- A synchronous fake WodBuster client whose responses are scripted.
- An in-memory session factory that captures ``persist_outcome``
  invocations without a real DB.

That combination lets each test focus on one state transition —
primary granted, primary full + second shot granted, cookie invalid,
class not visible after retry, unknown Res escalation, etc.

Real Postgres coverage of the writer lives in
``tests/component/test_booking_outcomes.py``.
"""

from __future__ import annotations

import types as _types
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from wodbuster_worker.booking.executor import (
    BookingExecutor,
    BookingExecutorProvider,
    protection_key,
)
from wodbuster_worker.booking.overrides import OverridePlan, effective_slot_for
from wodbuster_worker.persistence.models import SchedulerRule
from wodbuster_worker.scheduler.clock import midnight_utc_ticks
from wodbuster_worker.wodbuster_client.client import (
    BookingActionResponse,
    LoadClassResponse,
    WodBusterAuthError,
    WodBusterClientFactory,
    WodBusterTransportError,
)

# Capture the real ``_align_to_publication`` at import time — the
# autouse ``_skip_alignment`` fixture replaces it during every test,
# but the alignment tests need the real body. Rebinding via
# ``types.MethodType`` in each of those tests gives the instance
# back the unpatched implementation without disturbing the class.
_REAL_ALIGN_TO_PUBLICATION = BookingExecutor._align_to_publication


@pytest.fixture(autouse=True)
def _no_vacation_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the US7.2 skip guard to "no covering window".

    The guard opens a session against ``self._session_factory`` — in
    unit tests that factory yields a ``MagicMock`` whose attribute
    accesses return truthy sentinels. Without an explicit patch the
    guard would treat every rule as vacation-shielded and every test
    would terminate as ``skipped``. Tests that need to exercise the
    guard's positive branch override this fixture locally.
    """
    monkeypatch.setattr(
        "wodbuster_worker.booking.executor.find_covering_window",
        lambda session, *, gym_account_id, target_slot: None,
    )


@pytest.fixture(autouse=True)
def _skip_alignment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default the US1.5 countdown alignment to a no-op.

    Alignment issues an extra ``LoadClass`` call at the top of
    :meth:`BookingExecutor.book`. Existing tests script a precise
    number of responses for the primary + second-shot attempts;
    without this patch every scripted response would be off by one.
    Tests that exercise alignment explicitly clear the patch by
    replacing ``BookingExecutor._align_to_publication`` on the
    instance they build.
    """
    monkeypatch.setattr(
        "wodbuster_worker.booking.executor.BookingExecutor._align_to_publication",
        lambda self, *, cookie, ticks, rule_id: None,
    )


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


@dataclass
class _FakeClient:
    """Scripted WodBuster client.

    ``load_class_responses`` is popped left-to-right on each call.
    A remaining ``LoadClassResponse`` is returned; an exception is
    raised. When exhausted the last value is repeated so a long
    retry loop does not blow up unless the test intends to.

    ``inscribir_responses`` follows the same rule.
    """

    load_class_responses: list[Any] = field(default_factory=list)
    inscribir_responses: list[Any] = field(default_factory=list)
    load_class_calls: list[dict[str, Any]] = field(default_factory=list)
    inscribir_calls: list[dict[str, Any]] = field(default_factory=list)

    def load_class(self, cookie_value: str, ticks: int) -> LoadClassResponse:
        self.load_class_calls.append({"cookie": cookie_value, "ticks": ticks})
        return self._pop(self.load_class_responses)

    def inscribir(
        self, cookie_value: str, *, class_id: str | int, ticks: int
    ) -> BookingActionResponse:
        self.inscribir_calls.append({"cookie": cookie_value, "class_id": class_id, "ticks": ticks})
        return self._pop(self.inscribir_responses)

    @staticmethod
    def _pop(script: list[Any]) -> Any:
        if not script:
            raise AssertionError("fake client: no scripted response remaining")
        value = script[0] if len(script) == 1 else script.pop(0)
        if isinstance(value, Exception):
            raise value
        return value


class _RecordingWriter:
    """Captures :func:`persist_outcome` invocations from the executor.

    We monkeypatch the writer symbol on the executor module so the
    state machine's own return value (a stub outcome) drives
    :class:`BookingResult` construction without a real Postgres.
    """

    def __init__(self, next_outcome_id: int = 100) -> None:
        self._next_id = next_outcome_id
        self.calls: list[dict[str, Any]] = []

    def __call__(self, session: Any, **kwargs: Any) -> Any:
        self._next_id += 1
        self.calls.append({"session": session, **kwargs})
        stub = MagicMock()
        stub.id = self._next_id
        return stub


class _FakeCookieStore:
    def __init__(self, cookie: str | None) -> None:
        self._cookie = cookie
        # Recorded so a test can assert an exit path never reached the
        # cookie load at all, not merely that it booked nothing.
        self.loads: list[int] = []

    def load(self, session: Any, gym_account_id: int) -> str | None:
        self.loads.append(gym_account_id)
        return self._cookie


@contextmanager
def _session_ctx() -> Iterator[Any]:
    """Session factory that yields a MagicMock supporting ``.commit()``."""
    session = MagicMock()
    yield session


def _executor(
    *,
    load_class_responses: list[Any] | None = None,
    inscribir_responses: list[Any] | None = None,
    cookie: str | None = "cookie-abc",
    writer: _RecordingWriter | None = None,
    operator_idu: str | None = None,
    retry_interval_s: float = 0.0,
    retry_timeout_s: float = 0.05,
    monkeypatch: pytest.MonkeyPatch | None = None,
    time_series: list[float] | None = None,
) -> tuple[BookingExecutor, _FakeClient, _RecordingWriter]:
    client = _FakeClient(
        load_class_responses=load_class_responses or [],
        inscribir_responses=inscribir_responses or [],
    )
    writer = writer or _RecordingWriter()
    if monkeypatch is not None:
        monkeypatch.setattr("wodbuster_worker.booking.executor.persist_outcome", writer)

    time_iter = iter(time_series or [])
    # Once the scripted series is exhausted, advance in large steps so
    # a retry loop that expects wall-clock progress terminates instead
    # of spinning forever.
    fallback_counter = [1000.0]

    def _time() -> float:
        try:
            return next(time_iter)
        except StopIteration:
            fallback_counter[0] += 1000.0
            return fallback_counter[0]

    ex = BookingExecutor(
        client=client,
        session_factory=_session_ctx,
        cookie_store=_FakeCookieStore(cookie),  # type: ignore[arg-type]
        operator_idu=operator_idu,
        retry_interval_s=retry_interval_s,
        retry_timeout_s=retry_timeout_s,
        sleep=lambda _s: None,
        time_source=_time if time_series else lambda: 0.0,
    )
    return ex, client, writer


def _rule(
    *,
    class_type: str = "WOD",
    class_time: str = "21:30",
    second_shot_class_type: str | None = None,
    second_shot_class_time: str | None = None,
) -> SchedulerRule:
    """Build a rule without touching Postgres (uses SQLAlchemy transient state)."""
    rule = SchedulerRule(
        gym_account_id=1,
        day_of_week=2,
        class_type=class_type,
        class_time=class_time,
        booking_opens_days_before=2,
        booking_opens_at="21:30",
        second_shot_class_type=second_shot_class_type,
        second_shot_class_time=second_shot_class_time,
        active=True,
    )
    # Assign a synthetic id so BookingOutcome rows can reference it.
    rule.id = 42
    return rule


def _load_class_payload(
    *,
    slots: list[dict[str, Any]] | None = None,
) -> LoadClassResponse:
    """Build a LoadClass response wrapping ``slots`` in the real shape.

    Real payload nests instances under ``Data[i].Valores[j].Valor``.
    Callers pass a flat list of instance dicts; this helper groups
    them into buckets by ``HoraComienzo`` and wraps each under the
    ``Valor`` layer.
    """
    if slots is None:
        slots = [
            {
                "Id": 45654,
                "Nombre": "WOD",
                "HoraComienzo": "21:30:00",
                "TipoEstado": "Inscribible",
                "Plazas": 16,
                "AtletasEnListaDeEspera": 0,
            }
        ]
    buckets: dict[str, list[dict[str, Any]]] = {}
    for slot in slots:
        hora = slot.get("HoraComienzo", "00:00:00")
        buckets.setdefault(hora, []).append({"Valor": slot})
    data = [{"Hora": hora, "Valores": valores} for hora, valores in buckets.items()]
    return LoadClassResponse(
        status_code=200,
        latency_ms=10.0,
        payload={"Data": data, "SegundosHastaPublicacion": -100.0},
    )


def _inscribir_ok(res: str = "Ok") -> BookingActionResponse:
    return BookingActionResponse(
        status_code=200,
        latency_ms=25.0,
        outcome="granted",
        raw_res=res,
        payload={"Res": res, "Data": []},
    )


def _inscribir_full() -> BookingActionResponse:
    return BookingActionResponse(
        status_code=200,
        latency_ms=25.0,
        outcome="full",
        raw_res="Completa",
        payload={"Res": "Completa", "Data": []},
    )


def _inscribir_cookie_invalid() -> BookingActionResponse:
    return BookingActionResponse(
        status_code=200,
        latency_ms=25.0,
        outcome="cookie_invalid",
        raw_res="SinAcceso",
        payload={"Res": "SinAcceso"},
    )


def _inscribir_unknown() -> BookingActionResponse:
    return BookingActionResponse(
        status_code=200,
        latency_ms=25.0,
        outcome="unknown",
        raw_res="Weirdness",
        payload={"Res": "Weirdness"},
    )


# Operator identity used by the enrollment-based success tests. The
# ``idu`` travels dash-free; the athlete ``Url`` carries the dashed GUID.
_OP_IDU = "aae990e4fa584cfc894de204f0e37605"
_OP_GUID = "aae990e4-fa58-4cfc-894d-e204f0e37605"


def _inscribir_res_none() -> BookingActionResponse:
    """Mirror the production booking response: a 200 whose ``Res`` is a
    non-string (so the classifier yields ``unknown``) plus the full
    calendar body under ``Data``."""
    return BookingActionResponse(
        status_code=200,
        latency_ms=25.0,
        outcome="unknown",
        raw_res=None,
        payload={"Res": True, "Data": []},
    )


def _load_class_enrolled(
    *,
    slot_id: int | str = 45654,
    hora: str = "21:30:00",
    nombre: str = "WOD",
    plazas: int = 16,
    enrolled: bool = True,
    occupied: int = 1,
) -> LoadClassResponse:
    """LoadClass payload whose slot ``slot_id`` carries an
    ``AtletasEntrenando`` list; the operator is present iff ``enrolled``.
    """
    athletes: list[dict[str, Any]] = []
    if enrolled:
        athletes.append(
            {"Id": 94, "DisplayName": "Luque", "Url": f"/athlete/athletes.aspx?gid={_OP_GUID}"}
        )
    while len(athletes) < occupied:
        i = len(athletes)
        athletes.append(
            {
                "Id": 1000 + i,
                "DisplayName": f"Other{i}",
                "Url": f"/athlete/athletes.aspx?gid=stranger-{i}",
            }
        )
    return _load_class_payload(
        slots=[
            {
                "Id": slot_id,
                "Nombre": nombre,
                "HoraComienzo": hora,
                "Plazas": plazas,
                "AtletasEntrenando": athletes,
            }
        ]
    )


# ---------------------------------------------------------------------------
# Happy-path tests
# ---------------------------------------------------------------------------


def test_primary_slot_granted_persists_granted_with_index_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, client, writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert result.fallback_index == 0
    # Exactly one inscribir call (no fallback walk).
    assert len(client.inscribir_calls) == 1
    assert client.inscribir_calls[0]["class_id"] == 45654
    # Writer received the granted terminal.
    call = writer.calls[0]
    assert call["terminal_status"] == "granted"
    assert call["granted_fallback_index"] == 0
    assert "Booked WOD" in call["telegram_text"]


def test_primary_full_walks_to_second_shot_and_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, client, writer = _executor(
        load_class_responses=[
            # Primary find: WOD present.
            _load_class_payload(),
            # Second-shot find: different class type at 20:30.
            _load_class_payload(
                slots=[
                    {
                        "Id": 88888,
                        "Nombre": "Halterofilia",
                        "HoraComienzo": "20:30:00",
                        "TipoEstado": "Inscribible",
                    }
                ]
            ),
        ],
        inscribir_responses=[_inscribir_full(), _inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(
            second_shot_class_type="Halterofilia",
            second_shot_class_time="20:30",
        ),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "granted"
    assert result.fallback_index == 1
    assert [c["class_id"] for c in client.inscribir_calls] == [45654, 88888]
    call = writer.calls[0]
    assert call["target_class"] == "Halterofilia"
    assert call["granted_fallback_index"] == 1
    assert "second shot" in call["telegram_text"]


def test_primary_full_no_second_shot_persists_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[_inscribir_full()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "full"
    assert result.fallback_index is None
    assert writer.calls[0]["terminal_status"] == "full"
    assert "was full" in writer.calls[0]["telegram_text"]


def test_primary_full_second_shot_also_full_persists_full_for_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, writer = _executor(
        load_class_responses=[
            _load_class_payload(),
            _load_class_payload(
                slots=[
                    {
                        "Id": 88888,
                        "Nombre": "Halterofilia",
                        "HoraComienzo": "20:30:00",
                        "TipoEstado": "Inscribible",
                    }
                ]
            ),
        ],
        inscribir_responses=[_inscribir_full(), _inscribir_full()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(
            second_shot_class_type="Halterofilia",
            second_shot_class_time="20:30",
        ),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "full"
    call = writer.calls[0]
    assert call["target_class"] == "Halterofilia"


# ---------------------------------------------------------------------------
# Failure-mode tests
# ---------------------------------------------------------------------------


def test_missing_cookie_short_circuits_to_cookie_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, client, writer = _executor(
        cookie=None,
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "cookie_invalid"
    # No HTTP call was ever made.
    assert client.load_class_calls == []
    assert client.inscribir_calls == []
    assert writer.calls[0]["response_payload"] == "no cookie on file"


def test_vacation_skip_guard_short_circuits_before_wodbuster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """US7.2: an open vacation window covering ``target_slot`` yields a
    ``skipped`` terminal and no upstream call."""
    ex, client, writer = _executor(monkeypatch=monkeypatch)

    fake_window = MagicMock()
    fake_window.id = 77
    monkeypatch.setattr(
        "wodbuster_worker.booking.executor.find_covering_window",
        lambda session, *, gym_account_id, target_slot: fake_window,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "skipped"
    assert client.load_class_calls == []
    assert client.inscribir_calls == []
    assert writer.calls[0]["terminal_status"] == "skipped"
    assert writer.calls[0]["response_payload"] == "vacation window #77"


def test_vacation_skip_guard_absent_lets_booking_proceed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No covering window → booking flow continues normally."""
    ex, client, writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    monkeypatch.setattr(
        "wodbuster_worker.booking.executor.find_covering_window",
        lambda session, *, gym_account_id, target_slot: None,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert len(client.inscribir_calls) == 1
    assert writer.calls[0]["terminal_status"] == "granted"


def test_inscribir_cookie_invalid_res_marks_terminal_cookie_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[_inscribir_cookie_invalid()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "cookie_invalid"
    assert writer.calls[0]["target_class"] == "WOD"


def test_inscribir_auth_error_maps_to_cookie_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[WodBusterAuthError("redirected to login")],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "cookie_invalid"
    assert "auth error" in writer.calls[0]["response_payload"]


def test_inscribir_transport_error_maps_to_upstream_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, _writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[WodBusterTransportError("timeout")],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "upstream_unavailable"


def test_inscribir_unknown_res_escalates_to_upstream_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[_inscribir_unknown()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "upstream_unavailable"
    # The raw Res string is preserved on the response_payload so the
    # classifier table can be extended after post-mortem.
    assert "Weirdness" in writer.calls[0]["response_payload"]


# ---------------------------------------------------------------------------
# Enrollment-based success detection (Res / TipoEstado proved unreliable)
# ---------------------------------------------------------------------------


def test_res_none_but_operator_enrolled_persists_granted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production regression: the booking response carries a non-string
    ``Res`` (classifier -> ``unknown``) yet the confirming read shows the
    operator enrolled. The old code reported ``upstream_unavailable``;
    the fix must persist ``granted``."""
    ex, client, writer = _executor(
        load_class_responses=[
            _load_class_payload(),  # primary find
            _load_class_enrolled(enrolled=True),  # confirming read
        ],
        inscribir_responses=[_inscribir_res_none()],
        operator_idu=_OP_IDU,
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert result.fallback_index == 0
    call = writer.calls[0]
    assert call["terminal_status"] == "granted"
    assert "enrolled=confirmed" in call["response_payload"]
    # inscribir response had no Data, so a confirming LoadClass read fired.
    assert len(client.load_class_calls) == 2


def test_opaque_id_booking_confirms_after_identifier_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = _load_class_enrolled(slot_id="A" * 111, enrolled=False)
    confirmed = _load_class_enrolled(slot_id="B" * 111, enrolled=True)
    ex, client, _writer = _executor(
        load_class_responses=[initial, confirmed],
        inscribir_responses=[_inscribir_res_none()],
        operator_idu=_OP_IDU,
        time_series=[0.0],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert [call["class_id"] for call in client.inscribir_calls] == ["A" * 111]


def test_opaque_id_ambiguous_confirmation_does_not_repeat_or_claim_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    initial = _load_class_enrolled(slot_id="A" * 111, enrolled=False)
    ambiguous = _load_class_enrolled(slot_id="B" * 111, enrolled=True)
    entries = ambiguous.payload["Data"][0]["Valores"]
    entries.append({"Valor": {**entries[0]["Valor"], "Id": "C" * 111}})
    ex, client, _writer = _executor(
        load_class_responses=[initial, ambiguous],
        inscribir_responses=[_inscribir_ok()],
        operator_idu=_OP_IDU,
        time_series=[0.0],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="20:30"),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "upstream_unavailable"
    assert len(client.inscribir_calls) == 1


@pytest.mark.parametrize("confirmation", ["missing_idu", "full", "missing_athletes"])
def test_opaque_id_unconfirmed_booking_does_not_try_second_shot(
    confirmation: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = _load_class_enrolled(slot_id="A" * 111, enrolled=False)
    loaded = _load_class_enrolled(slot_id="B" * 111, enrolled=False, plazas=1, occupied=1)
    if confirmation == "missing_athletes":
        del loaded.payload["Data"][0]["Valores"][0]["Valor"]["AtletasEntrenando"]
    ex, client, _writer = _executor(
        load_class_responses=[initial, loaded],
        inscribir_responses=[_inscribir_full()],
        operator_idu=None if confirmation == "missing_idu" else _OP_IDU,
        time_series=[0.0],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="20:30"),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "upstream_unavailable"
    assert len(client.inscribir_calls) == 1


def test_inscribir_response_already_shows_enrollment_skips_confirming_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the mutating response already lists the operator, no extra
    confirming LoadClass read is issued."""
    enrolled_payload = _load_class_enrolled(enrolled=True).payload
    inscribir = BookingActionResponse(
        status_code=200,
        latency_ms=25.0,
        outcome="unknown",
        raw_res=None,
        payload=enrolled_payload,
    )
    ex, client, _writer = _executor(
        load_class_responses=[_load_class_payload()],  # only the primary find
        inscribir_responses=[inscribir],
        operator_idu=_OP_IDU,
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    # Only the primary-find call; the inscribir response was conclusive.
    assert len(client.load_class_calls) == 1


def test_not_enrolled_and_slot_full_persists_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, writer = _executor(
        load_class_responses=[
            _load_class_payload(),
            _load_class_enrolled(enrolled=False, occupied=16, plazas=16),  # full
        ],
        inscribir_responses=[_inscribir_res_none()],
        operator_idu=_OP_IDU,
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "full"
    assert "was full" in writer.calls[0]["telegram_text"]


def test_not_enrolled_and_not_full_persists_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, _writer = _executor(
        load_class_responses=[
            _load_class_payload(),
            _load_class_enrolled(enrolled=False, occupied=3, plazas=16),  # room left
        ],
        inscribir_responses=[_inscribir_res_none()],
        operator_idu=_OP_IDU,
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "upstream_unavailable"


def test_confirming_read_failure_falls_back_to_res_classifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the confirming LoadClass read raises, classification falls back
    to the Res outcome rather than crashing."""
    ex, _client, _writer = _executor(
        load_class_responses=[
            _load_class_payload(),  # primary find
            WodBusterTransportError("boom"),  # confirming read fails
        ],
        inscribir_responses=[_inscribir_ok()],  # recognised granted Res
        operator_idu=_OP_IDU,
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"


def test_enrolled_takes_priority_over_full_second_shot_not_walked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmed enrollment is terminal even when a second shot is
    configured — the walk only happens on a full primary."""
    ex, client, _writer = _executor(
        load_class_responses=[
            _load_class_payload(),
            _load_class_enrolled(enrolled=True),
        ],
        inscribir_responses=[_inscribir_res_none()],
        operator_idu=_OP_IDU,
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="20:30"),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "granted"
    assert result.fallback_index == 0
    assert len(client.inscribir_calls) == 1


# ---------------------------------------------------------------------------
# Class-not-visible retry policy (US1.7)
# ---------------------------------------------------------------------------


def test_class_not_visible_retries_until_deadline_then_marks_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # LoadClass keeps returning an empty Data list.
    empty = _load_class_payload(slots=[])
    ex, client, _writer = _executor(
        load_class_responses=[empty],  # single value, repeated
        # No inscribir needed — the executor never reaches it.
        cookie="cookie-abc",
        monkeypatch=monkeypatch,
        # 5s interval, 20s budget → four attempts and out.
        retry_interval_s=5.0,
        retry_timeout_s=20.0,
        time_series=[0.0, 5.0, 5.0, 10.0, 10.0, 15.0, 15.0, 20.0, 20.0, 25.0],
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "class_not_visible"
    # Bounded number of load_class calls (the loop must terminate).
    assert 2 <= len(client.load_class_calls) <= 10
    assert client.inscribir_calls == []


def test_class_becomes_visible_on_retry_and_gets_booked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty = _load_class_payload(slots=[])
    good = _load_class_payload()
    ex, client, _writer = _executor(
        load_class_responses=[empty, good],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
        retry_interval_s=1.0,
        retry_timeout_s=10.0,
        time_series=[0.0, 1.0, 1.0, 2.0, 2.0, 3.0],
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    # Two LoadClass calls: first empty, second returned the slot.
    assert len(client.load_class_calls) == 2
    assert len(client.inscribir_calls) == 1


def test_transport_error_during_find_retries_then_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = _load_class_payload()
    ex, client, _writer = _executor(
        load_class_responses=[WodBusterTransportError("blip"), good],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
        retry_interval_s=1.0,
        retry_timeout_s=10.0,
        time_series=[0.0, 1.0, 1.0, 2.0, 2.0, 3.0],
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert len(client.load_class_calls) == 2


def test_second_shot_not_visible_terminates_after_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = _load_class_payload()
    empty = _load_class_payload(slots=[])
    ex, _client, writer = _executor(
        load_class_responses=[primary, empty],
        inscribir_responses=[_inscribir_full()],
        monkeypatch=monkeypatch,
        retry_interval_s=1.0,
        retry_timeout_s=2.0,
        time_series=[0.0, 1.0, 1.0, 2.0, 2.0, 3.0],
    )

    result = ex.book(
        rule=_rule(
            second_shot_class_type="Halterofilia",
            second_shot_class_time="20:30",
        ),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "class_not_visible"
    assert writer.calls[0]["target_class"] == "Halterofilia"


# ---------------------------------------------------------------------------
# Guardrails
# ---------------------------------------------------------------------------


def test_naive_target_slot_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, _client, _writer = _executor(monkeypatch=monkeypatch)

    with pytest.raises(ValueError, match="timezone-aware"):
        ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30))


def test_ticks_derived_from_utc_midnight_of_target_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ex, client, _writer = _executor(
        load_class_responses=[_load_class_payload()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    # 2026-07-15 21:30 UTC → midnight UTC = 2026-07-15 00:00 UTC.
    expected_ticks = int(datetime(2026, 7, 15, tzinfo=UTC).timestamp())
    ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert client.load_class_calls[0]["ticks"] == expected_ticks
    assert client.inscribir_calls[0]["ticks"] == expected_ticks


# ---------------------------------------------------------------------------
# US1.5 countdown alignment
# ---------------------------------------------------------------------------


def _aligned_payload(seconds_until: float) -> LoadClassResponse:
    """LoadClass response scripted with a specific countdown value."""
    base = _load_class_payload()
    return LoadClassResponse(
        status_code=base.status_code,
        latency_ms=base.latency_ms,
        payload={**base.payload, "SegundosHastaPublicacion": seconds_until},
    )


def test_alignment_polls_until_countdown_below_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Executor polls LoadClass while ``SegundosHastaPublicacion`` is
    above the threshold, then hands off to the primary attempt."""
    sleeps: list[float] = []
    ex, client, writer = _executor(
        load_class_responses=[
            _aligned_payload(15.0),
            _aligned_payload(8.0),
            _aligned_payload(0.1),
            _load_class_payload(),  # primary attempt's own LoadClass
        ],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    ex._align_to_publication = _types.MethodType(_REAL_ALIGN_TO_PUBLICATION, ex)  # type: ignore[method-assign]
    ex._sleep = sleeps.append  # type: ignore[method-assign]

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    # Three alignment polls (15s -> 8s -> 0.1s aligned) + one primary
    # LoadClass = four total.
    assert len(client.load_class_calls) == 4
    # Two sleeps between the three alignment polls; no sleep after
    # the aligned poll.
    assert len(sleeps) == 2
    assert writer.calls[0]["terminal_status"] == "granted"


def test_alignment_absent_countdown_falls_through_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ``SegundosHastaPublicacion`` skips alignment, so the
    booking flow keeps working against servers that do not surface
    the countdown."""
    sleeps: list[float] = []
    # Default ``_load_class_payload`` uses ``-100.0`` for the field,
    # which is below the threshold — alignment exits on the first
    # poll. Verifies the "aligned on first check" branch.
    ex, client, _writer = _executor(
        load_class_responses=[_load_class_payload(), _load_class_payload()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    ex._align_to_publication = _types.MethodType(_REAL_ALIGN_TO_PUBLICATION, ex)  # type: ignore[method-assign]
    ex._sleep = sleeps.append  # type: ignore[method-assign]

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert len(client.load_class_calls) == 2  # 1 alignment + 1 primary
    assert sleeps == []


def test_alignment_deadline_bail_still_runs_booking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A publication clock stuck above the threshold does not block
    the executor: alignment gives up after ``alignment_deadline_s``
    and hands off to the primary attempt anyway."""
    time_series: list[float] = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 10.0]
    sleeps: list[float] = []
    ex, client, writer = _executor(
        load_class_responses=[
            _aligned_payload(30.0),
            _aligned_payload(30.0),
            _aligned_payload(30.0),
            _load_class_payload(),  # primary attempt's LoadClass
        ],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
        time_series=time_series,
    )
    ex._align_to_publication = _types.MethodType(_REAL_ALIGN_TO_PUBLICATION, ex)  # type: ignore[method-assign]
    ex._alignment_deadline_s = 4.0  # type: ignore[attr-defined]
    ex._sleep = sleeps.append  # type: ignore[method-assign]

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    # Booking still fires; deadline is a safety net, not a failure.
    assert writer.calls[0]["terminal_status"] == "granted"
    # At least one alignment poll happened before the deadline hit.
    assert len(client.load_class_calls) >= 2


def test_alignment_upstream_error_swallowed_and_booking_proceeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient upstream error during alignment lets the primary
    attempt run — that path already surfaces terminal statuses."""
    ex, client, writer = _executor(
        load_class_responses=[
            WodBusterTransportError("connection reset"),
            _load_class_payload(),  # primary attempt succeeds
        ],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    ex._align_to_publication = _types.MethodType(_REAL_ALIGN_TO_PUBLICATION, ex)  # type: ignore[method-assign]

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert len(client.load_class_calls) == 2
    assert writer.calls[0]["terminal_status"] == "granted"


# ---------------------------------------------------------------------------
# BookingExecutorProvider — per-gym-account isolation (P2, ADR-0007)
# ---------------------------------------------------------------------------


def test_provider_isolates_and_caches_executors_per_gym_account() -> None:
    """Each gym account resolves to its own executor bound to that gym's
    client + idu, cached by ``(gym_slug, idu)`` so bookings never cross
    gym boundaries."""
    built: list[tuple[str, str]] = []

    def builder(gym: str, idu: str) -> Any:
        built.append((gym, idu))
        return MagicMock()

    provider = BookingExecutorProvider(
        client_factory=WodBusterClientFactory(builder=builder),
        session_factory=MagicMock(),
        cookie_store=MagicMock(),
    )

    gym_a = _types.SimpleNamespace(gym_slug="adwork", idu="idu-a")
    gym_b = _types.SimpleNamespace(gym_slug="antworktrainingcenter", idu="idu-b")

    ex_a1 = provider.for_gym_account(gym_a)
    ex_a2 = provider.for_gym_account(gym_a)
    ex_b = provider.for_gym_account(gym_b)

    assert ex_a1 is ex_a2  # cached per gym account
    assert ex_a1 is not ex_b  # isolated per gym
    # One client built per distinct gym account, each carrying its own idu.
    assert built == [("adwork", "idu-a"), ("antworktrainingcenter", "idu-b")]
    # Each executor is bound to its gym account's idu (enrollment check).
    assert ex_a1._operator_idu == "idu-a"
    assert ex_b._operator_idu == "idu-b"


# ---------------------------------------------------------------------------
# Single-day override (T-BDO-009, ADR-0012)
# ---------------------------------------------------------------------------


def _override(
    *,
    class_type: str | None = None,
    class_time: str | None = None,
    skip_day: bool = False,
    suppress_second_shot: bool = False,
) -> OverridePlan:
    return OverridePlan(
        override_id=9,
        rule_id=42,
        target_date=date(2026, 7, 15),
        class_type=class_type,
        class_time=class_time,
        skip_day=skip_day,
        validated=True,
        suppress_second_shot=suppress_second_shot,
    )


def _mixed_schedule() -> LoadClassResponse:
    """Published day carrying every pair the override tests can contest.

    Four distinct ``(class type, start time)`` combinations means the
    booked ``class_id`` alone identifies which pair the executor chose.
    """
    return _load_class_payload(
        slots=[
            {"Id": 45654, "Nombre": "WOD", "HoraComienzo": "21:30:00"},
            {"Id": 77777, "Nombre": "WOD", "HoraComienzo": "19:00:00"},
            {"Id": 88888, "Nombre": "Halterofilia", "HoraComienzo": "21:30:00"},
            {"Id": 99999, "Nombre": "Halterofilia", "HoraComienzo": "19:00:00"},
        ]
    )


def test_no_override_contests_the_rule_pair_and_sources_the_outcome_to_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-010 regression guard: without an override the executor books the
    rule's own pair out of a schedule that also publishes three decoys, and
    persists ``outcome_source="rule"``."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(rule=_rule(), target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC))

    assert result.terminal_status == "granted"
    assert [c["class_id"] for c in client.inscribir_calls] == [45654]
    call = writer.calls[0]
    assert call["outcome_source"] == "rule"
    assert call["target_class"] == "WOD"


def test_time_override_contests_the_override_slot_and_sources_the_outcome_to_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-010, CC-001 trigger half: a time-only override keeps the rule's
    class type and books it at the override's time."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(),
        # The scheduler already resolved the effective slot before calling.
        target_slot=datetime(2026, 7, 15, 19, 0, tzinfo=UTC),
        override=_override(class_time="19:00"),
    )

    assert result.terminal_status == "granted"
    assert [c["class_id"] for c in client.inscribir_calls] == [77777]
    call = writer.calls[0]
    assert call["outcome_source"] == "override"
    assert call["target_class"] == "WOD"
    assert call["target_slot"] == datetime(2026, 7, 15, 19, 0, tzinfo=UTC)


def test_type_override_contests_the_override_class_at_the_rule_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-010: a type-only override changes what is contested, not when."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(class_type="Halterofilia"),
    )

    assert result.terminal_status == "granted"
    assert [c["class_id"] for c in client.inscribir_calls] == [88888]
    call = writer.calls[0]
    assert call["outcome_source"] == "override"
    assert call["target_class"] == "Halterofilia"


def test_override_changing_both_contests_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-010: type and time move together on the same plan."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 19, 0, tzinfo=UTC),
        override=_override(class_type="Halterofilia", class_time="19:00"),
    )

    assert result.terminal_status == "granted"
    assert [c["class_id"] for c in client.inscribir_calls] == [99999]
    assert writer.calls[0]["target_class"] == "Halterofilia"
    assert writer.calls[0]["outcome_source"] == "override"


def test_vacation_guard_wins_over_an_override_and_stays_sourced_to_the_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-029, CC-014 executor half: vacation is the first exit even on a day
    carrying an override, and the skip is attributed to the rule."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    fake_window = MagicMock()
    fake_window.id = 77
    monkeypatch.setattr(
        "wodbuster_worker.booking.executor.find_covering_window",
        lambda session, *, gym_account_id, target_slot: fake_window,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 19, 0, tzinfo=UTC),
        override=_override(class_type="Halterofilia", class_time="19:00"),
    )

    assert result.terminal_status == "skipped"
    assert client.load_class_calls == []
    assert client.inscribir_calls == []
    call = writer.calls[0]
    assert call["outcome_source"] == "rule"
    assert call["target_class"] == "WOD"


def test_second_shot_keeps_the_rule_pair_and_is_never_retargeted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CC-009, ADR-0012 Decision 6 (AMB-001): the chain is override target,
    rule primary, rule second shot, and the second shot contests the pair
    configured on the rule rather than the override's values.

    Rewritten from its T-BDO-009 form, where the override's ``full`` walked
    straight to the second shot because the rule primary was not yet a
    candidate.
    """
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_full(), _inscribir_full(), _inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(
            second_shot_class_type="Halterofilia",
            second_shot_class_time="21:30",
        ),
        target_slot=datetime(2026, 7, 15, 19, 0, tzinfo=UTC),
        override=_override(class_time="19:00"),
    )

    assert result.terminal_status == "granted"
    assert result.fallback_index == 1
    # 77777 = the override's WOD 19:00, 45654 = the rule's own WOD 21:30,
    # 88888 = the rule's second shot. 99999 (Halterofilia at the override's
    # time) is the re-targeted pair option 6B would have contested; it never
    # appears.
    assert [c["class_id"] for c in client.inscribir_calls] == [77777, 45654, 88888]
    assert 99999 not in [c["class_id"] for c in client.inscribir_calls]
    call = writer.calls[0]
    assert call["target_class"] == "Halterofilia"
    assert call["outcome_source"] == "override_fallback"
    assert call["fallback_reason"] == "full"


def test_override_target_full_advances_to_the_rule_primary_not_the_second_shot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-BDO-013 acceptance: a full override target consumes the middle step
    of the chain before the second shot is even considered."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_full(), _inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(
            second_shot_class_type="Halterofilia",
            second_shot_class_time="21:30",
        ),
        target_slot=datetime(2026, 7, 15, 19, 0, tzinfo=UTC),
        override=_override(class_time="19:00"),
    )

    assert result.terminal_status == "granted"
    assert result.fallback_index == 0
    assert [c["class_id"] for c in client.inscribir_calls] == [77777, 45654]
    call = writer.calls[0]
    assert call["target_class"] == "WOD"
    assert call["outcome_source"] == "override_fallback"


def test_suppress_second_shot_shortens_the_chain_for_that_date_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CC-010, FR-017, FR-018: the suppression mark drops the last candidate
    for this execution and leaves the rule's own configuration untouched."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_full(), _inscribir_full()],
        monkeypatch=monkeypatch,
    )
    rule = _rule(second_shot_class_type="Halterofilia", second_shot_class_time="21:30")

    result = ex.book(
        rule=rule,
        target_slot=datetime(2026, 7, 15, 19, 0, tzinfo=UTC),
        override=_override(class_time="19:00", suppress_second_shot=True),
    )

    assert result.terminal_status == "full"
    # Exactly two candidates: the override target and the rule primary.
    assert [c["class_id"] for c in client.inscribir_calls] == [77777, 45654]
    assert len(writer.calls) == 1
    # The rule keeps its second shot for every other date.
    assert rule.second_shot_class_type == "Halterofilia"
    assert rule.second_shot_class_time == "21:30"


def test_override_target_not_visible_falls_back_to_the_rule_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CC-006, FR-012, FR-014: an override target that never appears is not
    terminal. The rule's own class is booked and the row is sourced to
    ``override_fallback``, which is what distinguishes it from a plain
    success.

    Replaces the T-BDO-009 placeholder test that asserted the opposite while
    the fallback was explicitly out of scope (T-BDO-009 acceptance 8).
    """
    ex, client, writer = _executor(
        load_class_responses=[_load_class_payload()],  # WOD 21:30 only
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
        # One poll per candidate: the retry budget is smaller than the interval.
        retry_interval_s=1.0,
        retry_timeout_s=0.05,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(class_type="Halterofilia"),
    )

    assert result.terminal_status == "granted"
    assert result.fallback_index == 0
    assert [c["class_id"] for c in client.inscribir_calls] == [45654]
    call = writer.calls[0]
    assert call["outcome_source"] == "override_fallback"
    assert call["target_class"] == "WOD"
    # FR-015, INV-008: everything a message needs, without a second query.
    assert call["requested_class"] == "Halterofilia"
    assert call["requested_time"] == "21:30"
    assert call["fallback_reason"] == "class_not_visible"


def test_fallback_row_carries_the_rule_slot_when_the_override_moved_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-BDO-013 acceptance 6: the persisted row describes the candidate
    actually attempted, so a fallback is booked and recorded at the rule's
    own class time rather than the override's."""
    ex, _client, writer = _executor(
        load_class_responses=[_load_class_payload()],  # WOD 21:30 only
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
        retry_interval_s=1.0,
        retry_timeout_s=0.05,
    )
    rule = _rule()
    override_slot = datetime(2026, 7, 15, 19, 0, tzinfo=UTC)

    ex.book(rule=rule, target_slot=override_slot, override=_override(class_time="19:00"))

    call = writer.calls[0]
    assert call["target_slot"] != override_slot
    assert call["target_slot"] == effective_slot_for(rule, date(2026, 7, 15), "21:30")


def test_chain_exhausted_books_nothing_and_records_the_rule_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CC-007, FR-016: when the override target and the rule's own class both
    fail and no second shot is configured, the chain ends on the rule
    candidate's standard failure status, with no booking made."""
    ex, client, writer = _executor(
        load_class_responses=[
            _load_class_payload(slots=[{"Id": 11111, "Nombre": "Yoga", "HoraComienzo": "07:00:00"}])
        ],
        monkeypatch=monkeypatch,
        retry_interval_s=1.0,
        retry_timeout_s=0.05,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(class_type="Halterofilia"),
    )

    assert result.terminal_status == "class_not_visible"
    assert client.inscribir_calls == []
    # One probe per candidate, and no third one: the chain is two long.
    assert len(client.load_class_calls) == 2
    assert len(writer.calls) == 1
    call = writer.calls[0]
    assert call["outcome_source"] == "override_fallback"
    assert call["target_class"] == "WOD"
    assert call["requested_class"] == "Halterofilia"
    assert call["fallback_reason"] == "class_not_visible"


def test_cookie_invalid_on_the_override_target_stays_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-BDO-013 acceptance 2: only ``class_not_visible`` and ``full`` advance
    the chain. A rejected cookie will not behave differently one candidate
    later, so it ends the run on the override's own source."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_cookie_invalid()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(class_type="Halterofilia"),
    )

    assert result.terminal_status == "cookie_invalid"
    assert [c["class_id"] for c in client.inscribir_calls] == [88888]
    call = writer.calls[0]
    assert call["outcome_source"] == "override"
    assert call["requested_class"] is None


def test_rule_primary_not_visible_stays_terminal_without_an_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-BDO-013 acceptance 1 and 2: the non-terminal ``class_not_visible``
    branch is scoped to the override's target. Without an override the rule
    primary's invisibility ends the run exactly as it did before ADR-0012,
    even with a second shot configured and published."""
    ex, client, writer = _executor(
        load_class_responses=[
            _load_class_payload(
                slots=[{"Id": 88888, "Nombre": "Halterofilia", "HoraComienzo": "21:30:00"}]
            )
        ],
        monkeypatch=monkeypatch,
        retry_interval_s=1.0,
        retry_timeout_s=0.05,
    )

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="21:30"),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
    )

    assert result.terminal_status == "class_not_visible"
    assert client.inscribir_calls == []
    assert len(client.load_class_calls) == 1
    assert writer.calls[0]["outcome_source"] == "rule"


def test_no_override_run_keeps_the_pre_feature_call_sequence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-BDO-013 acceptance 1: removing the override from the plan restores
    the two-step walk. Recorded end to end, including the ticks every call
    carries, so an extra probe or a shifted day would fail here."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_full(), _inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    target_slot = datetime(2026, 7, 15, 21, 30, tzinfo=UTC)
    expected_ticks = midnight_utc_ticks(target_slot)

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="19:00"),
        target_slot=target_slot,
    )

    assert result.terminal_status == "granted"
    assert result.fallback_index == 1
    # One probe plus one booking call per candidate, two candidates.
    assert len(client.load_class_calls) == 2
    assert [c["class_id"] for c in client.inscribir_calls] == [45654, 99999]
    assert {c["ticks"] for c in client.load_class_calls} == {expected_ticks}
    assert {c["ticks"] for c in client.inscribir_calls} == {expected_ticks}
    call = writer.calls[0]
    assert call["outcome_source"] == "rule"
    assert call["target_slot"] == target_slot
    assert call["requested_class"] is None
    assert call["requested_time"] is None
    assert call["fallback_reason"] is None


# ---------------------------------------------------------------------------
# Skipping a single day (T-BDO-012)
# ---------------------------------------------------------------------------


def test_skip_override_books_nothing_and_sources_the_outcome_to_override_skip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-011, CC-008: a skip exits before any WodBuster work and still
    persists a terminal ``skipped`` row so the history screen reports the
    run. The schedule is scripted as fully bookable so the assertion is
    about the skip, not about an empty gym."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(skip_day=True),
    )

    assert result.terminal_status == "skipped"
    assert result.fallback_index is None
    assert client.inscribir_calls == []
    call = writer.calls[0]
    assert call["terminal_status"] == "skipped"
    assert call["outcome_source"] == "override_skip"
    # The row describes the rule's own target: there is no alternative
    # one on a skip, and the history screen still names the day's class.
    assert call["target_class"] == "WOD"
    assert call["target_slot"] == datetime(2026, 7, 15, 21, 30, tzinfo=UTC)
    assert "skips this day" in call["response_payload"]


def test_skip_override_never_reads_the_schedule_or_the_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-013, INV-007: omitting means omitting. Not one call leaves the
    process, including the cookie load and the schedule read, and the rule's
    second shot is never walked even though it is configured and bookable."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="21:30"),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(skip_day=True),
    )

    assert result.terminal_status == "skipped"
    assert client.load_class_calls == []
    assert client.inscribir_calls == []
    assert ex._cookie_store.loads == []  # type: ignore[attr-defined]
    # One terminal row, so nothing walked on to a second attempt.
    assert len(writer.calls) == 1


def test_vacation_guard_wins_over_a_skip_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-029: vacation is the first exit, so a day that is both on vacation
    and skipped is attributed to the rule, not to the override."""
    ex, client, writer = _executor(
        load_class_responses=[_mixed_schedule()],
        inscribir_responses=[_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    fake_window = MagicMock()
    fake_window.id = 77
    monkeypatch.setattr(
        "wodbuster_worker.booking.executor.find_covering_window",
        lambda session, *, gym_account_id, target_slot: fake_window,
    )

    result = ex.book(
        rule=_rule(),
        target_slot=datetime(2026, 7, 15, 21, 30, tzinfo=UTC),
        override=_override(skip_day=True),
    )

    assert result.terminal_status == "skipped"
    assert client.load_class_calls == []
    call = writer.calls[0]
    assert call["outcome_source"] == "rule"
    assert call["response_payload"] == "vacation window #77"


# ---------------------------------------------------------------------------
# Admin booking priority (spec admin-booking-priority)
# ---------------------------------------------------------------------------

_SLOT = datetime(2026, 7, 15, 21, 30, tzinfo=UTC)
_PUBLISHED_AT = 100.0
_DELAY_S = 0.75


class _Clock:
    """Monotonic clock that only moves when the executor sleeps.

    The fake client stamps each ``inscribir`` with the clock reading, so a
    test asserts *when* a request left rather than that a sleep happened.
    """

    def __init__(self, start: float) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _priority_executor(
    monkeypatch: pytest.MonkeyPatch,
    *,
    clock: _Clock,
    published_at: float | None = _PUBLISHED_AT,
    delay_s: float = _DELAY_S,
    load_class_responses: list[Any] | None = None,
    inscribir_responses: list[Any] | None = None,
) -> tuple[BookingExecutor, list[float]]:
    ex, client, _writer = _executor(
        load_class_responses=load_class_responses or [_load_class_payload()],
        inscribir_responses=inscribir_responses or [_inscribir_ok()],
        monkeypatch=monkeypatch,
    )
    ex._priority_delay_s = delay_s
    ex._sleep = clock.sleep  # type: ignore[method-assign]
    ex._time_source = clock.time  # type: ignore[method-assign]
    ex._align_to_publication = lambda **_kw: published_at  # type: ignore[method-assign]
    sent_at: list[float] = []
    real_inscribir = client.inscribir

    def _stamped(cookie_value: str, *, class_id: str | int, ticks: int) -> BookingActionResponse:
        sent_at.append(clock.now)
        return real_inscribir(cookie_value, class_id=class_id, ticks=ticks)

    client.inscribir = _stamped  # type: ignore[method-assign]
    return ex, sent_at


def _second_shot_schedule() -> list[LoadClassResponse]:
    return [
        _load_class_payload(),
        _load_class_payload(
            slots=[{"Id": 88888, "Nombre": "Halterofilia", "HoraComienzo": "20:30:00"}]
        ),
    ]


def test_protected_primary_is_not_sent_before_publication_plus_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-001: the request leaves no earlier than publication + delay."""
    clock = _Clock(start=100.2)
    ex, sent_at = _priority_executor(monkeypatch, clock=clock)

    result = ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "21:30")}))

    assert result.terminal_status == "granted"
    assert sent_at == [pytest.approx(_PUBLISHED_AT + _DELAY_S)]


def test_protection_matches_the_class_type_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Protection keys match the way the schedule does: the admin's rule may
    spell the class differently from the user's."""
    clock = _Clock(start=100.2)
    ex, sent_at = _priority_executor(monkeypatch, clock=clock)

    ex.book(
        rule=_rule(class_type=" Wod "),
        target_slot=_SLOT,
        protected=frozenset({protection_key("WOD", "21:30")}),
    )

    assert sent_at == [pytest.approx(_PUBLISHED_AT + _DELAY_S)]


def test_unprotected_class_is_sent_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-002: a class no admin targets keeps its timing."""
    clock = _Clock(start=100.2)
    ex, sent_at = _priority_executor(monkeypatch, clock=clock)

    ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "20:30")}))

    assert sent_at == [100.2]
    assert clock.sleeps == []


def test_only_the_protected_second_shot_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-001 and INV-002 on one walk: the unprotected primary leaves at
    once, the protected second shot waits for publication + delay."""
    clock = _Clock(start=100.2)
    ex, sent_at = _priority_executor(
        monkeypatch,
        clock=clock,
        load_class_responses=_second_shot_schedule(),
        inscribir_responses=[_inscribir_full(), _inscribir_ok()],
    )

    result = ex.book(
        rule=_rule(second_shot_class_type="Halterofilia", second_shot_class_time="20:30"),
        target_slot=_SLOT,
        protected=frozenset({("halterofilia", "20:30")}),
    )

    assert result.fallback_index == 1
    assert sent_at == [100.2, pytest.approx(_PUBLISHED_AT + _DELAY_S)]


def test_protected_request_after_the_release_instant_is_sent_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that reaches the class after publication + delay (a slow
    walk, a late job) does not wait again."""
    clock = _Clock(start=_PUBLISHED_AT + 2.0)
    ex, sent_at = _priority_executor(monkeypatch, clock=clock)

    ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "21:30")}))

    assert sent_at == [_PUBLISHED_AT + 2.0]
    assert clock.sleeps == []


def test_hold_never_exceeds_the_delay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-007: a publication estimate far in the future (a stuck
    countdown) stalls a protected request by the delay at most."""
    clock = _Clock(start=100.0)
    ex, sent_at = _priority_executor(monkeypatch, clock=clock, published_at=10_000.0)

    ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "21:30")}))

    assert clock.sleeps == [_DELAY_S]
    assert sent_at == [100.0 + _DELAY_S]


def test_without_a_countdown_the_hold_anchors_on_the_first_sighting_of_the_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-005 / INV-001: when alignment read no countdown (a failed cold
    first poll), the walk starts well before publication. The hold must
    count from the moment the class appears, not from the start of the
    walk, or it expires before the class is bookable."""
    clock = _Clock(start=100.0)
    hidden = _load_class_payload(slots=[])
    ex, sent_at = _priority_executor(
        monkeypatch,
        clock=clock,
        published_at=None,
        load_class_responses=[hidden, hidden, hidden, hidden, _load_class_payload()],
    )
    ex._retry_interval_s = 0.25
    ex._retry_timeout_s = 120.0

    ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "21:30")}))

    # Four empty polls 0.25 s apart: the class is first seen at 101.0.
    assert sent_at == [pytest.approx(101.0 + _DELAY_S)]


def test_zero_delay_disables_the_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-007: a delay of zero turns the feature off."""
    clock = _Clock(start=100.2)
    ex, sent_at = _priority_executor(monkeypatch, clock=clock, delay_s=0.0)

    ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "21:30")}))

    assert sent_at == [100.2]


def test_alignment_returns_the_estimated_publication_instant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FR-005: the estimate is the arrival time of the aligned poll plus the
    countdown it reported, on the executor's own clock."""
    ex, _client, _writer = _executor(
        load_class_responses=[_aligned_payload(0.1)],
        monkeypatch=monkeypatch,
    )
    ex._time_source = lambda: 50.0  # type: ignore[method-assign]

    published_at = _REAL_ALIGN_TO_PUBLICATION(ex, cookie="c", ticks=1, rule_id=42)

    assert published_at == pytest.approx(50.1)


def test_provider_hands_the_priority_delay_to_every_executor() -> None:
    """FR-007: the configured delay reaches the executors the scheduler uses."""
    provider = BookingExecutorProvider(
        client_factory=MagicMock(),
        session_factory=_session_ctx,
        cookie_store=_FakeCookieStore("c"),  # type: ignore[arg-type]
        priority_delay_s=0.5,
    )
    gym_account = MagicMock(gym_slug="gym", idu="idu")

    assert provider.for_gym_account(gym_account)._priority_delay_s == 0.5


@pytest.mark.parametrize(
    ("published_at", "expected_offset"),
    [(_PUBLISHED_AT, _DELAY_S), (None, None)],
)
def test_every_request_logs_its_timing(
    monkeypatch: pytest.MonkeyPatch, published_at: float | None, expected_offset: float | None
) -> None:
    """FR-009: each request logs its latency, and its time after publication
    when alignment estimated one, including on the no-countdown fallback."""
    clock = _Clock(start=100.2)
    ex, _sent_at = _priority_executor(monkeypatch, clock=clock, published_at=published_at)

    with capture_logs() as logs:
        ex.book(rule=_rule(), target_slot=_SLOT, protected=frozenset({("wod", "21:30")}))

    timing = [e for e in logs if e["event"] == "booking.inscribir.timing"]
    assert len(timing) == 1
    assert timing[0]["sent_after_publication_s"] == (
        pytest.approx(expected_offset) if expected_offset is not None else None
    )
    assert timing[0]["held_s"] == pytest.approx(_DELAY_S if published_at is None else 0.55)
    assert timing[0]["response_s"] == 0.0
