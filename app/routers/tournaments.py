# app/routers/tournaments.py
import random
import secrets
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, delete, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from app import models, schemas
from datetime import datetime
from pydantic import BaseModel, Field
import logging
from ..dependencies import get_db, get_current_club, require_role
from ..audit import log_action, AuditAction
from .. import tournament_clock, tournament_prereg, services

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/tournaments",
    tags=["Tournaments"]
)

# Estados terminales de un torneo: END lo deja FINISHED (sin premios),
# FINALIZE lo deja COMPLETED (con premios). En cualquiera de los dos no se
# aceptan más jugadas ni inscripciones.
TERMINAL_STATUSES = ("FINISHED", "COMPLETED")

# --- ESQUEMAS INTERNOS (Input) ---
class PlayerRegistration(BaseModel):
    player_id: int
    pay_buyin: bool = True
    pay_tip: bool = False

class RebuyAddonRequest(BaseModel):
    player_id: int
    type: str  # "SINGLE" o "DOUBLE"

# --- ENDPOINTS ---

# 1. CREAR UN TORNEO NUEVO
@router.post("/", response_model=schemas.TournamentResponse)
async def create_tournament(
    tournament_data: schemas.TournamentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # Torneo PROGRAMADO: si viene scheduled_start, se crea como SCHEDULED.
    # Desde 2026-08 el club puede tener VARIOS torneos en juego a la vez
    # (multi-torneo, como el multi-mesa de cash) — ya no hay guard de único.
    is_scheduled = tournament_data.scheduled_start is not None

    # Estructura de blinds: la enviada (si vino) o la plantilla default editable.
    if tournament_data.blind_structure is not None:
        blinds = [lvl.model_dump() for lvl in tournament_data.blind_structure]
    else:
        blinds = [dict(lvl) for lvl in tournament_clock.DEFAULT_BLIND_STRUCTURE]

    # Crear el Torneo
    new_tournament = models.Tournament(
        name=tournament_data.name,
        buyin_amount=tournament_data.buyin_amount,
        rake_percentage=tournament_data.rake_percentage,
        payout_structure=tournament_data.payout_structure,
        dealer_tip_amount=tournament_data.dealer_tip_amount,
        bounty_amount=tournament_data.bounty_amount,
        rebuy_price=tournament_data.rebuy_price,
        double_rebuy_price=tournament_data.double_rebuy_price,
        addon_price=tournament_data.addon_price,
        double_addon_price=tournament_data.double_addon_price,
        club_id=current_club.id,
        status="SCHEDULED" if is_scheduled else "REGISTERING",
        start_time=datetime.utcnow(),
        scheduled_start=tournament_data.scheduled_start,
        blind_structure=blinds,
        starting_stack=tournament_data.starting_stack or 0,
        rebuy_chips=tournament_data.rebuy_chips or 0,
        double_rebuy_chips=tournament_data.double_rebuy_chips or 0,
        addon_chips=tournament_data.addon_chips or 0,
        double_addon_chips=tournament_data.double_addon_chips or 0,
        tip_chips=tournament_data.tip_chips or 0,
        rebuy_until_level=tournament_data.rebuy_until_level,
        addon_until_level=tournament_data.addon_until_level,
        current_level=1,
        clock_status="STOPPED",
        clock_elapsed_seconds=0,
        public_token=secrets.token_urlsafe(16),
        max_entries=tournament_data.max_entries,
    )

    db.add(new_tournament)
    await db.flush()
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_CREATE,
        entity_type="Tournament", entity_id=new_tournament.id,
        meta={
            "name": tournament_data.name,
            "buyin_amount": tournament_data.buyin_amount,
            "rake_percentage": tournament_data.rake_percentage,
        },
    )
    await db.commit()
    await db.refresh(new_tournament)

    return new_tournament

# 2. TORNEOS EN JUEGO (REGISTERING/RUNNING) — puede haber varios (multi-torneo)
@router.get("/live", response_model=List[schemas.TournamentResponse])
async def list_live_tournaments(
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.club_id == current_club.id)
        .where(models.Tournament.status.in_(["REGISTERING", "RUNNING"]))
        .order_by(models.Tournament.start_time.asc())
    )
    return result.scalars().all()


# 2.old OBTENER "EL" TORNEO ACTIVO (compat: devuelve el más reciente; el panel usa /live)
@router.get("/active", response_model=schemas.TournamentResponse | None)
async def get_active_tournament(
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.club_id == current_club.id)
        .where(models.Tournament.status.in_(["REGISTERING", "RUNNING"]))
        .order_by(desc(models.Tournament.start_time))
    )
    tournament = result.scalars().first()

    return tournament


# 2.b TORNEOS PROGRAMADOS (status SCHEDULED) — listar y lanzar
@router.get("/scheduled", response_model=List[schemas.TournamentResponse])
async def list_scheduled_tournaments(
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Torneos programados del club (status SCHEDULED), ordenados por fecha."""
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.club_id == current_club.id)
        .where(models.Tournament.status == "SCHEDULED")
        .order_by(models.Tournament.scheduled_start.asc().nullslast())
    )
    return result.scalars().all()


@router.post("/{tournament_id}/open", response_model=schemas.TournamentResponse)
async def open_scheduled_tournament(
    tournament_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Lanza un torneo programado: SCHEDULED -> REGISTERING. Puede haber varios
    torneos en juego a la vez (multi-torneo)."""
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = result.scalars().first()
    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")
    if tournament.status != "SCHEDULED":
        raise HTTPException(status_code=400, detail="Este torneo no está programado")

    tournament.status = "REGISTERING"
    tournament.start_time = datetime.utcnow()
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_CREATE, entity_type="Tournament", entity_id=tournament.id,
        meta={"action": "open_scheduled", "name": tournament.name},
    )
    await db.commit()
    await db.refresh(tournament)
    return tournament


# ---------------------------------------------------------
# RELOJ DEL TORNEO (T3) — control del director + estado vivo.
# El reloj es server-authoritative: GET /clock devuelve elapsed/remaining
# calculados server-side y los clientes sólo tickean local. Mismo gate que
# registrar/rebuy (cualquier usuario del club; get_current_club rechaza DEALER).
# ---------------------------------------------------------
async def _get_owned_tournament(db: AsyncSession, tournament_id: int, club_id: int) -> models.Tournament:
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == club_id)
    )
    tournament = result.scalars().first()
    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")
    return tournament


# ---------------------------------------------------------------------------
# MESAS DE TORNEO (Fase 1a): asientos + cupos. No toca plata.
# Ocupación de una mesa = jugadores ACTIVE con ese table_id (eliminar libera cupo).
# ---------------------------------------------------------------------------

async def _close_open_dealer_shifts(db, tournament_id, now=None) -> int:
    """Cierra todos los turnos de dealer ABIERTOS del torneo (al terminar/finalizar),
    para que no queden colgados (el dealer quedaría 'ocupado' y su pago sin cerrar)."""
    now = now or datetime.utcnow()
    shifts = (await db.execute(
        select(models.TournamentDealerShift)
        .where(models.TournamentDealerShift.tournament_id == tournament_id)
        .where(models.TournamentDealerShift.end_time.is_(None))
    )).scalars().all()
    for s in shifts:
        s.end_time = now
    return len(shifts)


async def _get_owned_table(db, tournament_id, table_id, club_id) -> models.TournamentTable:
    result = await db.execute(
        select(models.TournamentTable)
        .where(models.TournamentTable.id == table_id)
        .where(models.TournamentTable.tournament_id == tournament_id)
        .where(models.TournamentTable.club_id == club_id)
    )
    table = result.scalars().first()
    if not table:
        raise HTTPException(status_code=404, detail="Mesa no encontrada")
    return table


async def _active_counts_by_table(db, tournament_id) -> dict:
    rows = (await db.execute(
        select(models.TournamentPlayer.table_id, func.count())
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
        .where(models.TournamentPlayer.table_id.isnot(None))
        .group_by(models.TournamentPlayer.table_id)
    )).all()
    return {tid: c for tid, c in rows}


async def _used_seats(db, table_id, exclude_player_row_id=None) -> set:
    q = (
        select(models.TournamentPlayer.seat_number)
        .where(models.TournamentPlayer.table_id == table_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
        .where(models.TournamentPlayer.seat_number.isnot(None))
    )
    if exclude_player_row_id is not None:
        q = q.where(models.TournamentPlayer.id != exclude_player_row_id)
    return set((await db.execute(q)).scalars().all())


def _lowest_free_seat(used: set, max_seats: int):
    for s in range(1, max_seats + 1):
        if s not in used:
            return s
    return None


def _random_free_seat(used: set, max_seats: int):
    libres = [s for s in range(1, max_seats + 1) if s not in used]
    return random.choice(libres) if libres else None


def _sortear(tables, unseated, counts, used_by_table, parejo=False) -> int:
    """Núcleo del SORTEO en dos pasos: primero se calculan los lugares (mesa +
    silla al azar) que se van a usar y después se reparten entre los jugadores
    BARAJADOS. Así nadie queda sentado por orden de inscripción, pero si no caben
    todos, quiénes entran sigue siendo FIFO (el orden de `unseated`). Muta los
    TournamentPlayer y `counts`/`used_by_table`; devuelve cuántos sentó.

    Con `parejo=False` (auto-sentar la espera): fill-first, y una reserva vacía
    solo se abre si faltan ≥2 lugares. Con `parejo=True` (re-sorteo): reparto
    round-robin entre las mesas recibidas (diferencia ≤ 1, la regla del
    nivelado) — fill-first acá dejaría mesas 9/3 o a un sentado en espera."""
    slots = []
    for idx in range(len(unseated)):
        if parejo:
            best = min((t for t in tables if counts.get(t.id, 0) < t.max_seats),
                       key=lambda t: counts.get(t.id, 0), default=None)
            if best is None:
                break  # sin cupo en ninguna mesa: el resto queda en espera
        else:
            in_use = [t for t in tables if counts.get(t.id, 0) > 0]
            if in_use:
                best = next((t for t in in_use if counts.get(t.id, 0) < t.max_seats), None)
            else:
                best = tables[0]  # arranque: nadie sentado aún
            if best is None:
                remaining = len(unseated) - idx
                reserve = next((t for t in tables if counts.get(t.id, 0) == 0), None)
                if reserve is None or remaining < 2:
                    break
                best = reserve
        slots.append((best.id, _random_free_seat(used_by_table[best.id], best.max_seats)))
        counts[best.id] = counts.get(best.id, 0) + 1
        used_by_table[best.id].add(slots[-1][1])
    entran = list(unseated[:len(slots)])
    random.shuffle(entran)
    for tp, (table_id, seat) in zip(entran, slots):
        tp.table_id = table_id
        tp.seat_number = seat
    return len(slots)


MIN_PER_TABLE = 5  # nivelado: no se rompe una mesa mientras queden ≥5 por mesa


def _compute_rebalance(tables: list, waiting: list = None) -> dict:
    """Plan de NIVELADO asistido. Puro (no toca DB). Recibe las mesas OPEN como
    [{id, table_number, max_seats, player_ids:[...]}] y la lista de espera
    (player_ids ACTIVE sin mesa). Devuelve movimientos (from_id None = espera),
    mesas a cerrar y quiénes quedan en espera.

    Regla del club (MÍNIMO 5 POR MESA, decisión de Juan dic-2026):
    (1) una mesa VACÍA abierta a mano (reserva) se usa si alcanza para que todas
    queden con ≥ MIN_PER_TABLE (18 jugadores + 3ª mesa → 6/6/6), o si hacen falta
    ≥2 lugares que no caben (nunca se abre por un solo jugador sin cupo);
    (2) sentar la espera; (3) consolidar SÓLO si quedarían menos de MIN_PER_TABLE
    por mesa (16 en 3 mesas → 6/5/5; 14 → se rompe una → 7/7), rompiendo la más
    chica si sus jugadores caben en las demás; (4) NIVELAR: todas parejas
    (diferencia ≤ 1) — nunca 8/5 ni 9/6.
    No mueve a nadie en mitad de una mano (el director aplica cuando quiere)."""
    waiting = list(waiting or [])
    state = {t["id"]: {"id": t["id"], "number": t["table_number"], "max": t["max_seats"],
                       "players": list(t["player_ids"])} for t in tables}
    origin = {}
    for t in tables:
        for pid in t["player_ids"]:
            origin[pid] = t["id"]
    for pid in waiting:
        origin[pid] = None
    close_ids = []

    def opens():
        return [s for tid, s in state.items() if tid not in close_ids]

    in_use = [s for s in opens() if s["players"]]
    reserve = sorted([s for s in opens() if not s["players"]], key=lambda s: s["number"])
    if not in_use and reserve:
        # Arranque: sin mesas en uso, la primera reserva pasa a ser la mesa 1.
        in_use = [reserve.pop(0)]

    # (1) Abrir reservas si alcanza para MIN_PER_TABLE en todas (la mesa que el
    # director abrió a propósito se usa) o si faltan ≥2 lugares para la espera
    # (no se abre una mesa nueva por un solo jugador sin cupo; ese queda en espera).
    total = sum(len(s["players"]) for s in in_use) + len(waiting)
    capacity = sum(s["max"] for s in in_use)
    while reserve and (total - capacity >= 2 or total >= MIN_PER_TABLE * (len(in_use) + 1)):
        opened = reserve.pop(0)
        in_use.append(opened)
        capacity += opened["max"]

    # (2) Sentar la espera en la mesa con menos jugadores (con cupo). Va ANTES de
    # consolidar para que la reserva recién abierta reciba gente (si consolidáramos
    # primero, la reserva aún vacía se cerraría). Los que no caben siguen esperando.
    still_waiting = []
    for pid in waiting:
        target = min((s for s in in_use if len(s["players"]) < s["max"]),
                     key=lambda s: len(s["players"]), default=None)
        if target is None:
            still_waiting.append(pid)
        else:
            target["players"].append(pid)

    # (3) Consolidación: sólo si no alcanza para MIN_PER_TABLE en cada mesa; ahí
    # se rompe la más chica mientras las demás la absorban.
    while len(in_use) > 1:
        seated = sum(len(s["players"]) for s in in_use)
        if seated >= MIN_PER_TABLE * len(in_use):
            break
        cand = min(in_use, key=lambda s: len(s["players"]))
        others = [s for s in in_use if s["id"] != cand["id"]]
        free = sum(s["max"] - len(s["players"]) for s in others)
        if len(cand["players"]) > free:
            break
        for pid in list(cand["players"]):
            target = min((s for s in others if len(s["players"]) < s["max"]),
                         key=lambda s: len(s["players"]))
            target["players"].append(pid)
            cand["players"].remove(pid)
        close_ids.append(cand["id"])
        in_use = others

    # (4) NIVELAR: mover del más lleno al más vacío hasta que la diferencia sea ≤ 1.
    guard = 0
    while len(in_use) > 1 and guard < 1000:
        guard += 1
        fullest = max(in_use, key=lambda s: len(s["players"]))
        emptiest = min(in_use, key=lambda s: len(s["players"]))
        if len(fullest["players"]) - len(emptiest["players"]) < 2 or len(emptiest["players"]) >= emptiest["max"]:
            break
        emptiest["players"].append(fullest["players"].pop())

    # Movimiento NETO por jugador (origen → destino final), sin no-ops. Las
    # reservas no usadas quedan OPEN vacías (no se cierran: las maneja el director).
    final = {pid: tid for tid, s in state.items() for pid in s["players"] if tid not in close_ids}
    moves = [{"player_id": pid, "from_id": origin[pid], "to_id": final[pid]}
             for pid in origin if pid in final and final[pid] != origin[pid]]
    return {"moves": moves, "close_table_ids": close_ids, "still_waiting": still_waiting}


async def _auto_seat_one(db, tournament_id, t_player) -> bool:
    """Sienta UN jugador en la PRIMERA mesa OPEN (por número) con cupo — fill-first:
    se llena una mesa antes de usar la siguiente. Una mesa VACÍA (reserva) NO se
    estrena por un solo registro: el jugador queda en espera y el director la abre
    con "Nivelar" cuando hay ≥2 esperando. La silla dentro de la mesa se sortea.
    Recalcula desde DB (registro de a uno). No-op si no hay mesa (queda en espera)."""
    tables = (await db.execute(
        select(models.TournamentTable)
        .where(models.TournamentTable.tournament_id == tournament_id)
        .where(models.TournamentTable.status == "OPEN")
        .order_by(models.TournamentTable.table_number)
    )).scalars().all()
    if not tables:
        return False
    counts = await _active_counts_by_table(db, tournament_id)
    in_use = [t for t in tables if counts.get(t.id, 0) > 0]
    if in_use:
        best = next((t for t in in_use if counts.get(t.id, 0) < t.max_seats), None)
    else:
        best = tables[0]  # arranque: torneo sin nadie sentado, se estrena la mesa 1
    if best is None:
        return False
    used = await _used_seats(db, best.id)
    t_player.table_id = best.id
    t_player.seat_number = _random_free_seat(used, best.max_seats)
    return True


async def _tables_response(db, tournament_id) -> schemas.TournamentTablesView:
    """Mesas con ocupación + jugadores ACTIVE sentados + los sin mesa + totales."""
    tables = (await db.execute(
        select(models.TournamentTable)
        .where(models.TournamentTable.tournament_id == tournament_id)
        .order_by(models.TournamentTable.table_number)
    )).scalars().all()
    rows = (await db.execute(
        select(models.TournamentPlayer, models.Player.name)
        .join(models.Player, models.Player.id == models.TournamentPlayer.player_id)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
        .order_by(models.TournamentPlayer.id)  # la espera sale FIFO (orden de inscripción)
    )).all()
    by_table = {}
    unseated = []
    for tp, name in rows:
        if tp.table_id is None:
            unseated.append(schemas.UnseatedPlayer(player_id=tp.player_id, name=name))
        else:
            by_table.setdefault(tp.table_id, []).append((tp, name))
    # Dealer con turno abierto por mesa (end_time NULL).
    dealer_rows = (await db.execute(
        select(models.TournamentDealerShift.table_id, models.TournamentDealerShift.dealer_id, models.Dealer.name)
        .join(models.Dealer, models.Dealer.id == models.TournamentDealerShift.dealer_id)
        .where(models.TournamentDealerShift.tournament_id == tournament_id)
        .where(models.TournamentDealerShift.end_time.is_(None))
    )).all()
    dealer_by_table = {tid: (did, name) for tid, did, name in dealer_rows}
    out_tables = []
    total_seats = total_seated = total_available = 0
    for t in tables:
        seated = by_table.get(t.id, [])
        seated.sort(key=lambda x: (x[0].seat_number or 999))
        avail = max(0, t.max_seats - len(seated))
        d = dealer_by_table.get(t.id)
        out_tables.append(schemas.TournamentTableResponse(
            id=t.id, table_number=t.table_number, max_seats=t.max_seats, status=t.status,
            seated_count=len(seated), seats_available=avail,
            players=[schemas.TableSeatPlayer(player_id=tp.player_id, name=name,
                                             seat_number=tp.seat_number, status=tp.status)
                     for tp, name in seated],
            dealer_id=(d[0] if d else None), dealer_name=(d[1] if d else None),
        ))
        if t.status == "OPEN":
            total_seats += t.max_seats
            total_seated += len(seated)
            total_available += avail
    return schemas.TournamentTablesView(
        tables=out_tables, unseated=unseated,
        total_seats=total_seats, total_seated=total_seated, total_available=total_available,
    )


@router.get("/{tournament_id}/tables", response_model=schemas.TournamentTablesView)
async def list_tournament_tables(
    tournament_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    await _get_owned_tournament(db, tournament_id, current_club.id)
    return await _tables_response(db, tournament_id)


@router.post("/{tournament_id}/tables", response_model=schemas.TournamentTablesView)
async def create_tournament_tables(
    tournament_id: int,
    data: schemas.TournamentTableCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    start_n = (await db.execute(
        select(func.max(models.TournamentTable.table_number))
        .where(models.TournamentTable.tournament_id == tournament_id)
    )).scalar() or 0
    for i in range(data.count):
        db.add(models.TournamentTable(
            club_id=current_club.id, tournament_id=tournament.id,
            table_number=start_n + i + 1, max_seats=data.max_seats, status="OPEN",
            public_token=secrets.token_urlsafe(16),
        ))
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_TABLE_CREATE,
        entity_type="Tournament", entity_id=tournament.id,
        meta={"count": data.count, "max_seats": data.max_seats},
    )
    await db.commit()
    return await _tables_response(db, tournament_id)


@router.patch("/{tournament_id}/tables/{table_id}", response_model=schemas.TournamentTablesView)
async def update_tournament_table(
    tournament_id: int,
    table_id: int,
    data: schemas.TournamentTableUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    await _get_owned_tournament(db, tournament_id, current_club.id)
    table = await _get_owned_table(db, tournament_id, table_id, current_club.id)
    if data.max_seats is not None:
        # No permitir achicar por debajo de los que ya están sentados.
        seated = (await _active_counts_by_table(db, tournament_id)).get(table_id, 0)
        if data.max_seats < seated:
            raise HTTPException(status_code=400, detail=f"Hay {seated} jugadores sentados; no puedes bajar los cupos por debajo.")
        table.max_seats = data.max_seats
    if data.status in ("OPEN", "CLOSED"):
        table.status = data.status
        if data.status == "CLOSED":
            # Cerrar a mano desienta a sus ACTIVE (van a la espera); si no, quedan
            # varados en una mesa que el nivelado ya no ve (mismo patrón que delete).
            seated_rows = (await db.execute(
                select(models.TournamentPlayer)
                .where(models.TournamentPlayer.tournament_id == tournament_id)
                .where(models.TournamentPlayer.table_id == table_id)
                .where(models.TournamentPlayer.status == "ACTIVE")
            )).scalars().all()
            for tp in seated_rows:
                tp.table_id = None
                tp.seat_number = None
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_TABLE_UPDATE,
        entity_type="TournamentTable", entity_id=table.id, meta={"max_seats": table.max_seats, "status": table.status},
    )
    await db.commit()
    return await _tables_response(db, tournament_id)


@router.delete("/{tournament_id}/tables/{table_id}", response_model=schemas.TournamentTablesView)
async def delete_tournament_table(
    tournament_id: int,
    table_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    await _get_owned_tournament(db, tournament_id, current_club.id)
    table = await _get_owned_table(db, tournament_id, table_id, current_club.id)
    # Desentar a sus jugadores ACTIVE (vuelven al pool, se pueden auto-sentar de
    # nuevo). Filtra por tournament_id también (autodefensivo) y por status para
    # no contar de más (los eliminados ya tienen table_id NULL).
    seated = (await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.table_id == table_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
    )).scalars().all()
    for tp in seated:
        tp.table_id = None
        tp.seat_number = None

    # ¿La mesa tuvo dealer? Sus turnos son PLATA (pago por horas, resta del
    # neto): no se pueden borrar, y la FK impide borrar la mesa (antes = 500).
    # Se CIERRA en su lugar, igual que la consolidación: termina el turno
    # abierto y la mesa sale del juego conservando el historial de pago.
    shifts = (await db.execute(
        select(models.TournamentDealerShift)
        .where(models.TournamentDealerShift.club_id == current_club.id)
        .where(models.TournamentDealerShift.table_id == table_id)
    )).scalars().all()
    if shifts:
        now = datetime.utcnow()
        for sh in shifts:
            if sh.end_time is None:
                sh.end_time = now
                # Igual que end_table_dealer: queda constancia de qué turno se cerró.
                await log_action(
                    db, request=request, club=current_club, action=AuditAction.TOURNAMENT_DEALER_END,
                    entity_type="TournamentTable", entity_id=table_id,
                    meta={"dealer_id": sh.dealer_id, "reason": "table-delete"},
                )
        table.status = "CLOSED"
        await log_action(
            db, request=request, club=current_club, action=AuditAction.TOURNAMENT_TABLE_UPDATE,
            entity_type="TournamentTable", entity_id=table_id,
            meta={"status": "CLOSED", "reason": "delete-with-dealer-history", "unseated": len(seated)},
        )
    else:
        await db.execute(
            delete(models.DealerAlert).where(models.DealerAlert.tournament_table_id == table_id)
        )
        await db.delete(table)
        await log_action(
            db, request=request, club=current_club, action=AuditAction.TOURNAMENT_TABLE_DELETE,
            entity_type="TournamentTable", entity_id=table_id, meta={"unseated": len(seated)},
        )
    await db.commit()
    return await _tables_response(db, tournament_id)


@router.post("/{tournament_id}/tables/auto-seat", response_model=schemas.TournamentTablesView)
async def auto_seat_players(
    tournament_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Sienta a los que esperan, fill-first. Si las mesas en uso se llenan y
    quedan ≥2 por sentar, ABRE la siguiente reserva vacía y sigue (misma regla
    del club que "Nivelar": una mesa nueva jamás se estrena por UN solo jugador
    — ese queda en espera). Antes las reservas solo las abría "Nivelar" y el
    auto-sentar del arranque llenaba UNA mesa y cortaba con 20 esperando."""
    await _get_owned_tournament(db, tournament_id, current_club.id)
    tables = (await db.execute(
        select(models.TournamentTable)
        .where(models.TournamentTable.tournament_id == tournament_id)
        .where(models.TournamentTable.status == "OPEN")
        .order_by(models.TournamentTable.table_number)
    )).scalars().all()
    if not tables:
        raise HTTPException(status_code=400, detail="Crea al menos una mesa antes de auto-sentar.")
    unseated = (await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
        .where(models.TournamentPlayer.table_id.is_(None))
        .order_by(models.TournamentPlayer.id)  # FIFO: si no caben todos, el cupo es por orden de llegada
    )).scalars().all()
    counts = await _active_counts_by_table(db, tournament_id)
    used_by_table = {t.id: await _used_seats(db, t.id) for t in tables}
    seated_n = _sortear(tables, unseated, counts, used_by_table)
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_PLAYER_SEAT,
        entity_type="Tournament", entity_id=tournament_id, meta={"auto_seated": seated_n},
    )
    try:
        await db.commit()
    except IntegrityError:
        # Carrera con otro registro/movimiento. Reintentá (los asientos se recalculan).
        await db.rollback()
        raise HTTPException(status_code=409, detail="Hubo movimiento simultáneo de asientos. Reintenta.")
    return await _tables_response(db, tournament_id)


@router.post("/{tournament_id}/tables/reshuffle", response_model=schemas.TournamentTablesView)
async def reshuffle_seats(
    tournament_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """RE-SORTEO: desienta a TODOS los ACTIVE y vuelve a correr el mismo sorteo
    (fill-first, silla al azar, reserva solo con ≥2). Para cuando el sorteo se
    hizo antes de tiempo o el director quiere repetirlo. Los eliminados no
    participan; el cupo (si no caben todos) sigue siendo FIFO por inscripción."""
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="El torneo ya terminó.")
    tables = (await db.execute(
        select(models.TournamentTable)
        .where(models.TournamentTable.tournament_id == tournament_id)
        .where(models.TournamentTable.status == "OPEN")
        .order_by(models.TournamentTable.table_number)
    )).scalars().all()
    if not tables:
        raise HTTPException(status_code=400, detail="Crea al menos una mesa antes de sortear.")
    players = (await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
        .order_by(models.TournamentPlayer.id)  # FIFO: si no caben todos, el cupo es por orden de llegada
    )).scalars().all()
    if not players:
        raise HTTPException(status_code=400, detail="No hay jugadores activos para sortear.")
    # Primero desentar a todos Y FLUSHEAR: el índice único de (mesa, silla) no es
    # diferible, así que sin este paso una silla podría reasignarse antes de que
    # su dueño anterior la suelte y el commit fallaría por una carrera fantasma.
    for tp in players:
        tp.table_id = None
        tp.seat_number = None
    await db.flush()
    # Mesas a usar: las primeras (por número) cuya capacidad alcance para todos
    # — consolidado, como un sorteo inicial — y reparto PAREJO entre ellas.
    use_tables = []
    cap = 0
    for t in tables:
        use_tables.append(t)
        cap += t.max_seats
        if cap >= len(players):
            break
    counts = {t.id: 0 for t in use_tables}
    used_by_table = {t.id: set() for t in use_tables}
    seated_n = _sortear(use_tables, players, counts, used_by_table, parejo=True)
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_PLAYER_SEAT,
        entity_type="Tournament", entity_id=tournament_id,
        meta={"reshuffle": True, "reseated": seated_n, "total_active": len(players)},
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Hubo movimiento simultáneo de asientos. Reintenta.")
    return await _tables_response(db, tournament_id)


@router.post("/{tournament_id}/players/{player_id}/move", response_model=schemas.TournamentTablesView)
async def move_player_to_table(
    tournament_id: int,
    player_id: int,
    data: schemas.MovePlayerRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Mueve un jugador a otra mesa (reasiento manual). table_id None = sacar de mesa."""
    await _get_owned_tournament(db, tournament_id, current_club.id)
    t_player = (await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == player_id)
    )).scalars().first()
    if not t_player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en el torneo")
    if t_player.status != "ACTIVE":
        raise HTTPException(status_code=400, detail="El jugador no está activo")

    if data.table_id is None:
        t_player.table_id = None
        t_player.seat_number = None
    else:
        table = await _get_owned_table(db, tournament_id, data.table_id, current_club.id)
        seated = await _used_seats(db, table.id, exclude_player_row_id=t_player.id)
        if len(seated) >= table.max_seats:
            raise HTTPException(status_code=409, detail="La mesa está llena.")
        seat = data.seat_number if (data.seat_number and data.seat_number not in seated and data.seat_number <= table.max_seats) else _lowest_free_seat(seated, table.max_seats)
        t_player.table_id = table.id
        t_player.seat_number = seat
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_PLAYER_SEAT,
        entity_type="TournamentPlayer", entity_id=t_player.id,
        meta={"player_id": player_id, "table_id": data.table_id},
    )
    try:
        await db.commit()
    except IntegrityError:
        # Carrera: otro movimiento tomó el asiento (índice único). Reintentá.
        await db.rollback()
        raise HTTPException(status_code=409, detail="El asiento se ocupó al mismo tiempo. Reintenta.")
    return await _tables_response(db, tournament_id)


# --- Balanceo asistido de mesas (Fase 3) ---
async def _open_tables_model(db, tournament_id):
    """Mesas OPEN + sus jugadores ACTIVE sentados (rows ORM + nombres) para
    planear/aplicar el balanceo."""
    tables = (await db.execute(
        select(models.TournamentTable)
        .where(models.TournamentTable.tournament_id == tournament_id)
        .where(models.TournamentTable.status == "OPEN")
        .order_by(models.TournamentTable.table_number)
    )).scalars().all()
    rows = (await db.execute(
        select(models.TournamentPlayer, models.Player.name)
        .join(models.Player, models.Player.id == models.TournamentPlayer.player_id)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.status == "ACTIVE")
        .order_by(models.TournamentPlayer.id)  # waiting queda FIFO (orden de inscripción)
    )).all()
    open_ids = {t.id for t in tables}
    by_table, names, tp_by_player = {}, {}, {}
    waiting = []
    for tp, name in rows:
        names[tp.player_id] = name
        tp_by_player[tp.player_id] = tp
        # Sentado en una mesa que ya no está OPEN (cerrada a mano) = en espera:
        # el nivelado lo recoloca en vez de dejarlo varado.
        if tp.table_id is None or tp.table_id not in open_ids:
            waiting.append(tp.player_id)
        else:
            by_table.setdefault(tp.table_id, []).append(tp)
    return tables, by_table, names, tp_by_player, waiting


def _plan_from_model(tables, by_table, waiting):
    model = [{"id": t.id, "table_number": t.table_number, "max_seats": t.max_seats,
              "player_ids": [tp.player_id for tp in by_table.get(t.id, [])]} for t in tables]
    return _compute_rebalance(model, waiting)


@router.get("/{tournament_id}/tables/rebalance-plan")
async def rebalance_plan(
    tournament_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Sugerencia de nivelado (read-only): movimientos (desde mesa o desde la
    espera) + mesas a cerrar + quiénes siguen esperando."""
    await _get_owned_tournament(db, tournament_id, current_club.id)
    tables, by_table, names, _, waiting = await _open_tables_model(db, tournament_id)
    plan = _plan_from_model(tables, by_table, waiting)
    num = {t.id: t.table_number for t in tables}
    return {
        "moves": [{
            "player_id": m["player_id"], "player_name": names.get(m["player_id"], "?"),
            "from_table_id": m["from_id"], "from_table_number": num.get(m["from_id"]),
            "to_table_id": m["to_id"], "to_table_number": num.get(m["to_id"]),
        } for m in plan["moves"]],
        "close_tables": [{"id": tid, "table_number": num.get(tid)} for tid in plan["close_table_ids"]],
        "still_waiting": [{"player_id": pid, "player_name": names.get(pid, "?")} for pid in plan["still_waiting"]],
        "any": bool(plan["moves"] or plan["close_table_ids"]),
    }


@router.post("/{tournament_id}/tables/rebalance", response_model=schemas.TournamentTablesView)
async def rebalance_apply(
    tournament_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Aplica el nivelado: recalcula el plan fresco (no confía en el cliente),
    sienta la espera, reasienta a los jugadores y cierra las mesas consolidadas
    (más su dealer)."""
    await _get_owned_tournament(db, tournament_id, current_club.id)
    tables, by_table, _, tp_by_player, waiting = await _open_tables_model(db, tournament_id)
    plan = _plan_from_model(tables, by_table, waiting)
    if not plan["moves"] and not plan["close_table_ids"]:
        return await _tables_response(db, tournament_id)

    max_by_id = {t.id: t.max_seats for t in tables}
    used = {t.id: {tp.seat_number for tp in by_table.get(t.id, []) if tp.seat_number} for t in tables}
    seat_by_player = {tp.player_id: tp.seat_number for tps in by_table.values() for tp in tps}
    for m in plan["moves"]:
        tp = tp_by_player[m["player_id"]]
        if m["from_id"] is not None:
            used.get(m["from_id"], set()).discard(seat_by_player.get(m["player_id"]))
        seat = _lowest_free_seat(used.setdefault(m["to_id"], set()), max_by_id.get(m["to_id"], 0))
        if seat is None:
            # No debería pasar (el plan garantiza cupo), pero no persistimos un
            # asiento nulo: abortamos y el director reintenta.
            await db.rollback()
            raise HTTPException(status_code=409, detail="No hay asiento libre al balancear. Reintenta.")
        tp.table_id = m["to_id"]
        tp.seat_number = seat
        used[m["to_id"]].add(seat)
        seat_by_player[m["player_id"]] = seat

    now = datetime.utcnow()
    for tid in plan["close_table_ids"]:
        table = next((t for t in tables if t.id == tid), None)
        if table:
            table.status = "CLOSED"
        sh = (await db.execute(
            select(models.TournamentDealerShift)
            .where(models.TournamentDealerShift.club_id == current_club.id)
            .where(models.TournamentDealerShift.table_id == tid)
            .where(models.TournamentDealerShift.end_time.is_(None))
        )).scalars().first()
        if sh:
            sh.end_time = now

    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_PLAYER_SEAT,
        entity_type="Tournament", entity_id=tournament_id,
        meta={"rebalance_moves": len(plan["moves"]), "closed_tables": len(plan["close_table_ids"])},
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Hubo movimiento simultáneo. Reintenta el balanceo.")
    return await _tables_response(db, tournament_id)


# --- Dealer por mesa de torneo (Fase 1b) ---
@router.post("/{tournament_id}/tables/{table_id}/dealer", response_model=schemas.TournamentTablesView)
async def assign_table_dealer(
    tournament_id: int,
    table_id: int,
    data: schemas.AssignDealerRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Asigna un dealer a una mesa de torneo (abre un turno). Reemplaza al dealer
    anterior de la mesa si había. Snapshotea la tarifa de torneo del dealer."""
    await _get_owned_tournament(db, tournament_id, current_club.id)
    table = await _get_owned_table(db, tournament_id, table_id, current_club.id)
    if table.status != "OPEN":
        # Un turno en una mesa cerrada correría horas pagas sin que nadie lo vea
        # (la UI solo muestra mesas abiertas).
        raise HTTPException(status_code=409, detail="La mesa está cerrada. Ábrela antes de asignarle dealer.")
    dealer = (await db.execute(
        select(models.Dealer)
        .where(models.Dealer.id == data.dealer_id)
        .where(models.Dealer.club_id == current_club.id)
        .where(models.Dealer.is_active == True)  # noqa: E712
    )).scalars().first()
    if not dealer:
        raise HTTPException(status_code=404, detail="Dealer no encontrado o inactivo")

    # ¿El dealer ya tiene otra mesa de torneo abierta?
    other = (await db.execute(
        select(models.TournamentDealerShift)
        .where(models.TournamentDealerShift.club_id == current_club.id)
        .where(models.TournamentDealerShift.dealer_id == dealer.id)
        .where(models.TournamentDealerShift.end_time.is_(None))
        .where(models.TournamentDealerShift.table_id != table_id)
    )).scalars().first()
    if other and not data.force:
        raise HTTPException(status_code=409, detail="El dealer ya está en otra mesa de torneo.")
    now = datetime.utcnow()
    if other:
        other.end_time = now
    # Cerrar el turno abierto de ESTA mesa (reemplazo de dealer).
    cur = (await db.execute(
        select(models.TournamentDealerShift)
        .where(models.TournamentDealerShift.club_id == current_club.id)
        .where(models.TournamentDealerShift.table_id == table_id)
        .where(models.TournamentDealerShift.end_time.is_(None))
    )).scalars().first()
    if cur:
        cur.end_time = now
    await db.flush()  # asegura que los cierres caigan antes del nuevo INSERT (índice único)

    db.add(models.TournamentDealerShift(
        club_id=current_club.id, tournament_id=tournament_id, table_id=table_id,
        dealer_id=dealer.id, tournament_hourly_rate_cop=dealer.tournament_hourly_rate_cop or 0.0,
        start_time=now,
    ))
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_DEALER_ASSIGN,
        entity_type="TournamentTable", entity_id=table_id, meta={"dealer_id": dealer.id, "dealer_name": dealer.name},
    )
    try:
        await db.commit()
    except IntegrityError:
        # Índice único (mesa o dealer abiertos): hubo asignación simultánea.
        await db.rollback()
        raise HTTPException(status_code=409, detail="Hubo una asignación simultánea de dealer. Reintenta.")
    return await _tables_response(db, tournament_id)


@router.delete("/{tournament_id}/tables/{table_id}/dealer", response_model=schemas.TournamentTablesView)
async def end_table_dealer(
    tournament_id: int,
    table_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Saca al dealer de una mesa de torneo (cierra su turno)."""
    await _get_owned_tournament(db, tournament_id, current_club.id)
    await _get_owned_table(db, tournament_id, table_id, current_club.id)
    cur = (await db.execute(
        select(models.TournamentDealerShift)
        .where(models.TournamentDealerShift.club_id == current_club.id)
        .where(models.TournamentDealerShift.table_id == table_id)
        .where(models.TournamentDealerShift.end_time.is_(None))
    )).scalars().first()
    if not cur:
        raise HTTPException(status_code=404, detail="La mesa no tiene dealer asignado")
    cur.end_time = datetime.utcnow()
    await log_action(
        db, request=request, club=current_club, action=AuditAction.TOURNAMENT_DEALER_END,
        entity_type="TournamentTable", entity_id=table_id, meta={"dealer_id": cur.dealer_id},
    )
    await db.commit()
    return await _tables_response(db, tournament_id)


@router.get("/{tournament_id}/clock")
async def get_tournament_clock(
    tournament_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Estado vivo del reloj. Persiste el auto-avance por tiempo si el nivel venció
    (el director polea acá cada 5s; así current_level se mantiene al día para las
    ventanas de rebuy/addon)."""
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    if tournament_clock.advance_clock_if_due(tournament):
        await db.commit()
    return tournament_clock.clock_state(tournament)


async def _apply_clock_action(
    db: AsyncSession, request: Request, current_club: models.Club,
    tournament_id: int, action: str,
) -> dict:
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    now = datetime.utcnow()
    # Ponerse al día con el auto-avance antes de la acción, así next/prev operan
    # sobre el nivel EN VIVO (no sobre uno viejo que el tiempo ya superó).
    tournament_clock.advance_clock_if_due(tournament, now)
    if action == "start":
        tournament_clock.start_clock(tournament, now)
    elif action == "pause":
        tournament_clock.pause_clock(tournament, now)
    elif action == "next":
        tournament_clock.go_to_level(tournament, tournament_clock.effective_level(tournament) + 1, now)
    elif action == "prev":
        tournament_clock.go_to_level(tournament, tournament_clock.effective_level(tournament) - 1, now)
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_CLOCK, entity_type="Tournament", entity_id=tournament.id,
        meta={"clock_action": action, "level": tournament.current_level, "status": tournament.clock_status},
    )
    await db.commit()
    await db.refresh(tournament)
    return tournament_clock.clock_state(tournament)


@router.post("/{tournament_id}/clock/start")
async def clock_start(tournament_id: int, request: Request, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    return await _apply_clock_action(db, request, current_club, tournament_id, "start")


@router.post("/{tournament_id}/clock/pause")
async def clock_pause(tournament_id: int, request: Request, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    return await _apply_clock_action(db, request, current_club, tournament_id, "pause")


@router.post("/{tournament_id}/clock/next-level")
async def clock_next_level(tournament_id: int, request: Request, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    return await _apply_clock_action(db, request, current_club, tournament_id, "next")


@router.post("/{tournament_id}/clock/prev-level")
async def clock_prev_level(tournament_id: int, request: Request, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    return await _apply_clock_action(db, request, current_club, tournament_id, "prev")


@router.patch("/{tournament_id}/blinds", response_model=schemas.TournamentResponse)
async def update_blind_structure(
    tournament_id: int,
    data: schemas.BlindStructureUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
    _: models.User = Depends(require_role([models.UserRole.OWNER, models.UserRole.MANAGER])),
):
    """Editar la estructura de blinds (OWNER/MANAGER). No reinicia el reloj; si el
    nivel actual quedó fuera de rango se acota al editar la próxima acción."""
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    tournament.blind_structure = [lvl.model_dump() for lvl in data.blind_structure]
    if data.starting_stack is not None:
        tournament.starting_stack = data.starting_stack
    # Si la estructura se encogió, acotar current_level para que no quede fuera de
    # rango (evita que next/prev queden "trabados" hasta volver al rango).
    tournament.current_level = tournament_clock.effective_level(tournament)
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_BLINDS_UPDATE, entity_type="Tournament", entity_id=tournament.id,
        meta={"levels": len(tournament.blind_structure)},
    )
    await db.commit()
    await db.refresh(tournament)
    return tournament


# 3. FINALIZAR TORNEO
@router.post("/{tournament_id}/end", response_model=schemas.TournamentResponse)
async def end_tournament(
    tournament_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = result.scalars().first()

    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="El torneo ya finalizó")

    tournament.status = "FINISHED"
    tournament.end_time = datetime.utcnow()
    await _close_open_dealer_shifts(db, tournament.id, tournament.end_time)

    await db.commit()
    await db.refresh(tournament)

    return tournament

# 4. REGISTRAR JUGADOR (INSCRIBIR)
@router.post("/{tournament_id}/register", response_model=schemas.TournamentPlayerSchema)
async def register_player(
    tournament_id: int,
    registration: PlayerRegistration,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # A. Obtener Torneo
    result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = result.scalars().first()

    if not tournament or tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="Torneo no válido o finalizado")

    new_player = await _register_core(
        db, current_club, tournament, registration.player_id,
        pay_buyin=registration.pay_buyin, pay_tip=registration.pay_tip,
    )
    await db.commit()
    await db.refresh(new_player)
    return await _auto_seat_after_register(db, tournament.id, new_player)


async def _register_core(db: AsyncSession, club: models.Club, tournament: models.Tournament,
                         player_id: int, *, pay_buyin: bool, pay_tip: bool) -> models.TournamentPlayer:
    """Inscribe (o re-entra) a un jugador y agrega las transacciones de entrada/
    propina. NO hace commit: el que llama decide (register_player solo, o la
    confirmación de una pre-inscripción junto con marcarla CONFIRMED, atómico).
    El torneo ya viene validado como del club y no terminado."""
    registration = PlayerRegistration(player_id=player_id, pay_buyin=pay_buyin, pay_tip=pay_tip)
    tournament_id = tournament.id

    # B. El jugador debe ser del club: sin este check se podía inscribir un
    # player_id ajeno, creando Transaction/TournamentPlayer cross-tenant (y de
    # paso rompiendo el borrado de cuenta del otro club por FK huérfana).
    player_result = await db.execute(
        select(models.Player)
        .where(models.Player.id == registration.player_id)
        .where(models.Player.club_id == club.id)
    )
    if not player_result.scalars().first():
        raise HTTPException(status_code=404, detail="Jugador no encontrado")

    # B2. Serializa las inscripciones de ESTE jugador en ESTE torneo. El
    # FOR UPDATE de abajo solo bloquea si ya existe la fila: sin ella, dos
    # requests simultáneos (Inscribir a mano + "Llegó" de una reserva, o dos
    # cajeros) verían cero filas y cobrarían dos entradas. El advisory lock es
    # de transacción: se libera solo en el commit/rollback del caller.
    await db.execute(
        select(func.pg_advisory_xact_lock(tournament.id, player_id))
    )

    # C. Verificar duplicados. Un ELIMINATED sí puede volver: RE-ENTRADA — paga
    # otra entrada (cuenta en el pozo vía entries_count) y vuelve ACTIVE con sus
    # rebuys/addons históricos intactos. El lock evita re-entrar dos veces en
    # paralelo (se cobraría doble).
    existing = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == registration.player_id)
        .with_for_update()
    )
    t_player = existing.scalars().first()
    if t_player and t_player.status != "ELIMINATED":
        raise HTTPException(status_code=400, detail="El jugador ya está en el torneo")
    es_reentrada = t_player is not None

    # C. Cobrar buy-in (Transaccion TOURNAMENT_ENTRY; misma para re-entrada)
    if registration.pay_buyin and tournament.buyin_amount > 0:
        db.add(models.Transaction(
            tournament_id=tournament.id,
            session_id=None,
            player_id=registration.player_id,
            type=models.TransactionType.TOURNAMENT_ENTRY,
            amount=tournament.buyin_amount,
            description=f"{'Re-entrada' if es_reentrada else 'Inscripcion'} Torneo #{tournament.id}",
            timestamp=datetime.utcnow(),
        ))

    # D. Cobrar dealer tip si aplica (Transaccion TOURNAMENT_TIP separada,
    # consistente con pay_late_dealer_tip)
    tips_count = 0
    if registration.pay_tip and tournament.dealer_tip_amount > 0:
        db.add(models.Transaction(
            tournament_id=tournament.id,
            session_id=None,
            player_id=registration.player_id,
            type=models.TransactionType.TOURNAMENT_TIP,
            amount=tournament.dealer_tip_amount,
            description=f"Staff Bonus - Torneo #{tournament.id}",
            timestamp=datetime.utcnow(),
        ))
        tips_count = 1

    if es_reentrada:
        # E'. RE-ENTRADA: reactivar el registro existente.
        t_player.status = "ACTIVE"
        t_player.entries_count = (t_player.entries_count or 1) + 1
        t_player.tips_count = (t_player.tips_count or 0) + tips_count
        if tips_count:
            t_player.is_tip_paid = True
        # Si debía algo de antes, o no paga esta entrada (y no es freeroll),
        # sigue debiendo. El flag es "no debe NINGUNA entrada".
        t_player.is_buyin_paid = bool(t_player.is_buyin_paid) and (
            bool(registration.pay_buyin) or tournament.buyin_amount <= 0
        )
        new_player = t_player
    else:
        # E. Crear Jugador en Torneo
        new_player = models.TournamentPlayer(
            tournament_id=tournament.id,
            player_id=registration.player_id,
            status="ACTIVE",
            rebuys_count=0,
            addons_count=0,
            # coherente con tips_count: un torneo sin tip (monto 0) no marca pagado
            is_tip_paid=tips_count > 0,
            tips_count=tips_count,
            # false = debe la entrada; un freeroll (buyin 0) no debe nada.
            is_buyin_paid=bool(registration.pay_buyin) or tournament.buyin_amount <= 0,
        )
        db.add(new_player)
    await db.flush()
    return new_player


async def _auto_seat_after_register(db: AsyncSession, tournament_id: int,
                                    new_player: models.TournamentPlayer) -> models.TournamentPlayer:
    """Corre DESPUÉS del commit de la inscripción."""
    # Auto-sentar en la mesa OPEN más vacía con cupo (no-op si no hay mesas). Es
    # best-effort y va en commit aparte: si una carrera choca el asiento (índice
    # único), el jugador queda sin mesa (el staff usa "Auto-sentar"), pero el
    # registro NUNCA falla por esto.
    try:
        if await _auto_seat_one(db, tournament_id, new_player):
            await db.commit()
            await db.refresh(new_player)
    except IntegrityError:
        await db.rollback()
        await db.refresh(new_player)

    return new_player


# 4.b PRE-INSCRIPCIONES (formulario público) — lista, confirmar, cancelar, cupo.
# Reglas en app/tournament_prereg.py. Confirmar = el jugador llegó: se busca su
# ficha por teléfono (o se crea) y se inscribe con _register_core, el MISMO
# camino de cobro que la inscripción manual, en un solo commit con el CONFIRMED.
class PreregConfirmIn(BaseModel):
    pay_buyin: bool = True
    pay_tip: bool = False
    # Opcional: el staff eligió a mano a qué ficha corresponde (homónimos,
    # teléfono cambiado). Debe ser del club; _register_core lo valida.
    player_id: Optional[int] = None


class MaxEntriesIn(BaseModel):
    # None = sin cupo. Tope generoso para frenar typos (4000 en vez de 40).
    max_entries: Optional[int] = Field(default=None, ge=1, le=1000)


async def _get_owned_prereg(db: AsyncSession, tournament_id: int, prereg_id: int,
                            club_id: int, *, lock: bool = False):
    q = select(models.TournamentPreregistration).where(
        models.TournamentPreregistration.id == prereg_id,
        models.TournamentPreregistration.tournament_id == tournament_id,
        models.TournamentPreregistration.club_id == club_id,
    )
    if lock:
        q = q.with_for_update()
    prereg = (await db.execute(q)).scalars().first()
    if not prereg:
        raise HTTPException(status_code=404, detail="Pre-inscripción no encontrada")
    return prereg


@router.get("/{tournament_id}/preregistrations")
async def list_preregistrations(
    tournament_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Pre-inscritos PENDING (en cupo y en espera) + contador. Las confirmadas y
    canceladas no se listan: las confirmadas ya están en la tabla del torneo."""
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    entered = await tournament_prereg.entered_count(db, tournament.id)
    pending = await tournament_prereg.pending_preregs(db, tournament.id)
    in_cupo, waitlist = tournament_prereg.split_pending(tournament.max_entries, entered, pending)

    async def row(p, spot, pos):
        match = await tournament_prereg.find_club_player_by_phone(db, current_club.id, p.phone)
        return {
            "id": p.id, "name": p.name, "phone": p.phone,
            "created_at": p.created_at.isoformat() + "Z" if p.created_at else None,
            "spot": spot, "waitlist_position": pos,
            # Sugerencia: ficha del directorio con ese teléfono (si existe).
            "match_player": {"id": match.id, "name": match.name} if match else None,
        }

    rows = [await row(p, "CUPO", None) for p in in_cupo]
    rows += [await row(p, "WAITLIST", i + 1) for i, p in enumerate(waitlist)]
    return {
        "registration_open": tournament_prereg.registration_open(tournament),
        "public_token_club": current_club.public_token,
        "occupancy": await tournament_prereg.occupancy(db, tournament),
        "preregistrations": rows,
    }


@router.post("/{tournament_id}/preregistrations/{prereg_id}/confirm",
             response_model=schemas.TournamentPlayerSchema)
async def confirm_preregistration(
    tournament_id: int,
    prereg_id: int,
    data: PreregConfirmIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="Torneo no válido o finalizado")
    if tournament.status == "SCHEDULED":
        raise HTTPException(status_code=400,
                            detail="Abre el torneo antes de confirmar a los pre-inscritos")

    # Lock: dos toques seguidos en "Confirmar" no deben cobrar dos veces.
    prereg = await _get_owned_prereg(db, tournament.id, prereg_id, current_club.id, lock=True)
    if prereg.status != "PENDING":
        raise HTTPException(status_code=400, detail="Esta pre-inscripción ya fue atendida")

    if data.player_id is not None:
        player_id = data.player_id  # _register_core valida que sea del club
        via = "manual"
    else:
        player = await tournament_prereg.find_club_player_by_phone(db, current_club.id, prereg.phone)
        if player is None:
            # Recién ahora nace la ficha: el formulario anónimo no crea fichas.
            player = models.Player(club_id=current_club.id, name=prereg.name, phone=prereg.phone)
            db.add(player)
            await db.flush()
            via = "new-ficha"
        else:
            via = "match-phone"
        player_id = player.id

    # ¿Ya está jugando (el staff lo inscribió a mano antes de ver la lista)?
    # Se marca CONFIRMED sin cobrar otra vez. Un ELIMINATED sí sigue el flujo
    # normal: sería una re-entrada pagada.
    already = (await db.execute(
        select(models.TournamentPlayer).where(
            models.TournamentPlayer.tournament_id == tournament.id,
            models.TournamentPlayer.player_id == player_id,
            models.TournamentPlayer.status != "ELIMINATED",
        )
    )).scalars().first()
    if already is not None:
        prereg.status = "CONFIRMED"
        prereg.player_id = player_id
        prereg.confirmed_at = datetime.utcnow()
        await log_action(
            db, request=request, club=current_club,
            action=AuditAction.TOURNAMENT_PREREG_CONFIRM,
            entity_type="TournamentPreregistration", entity_id=prereg.id,
            meta={"tournament_id": tournament.id, "player_id": player_id,
                  "via": f"{via}:already-entered"},
        )
        await db.commit()
        await db.refresh(already)
        return already

    new_player = await _register_core(
        db, current_club, tournament, player_id,
        pay_buyin=data.pay_buyin, pay_tip=data.pay_tip,
    )
    prereg.status = "CONFIRMED"
    prereg.player_id = player_id
    prereg.confirmed_at = datetime.utcnow()
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_PREREG_CONFIRM,
        entity_type="TournamentPreregistration", entity_id=prereg.id,
        meta={"tournament_id": tournament.id, "player_id": player_id, "via": via,
              "pay_buyin": data.pay_buyin, "pay_tip": data.pay_tip},
    )
    await db.commit()
    await db.refresh(new_player)
    return await _auto_seat_after_register(db, tournament.id, new_player)


@router.post("/{tournament_id}/preregistrations/{prereg_id}/cancel", status_code=200)
async def cancel_preregistration(
    tournament_id: int,
    prereg_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    prereg = await _get_owned_prereg(db, tournament.id, prereg_id, current_club.id, lock=True)
    if prereg.status != "PENDING":
        raise HTTPException(status_code=400, detail="Esta pre-inscripción ya fue atendida")
    prereg.status = "CANCELLED"
    prereg.cancelled_at = datetime.utcnow()
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_PREREG_CANCEL,
        entity_type="TournamentPreregistration", entity_id=prereg.id,
        meta={"tournament_id": tournament.id},
    )
    await db.commit()
    return {"ok": True}


@router.patch("/{tournament_id}/max-entries", response_model=schemas.TournamentResponse)
async def update_max_entries(
    tournament_id: int,
    data: MaxEntriesIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Cupo de inscritos. Bajarlo no saca a nadie: los que no caben pasan a
    lista de espera (se deriva, ver app/tournament_prereg.py)."""
    tournament = await _get_owned_tournament(db, tournament_id, current_club.id)
    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="Torneo no válido o finalizado")
    old = tournament.max_entries
    tournament.max_entries = data.max_entries
    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_MAX_ENTRIES_UPDATE,
        entity_type="Tournament", entity_id=tournament.id,
        meta={"from": old, "to": data.max_entries},
    )
    await db.commit()
    await db.refresh(tournament)
    return tournament

# 5. PAGAR DEALER TIP TARDE
@router.post("/{tournament_id}/players/{player_id}/pay-tip", response_model=schemas.TournamentPlayerSchema)
async def pay_late_dealer_tip(
    tournament_id: int,
    player_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # A. Validar ownership del torneo ANTES de consultar al jugador: si no, la
    # respuesta distingue jugador-existe vs no-existe en torneos ajenos (oráculo
    # de enumeración cross-tenant).
    tournament_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = tournament_result.scalars().first()

    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    # B. Buscar jugador
    result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == player_id)
    )
    t_player = result.scalars().first()

    if not t_player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en este torneo")

    if tournament.dealer_tip_amount <= 0:
        raise HTTPException(status_code=400, detail="Este torneo no tiene Dealer Tip configurado")

    # C. Cobrar
    new_transaction = models.Transaction(
        tournament_id=tournament_id,
        session_id=None,
        player_id=player_id,
        type=models.TransactionType.TOURNAMENT_TIP,
        amount=tournament.dealer_tip_amount,
        description=f"Staff Bonus #{(t_player.tips_count or 0) + 1} - Torneo #{tournament.id}",
        timestamp=datetime.utcnow()
    )
    db.add(new_transaction)

    # D. Actualizar estado
    t_player.is_tip_paid = True
    t_player.tips_count = (t_player.tips_count or 0) + 1

    await db.commit()
    await db.refresh(t_player)

    return t_player


# 6. REGISTRAR REBUY (Sencillo o Doble)
def _ensure_money_play_allowed(tournament: models.Tournament, t_player: models.TournamentPlayer, label: str) -> None:
    """Guard de estado para jugadas de plata (rebuy/addon): el torneo debe estar
    en curso y el jugador vivo. Sin esto se podía cobrar en un torneo finalizado
    o a un jugador ya eliminado (auditoría 2026-05-22)."""
    if tournament.status not in ("REGISTERING", "RUNNING"):
        raise HTTPException(
            status_code=400,
            detail=f"No se puede registrar {label}: el torneo no está en curso (estado {tournament.status}).",
        )
    if t_player.status != "ACTIVE":
        raise HTTPException(
            status_code=400,
            detail=f"No se puede registrar {label}: el jugador ya fue eliminado.",
        )


def _ensure_window_open(tournament: models.Tournament, until_level, label: str) -> None:
    """Ventana de rebuy/addon (T4): si hay un nivel límite y el reloj ya lo pasó,
    rechaza. NULL/0 = sin límite. Usa el nivel EFECTIVO (acotado a la estructura)."""
    if until_level and tournament_clock.live_level(tournament) > until_level:
        raise HTTPException(
            status_code=400,
            detail=f"El período de {label} cerró (disponible hasta el nivel {until_level}).",
        )


@router.post("/{tournament_id}/rebuy", response_model=schemas.TournamentPlayerSchema)
async def register_rebuy(
    tournament_id: int,
    request: RebuyAddonRequest,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # 1. Buscar Torneo y Jugador
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = t_result.scalars().first()

    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == request.player_id)
    )
    t_player = p_result.scalars().first()

    if not tournament or not t_player:
        raise HTTPException(status_code=404, detail="Torneo o Jugador no encontrado")

    _ensure_money_play_allowed(tournament, t_player, "un rebuy")
    _ensure_window_open(tournament, tournament.rebuy_until_level, "rebuys")

    # 2. Determinar precio según el tipo
    amount = 0
    desc = ""
    
    if request.type == "SINGLE":
        amount = tournament.rebuy_price
        desc = f"Rebuy Sencillo - Torneo #{tournament.id}"
    elif request.type == "DOUBLE":
        amount = tournament.double_rebuy_price
        desc = f"Rebuy Doble - Torneo #{tournament.id}"
    else:
        raise HTTPException(status_code=400, detail="Tipo inválido (Use SINGLE o DOUBLE)")

    if amount <= 0:
        raise HTTPException(status_code=400, detail="El precio de este Rebuy es 0 o no está configurado")

    # 3. Crear Transacción
    new_transaction = models.Transaction(
        tournament_id=tournament.id,
        session_id=None,
        player_id=request.player_id,
        type=models.TransactionType.TOURNAMENT_REBUY, # ✅ Usamos el Enum
        amount=amount,
        description=desc,
        timestamp=datetime.utcnow()
    )
    db.add(new_transaction)

    # 4. Actualizar contadores (después del guard de precio: el invariante
    # singles = total - dobles solo se toca si la jugada realmente procede).
    if request.type == "DOUBLE":
        t_player.double_rebuys_count += 1
    t_player.rebuys_count += 1

    await db.commit()
    await db.refresh(t_player)
    return t_player

# 7. REGISTRAR ADD-ON (Sencillo o Doble)
@router.post("/{tournament_id}/addon", response_model=schemas.TournamentPlayerSchema)
async def register_addon(
    tournament_id: int,
    request: RebuyAddonRequest,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # (Lógica casi idéntica a Rebuy, pero con Addon)
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = t_result.scalars().first()
    
    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == request.player_id)
    )
    t_player = p_result.scalars().first()

    if not tournament or not t_player:
        raise HTTPException(status_code=404, detail="Datos no encontrados")

    _ensure_money_play_allowed(tournament, t_player, "un add-on")
    _ensure_window_open(tournament, tournament.addon_until_level, "add-ons")

    amount = 0
    desc = ""
    
    if request.type == "SINGLE":
        amount = tournament.addon_price
        desc = f"Add-on Sencillo - Torneo #{tournament.id}"
    elif request.type == "DOUBLE":
        amount = tournament.double_addon_price
        desc = f"Add-on Doble - Torneo #{tournament.id}"
    else:
        raise HTTPException(status_code=400, detail="Tipo inválido")

    if amount <= 0:
        raise HTTPException(status_code=400, detail="Precio no configurado")

    new_transaction = models.Transaction(
        tournament_id=tournament.id,
        session_id=None,
        player_id=request.player_id,
        type=models.TransactionType.TOURNAMENT_ADDON, # ✅ Enum correcto
        amount=amount,
        description=desc,
        timestamp=datetime.utcnow()
    )
    db.add(new_transaction)

    # Contador doble después del guard de precio (invariante singles = total - dobles).
    if request.type == "DOUBLE":
        t_player.double_addons_count += 1

    t_player.addons_count += 1
    
    await db.commit()
    await db.refresh(t_player)
    return t_player

class UndoRequest(BaseModel):
    player_id: int
    action: str  # "rebuy", "addon" o "tip"
    # "SINGLE" o "DOUBLE"; el tip lo ignora. Sin default: un rebuy/addon sin
    # type debe dar 400, no deshacer un Sencillo en silencio.
    type: Optional[str] = None

@router.post("/{tournament_id}/undo", response_model=schemas.TournamentPlayerSchema)
async def undo_action(
    tournament_id: int,
    request: UndoRequest,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = t_result.scalars().first()

    # with_for_update: dos undos simultáneos (doble click) no pueden leer el
    # mismo contador y borrar dos transacciones dejando ledger != contadores.
    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == request.player_id)
        .with_for_update()
    )
    t_player = p_result.scalars().first()

    if not tournament or not t_player:
        raise HTTPException(status_code=404, detail="Torneo o Jugador no encontrado")

    # Deshacer solo con el torneo vivo: tras finalizar, los premios ya se
    # calcularon sobre estos contadores y tocarlos desincroniza ledger vs pozo.
    # (Sí se permite sobre un jugador eliminado: es una herramienta de corrección.)
    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="No se puede deshacer: el torneo ya finalizó.")

    if request.action == "rebuy":
        if request.type == "SINGLE":
            single_count = t_player.rebuys_count - t_player.double_rebuys_count
            if single_count <= 0:
                raise HTTPException(status_code=400, detail="No hay rebuys sencillos para deshacer")
            t_player.rebuys_count -= 1
        elif request.type == "DOUBLE":
            if t_player.double_rebuys_count <= 0:
                raise HTTPException(status_code=400, detail="No hay rebuys dobles para deshacer")
            t_player.double_rebuys_count -= 1
            t_player.rebuys_count -= 1
        else:
            raise HTTPException(status_code=400, detail="Tipo invalido")
    elif request.action == "addon":
        if request.type == "SINGLE":
            single_count = t_player.addons_count - t_player.double_addons_count
            if single_count <= 0:
                raise HTTPException(status_code=400, detail="No hay add-ons sencillos para deshacer")
            t_player.addons_count -= 1
        elif request.type == "DOUBLE":
            if t_player.double_addons_count <= 0:
                raise HTTPException(status_code=400, detail="No hay add-ons dobles para deshacer")
            t_player.double_addons_count -= 1
            t_player.addons_count -= 1
        else:
            raise HTTPException(status_code=400, detail="Tipo invalido")
    elif request.action == "tip":
        # Deshacer un dealer tip cobrado por error (registro o pay-tip tardío).
        if (t_player.tips_count or 0) <= 0:
            raise HTTPException(status_code=400, detail="No hay tips para deshacer")
        t_player.tips_count -= 1
        t_player.is_tip_paid = t_player.tips_count > 0
    else:
        raise HTTPException(status_code=400, detail="Accion invalida")

    # Eliminar la ultima transaccion del MISMO tipo (sencillo/doble) que se deshizo.
    # Las descripciones distinguen "Sencillo" vs "Doble"; sin este filtro se borraba
    # la transaccion mas reciente sin importar el tipo, desincronizando el ledger de
    # transacciones contra los contadores (ej: deshacer un single borraba un double).
    # El tip no tiene subtipos: se borra el TOURNAMENT_TIP más reciente sin filtro.
    if request.action == "tip":
        tx_type = models.TransactionType.TOURNAMENT_TIP
        desc_keyword = None
    else:
        tx_type = models.TransactionType.TOURNAMENT_REBUY if request.action == "rebuy" else models.TransactionType.TOURNAMENT_ADDON
        desc_keyword = "Doble" if request.type == "DOUBLE" else "Sencillo"
    tx_query = (
        select(models.Transaction)
        .where(models.Transaction.tournament_id == tournament_id)
        .where(models.Transaction.player_id == request.player_id)
        .where(models.Transaction.type == tx_type)
    )
    if desc_keyword:
        tx_query = tx_query.where(models.Transaction.description.ilike(f"%{desc_keyword}%"))
    last_tx = await db.execute(tx_query.order_by(models.Transaction.timestamp.desc()).limit(1))
    tx = last_tx.scalars().first()
    if tx:
        await db.execute(delete(models.Transaction).where(models.Transaction.id == tx.id))

    await db.commit()
    await db.refresh(t_player)
    return t_player

@router.post("/{tournament_id}/players/{player_id}/eliminate", response_model=schemas.TournamentPlayerSchema)
async def eliminate_player(
    tournament_id: int,
    player_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # Verificar torneo pertenece al club
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = t_result.scalars().first()
    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    # Buscar jugador
    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == player_id)
    )
    t_player = p_result.scalars().first()
    if not t_player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en el torneo")

    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="El torneo ya finalizó; no se puede eliminar jugadores.")

    if t_player.status == "ELIMINATED":
        raise HTTPException(status_code=400, detail="El jugador ya fue eliminado")

    t_player.status = "ELIMINATED"
    # Liberar el cupo: el eliminado deja de ocupar asiento en su mesa.
    t_player.table_id = None
    t_player.seat_number = None
    await db.commit()
    await db.refresh(t_player)
    return t_player


@router.post("/{tournament_id}/players/{player_id}/reactivate", response_model=schemas.TournamentPlayerSchema)
async def reactivate_player(
    tournament_id: int,
    player_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    """DESHACER un bust reciente: ELIMINATED -> ACTIVE. No mueve plata (el bust
    nunca la movió: sus cobros siguen en el pozo y entries_count no cambia — es
    lo contrario de la RE-ENTRADA, que sí cobra otra entrada). Re-sienta
    best-effort, igual que el registro."""
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = t_result.scalars().first()
    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")
    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="El torneo ya finalizó; no se puede reactivar jugadores.")

    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == player_id)
        .with_for_update()
    )
    t_player = p_result.scalars().first()
    if not t_player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en el torneo")
    if t_player.status != "ELIMINATED":
        raise HTTPException(status_code=400, detail="El jugador no está eliminado")

    t_player.status = "ACTIVE"
    await db.commit()
    await db.refresh(t_player)

    # Re-sentar best-effort en commit aparte: si una carrera choca el asiento,
    # el jugador queda en espera pero la reactivación NUNCA falla por esto.
    try:
        if await _auto_seat_one(db, tournament.id, t_player):
            await db.commit()
            await db.refresh(t_player)
    except IntegrityError:
        await db.rollback()
        await db.refresh(t_player)
    return t_player


# QUITAR INSCRIPCIÓN (mal inscrito). Distinto de "Eliminar" (bust): el bust
# conserva el registro y sus cobros porque el pozo se calcula con los inscritos.
# Quitar es para un registro ERRADO: borra la inscripción Y sus transacciones
# (entrada, propinas, rebuys, add-ons), como si nunca hubiera entrado.
@router.delete("/{tournament_id}/players/{player_id}", status_code=200)
async def unregister_player(
    tournament_id: int,
    player_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
    current_user: models.User = Depends(require_role([
        models.UserRole.OWNER, models.UserRole.MANAGER, models.UserRole.CASHIER,
    ])),
):
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = t_result.scalars().first()
    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    if tournament.status in TERMINAL_STATUSES:
        raise HTTPException(status_code=400, detail="El torneo ya finalizó; no se puede quitar inscripciones.")

    # with_for_update: un rebuy/addon/tip en vuelo sobre este registro bloquea acá
    # y muere con el registro borrado, en vez de dejar una transacción huérfana.
    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == player_id)
        .with_for_update()
    )
    t_player = p_result.scalars().first()
    if not t_player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado en el torneo")

    # Solo los cobros del torneo al jugador; si mañana aparece otro tipo colgado
    # del torneo (ej. pago de premio), este delete NO debe barrerlo en silencio.
    money_types = (
        models.TransactionType.TOURNAMENT_ENTRY, models.TransactionType.TOURNAMENT_TIP,
        models.TransactionType.TOURNAMENT_REBUY, models.TransactionType.TOURNAMENT_ADDON,
    )
    try:
        # Snapshot con detalle: si después borran el torneo entero, este meta queda
        # como única fuente para reconstruir la plata que se evaporó.
        txs = (await db.execute(
            select(models.Transaction)
            .where(models.Transaction.tournament_id == tournament_id)
            .where(models.Transaction.player_id == player_id)
            .where(models.Transaction.type.in_(money_types))
        )).scalars().all()

        await db.execute(
            delete(models.Transaction)
            .where(models.Transaction.tournament_id == tournament_id)
            .where(models.Transaction.player_id == player_id)
            .where(models.Transaction.type.in_(money_types))
        )
        await db.execute(delete(models.TournamentPlayer).where(models.TournamentPlayer.id == t_player.id))

        await log_action(
            db, request=request, club=current_club, user=current_user,
            action=AuditAction.TOURNAMENT_PLAYER_UNREGISTER,
            entity_type="TournamentPlayer", entity_id=t_player.id,
            meta={
                "tournament_id": tournament_id, "player_id": player_id,
                "status": t_player.status,
                "is_buyin_paid": t_player.is_buyin_paid, "is_tip_paid": t_player.is_tip_paid,
                "rebuys_count": t_player.rebuys_count, "addons_count": t_player.addons_count,
                "double_rebuys_count": t_player.double_rebuys_count,
                "double_addons_count": t_player.double_addons_count,
                "tips_count": t_player.tips_count,
                "transactions_deleted": len(txs),
                "amount_deleted": float(sum(t.amount for t in txs)),
                "transactions": [
                    {"type": str(t.type.value if hasattr(t.type, "value") else t.type),
                     "amount": t.amount, "is_paid": t.is_paid, "method": t.method}
                    for t in txs
                ],
            },
        )
        await db.commit()
        return {"message": "Inscripción quitada. Sus cobros del torneo fueron borrados."}
    except Exception as e:
        await db.rollback()
        logger.error("Error quitando inscripción t=%d p=%d: %s", tournament_id, player_id, e)
        raise HTTPException(status_code=500, detail="Error interno al quitar la inscripción")


@router.post("/{tournament_id}/finalize", response_model=schemas.TournamentResponse)
async def finalize_tournament(
    tournament_id: int,
    data: schemas.TournamentFinalize,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # 1. Traer el Torneo y Jugadores
    result = await db.execute(
        select(models.Tournament)
        .options(selectinload(models.Tournament.players))
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    tournament = result.scalars().first()
    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    # 2. Calcular el Pozo Final (Backend Source of Truth)
    # entries_count: 1 normal + 1 por cada re-entrada; cada entrada suma al pozo.
    total_buyins = sum((p.entries_count or 1) for p in tournament.players) * tournament.buyin_amount
    total_rebuys_money = sum([
        (p.rebuys_count - p.double_rebuys_count) * tournament.rebuy_price +
        p.double_rebuys_count * tournament.double_rebuy_price
        for p in tournament.players
    ])
    total_addons_money = sum([
        (p.addons_count - p.double_addons_count) * tournament.addon_price +
        p.double_addons_count * tournament.double_addon_price
        for p in tournament.players
    ])
    
    gross_pot = total_buyins + total_rebuys_money + total_addons_money
    rake_amount = gross_pot * (tournament.rake_percentage / 100)
    net_pot = gross_pot - rake_amount

    # 3. Procesar Ganadores
    winner_ids = [w.player_id for w in data.winners]
    
    # Mapa de porcentajes (posición -> %)
    # tournament.payout_structure es una lista [50, 30, 20]
    payout_map = {i+1: pct for i, pct in enumerate(tournament.payout_structure)}

    for p in tournament.players:
        # Buscamos si este jugador está en la lista de ganadores enviada
        winner_data = next((w for w in data.winners if w.player_id == p.player_id), None)
        
        if winner_data:
            rank = winner_data.rank
            pct = payout_map.get(rank, 0)
            prize = net_pot * (pct / 100)
            
            p.status = "WINNER"
            p.rank = rank
            # round, no truncar: int() a secas se comía pesos del pozo repartido
            # Half-up (no banker's): paridad exacta con el Math.round del recap
            # y la ceremonia en el frontend (round() de Python difiere en .5).
            p.prize_collected = int(prize + 0.5)
        else:
            # Si no está en la lista de ganadores, es eliminado automáticamente
            p.status = "ELIMINATED"
            p.prize_collected = 0
            # Si no tenía rank, le ponemos 999 o calculamos (opcional, por ahora lo dejamos null o alto)
            if not p.rank: 
                p.rank = 0 

    # 4. Cerrar Torneo
    tournament.status = "COMPLETED"
    tournament.end_time = datetime.utcnow()
    await _close_open_dealer_shifts(db, tournament.id, tournament.end_time)

    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.TOURNAMENT_FINALIZE,
        entity_type="Tournament", entity_id=tournament.id,
        meta={
            "name": tournament.name,
            "gross_pot": gross_pot, "net_pot": net_pot, "rake_amount": rake_amount,
            "winners": [{"player_id": w.player_id, "rank": w.rank} for w in data.winners],
            "players_count": len(tournament.players),
        },
    )
    await db.commit()
    await db.refresh(tournament)
    return tournament

@router.get("/{tournament_id}/details")
async def get_tournament_details(
    tournament_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    # A. Buscar el torneo y sus jugadores
    result = await db.execute(
        select(models.Tournament)
        .options(selectinload(models.Tournament.players))
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    t = result.scalars().first()
    if not t:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    # B. Calcular finanzas y lista de jugadores
    total_buyins = 0
    total_rebuys_money = 0
    total_addons_money = 0
    total_prizes_paid = 0
    
    players_data = []

    for p in t.players:
        # Recuperar nombre del jugador
        p_name_res = await db.execute(select(models.Player.name).where(models.Player.id == p.player_id))
        p_name = p_name_res.scalar() or "Desconocido"

        # rebuys_count y addons_count son TOTALES (singles + doubles).
        # Para calcular costo: singles = total - dobles, dobles = como esten.
        single_rebuys = max(0, (p.rebuys_count or 0) - (p.double_rebuys_count or 0))
        single_addons = max(0, (p.addons_count or 0) - (p.double_addons_count or 0))

        p_rebuys_cost = single_rebuys * t.rebuy_price + (p.double_rebuys_count or 0) * t.double_rebuy_price
        p_addons_cost = single_addons * t.addon_price + (p.double_addons_count or 0) * t.double_addon_price
        p_tips_cost = (p.tips_count or 0) * (t.dealer_tip_amount or 0)
        p_buyins_cost = (p.entries_count or 1) * t.buyin_amount  # 1 + re-entradas
        p_invested = p_buyins_cost + p_rebuys_cost + p_addons_cost + p_tips_cost

        # Sumar a totales del torneo
        total_buyins += p_buyins_cost
        total_rebuys_money += p_rebuys_cost
        total_addons_money += p_addons_cost
        total_prizes_paid += (p.prize_collected or 0)

        players_data.append({
            "player_id": p.player_id,
            "name": p_name,
            "rank": p.rank if p.rank else 999,
            "rebuys_count": p.rebuys_count or 0,  # ya es el total (singles + dobles)
            "addons_count": p.addons_count or 0,
            "invested": p_invested,
            "prize": p.prize_collected or 0,
            "net_profit": (p.prize_collected or 0) - p_invested
        })

    # C. Calcular Rake y Totales
    gross_pot = total_buyins + total_rebuys_money + total_addons_money
    rake_total = gross_pot * (t.rake_percentage / 100)
    
    # Ordenar por Ranking
    players_data.sort(key=lambda x: x["rank"])

    return {
        "financials": {
            "gross_pot": gross_pot,
            "rake_total": rake_total,
            "prizes_paid": total_prizes_paid,
            "players_count": len(players_data)
        },
        "players": players_data
    }

@router.delete("/{tournament_id}", status_code=204)
async def delete_tournament(
    tournament_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
    _: models.User = Depends(require_role([models.UserRole.OWNER])),
):
    # A. Buscar el torneo
    result = await db.execute(select(models.Tournament).where(models.Tournament.id == tournament_id))
    tournament = result.scalar_one_or_none()

    if not tournament:
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    # B. Verificar seguridad (que sea del mismo club)
    if tournament.club_id != current_club.id:
        raise HTTPException(status_code=403, detail="No tienes permiso para eliminar este torneo")

    # Snapshot financiero ANTES de borrar (coherente con borrar sesión de cash):
    # todo lo del torneo se evapora; queda en la auditoría para poder
    # reconstruir el efecto de la eliminación.
    money_rows = (await db.execute(
        select(models.Transaction.type, func.count(models.Transaction.id), func.coalesce(func.sum(models.Transaction.amount), 0))
        .where(models.Transaction.tournament_id == tournament_id)
        .group_by(models.Transaction.type)
    )).all()
    shifts = (await db.execute(
        select(models.TournamentDealerShift).where(models.TournamentDealerShift.tournament_id == tournament_id)
    )).scalars().all()
    dealer_cost = 0.0
    for sh in shifts:
        if sh.end_time is None:
            continue
        # Misma fórmula que services.tournament_dealer_cost_in_range (fuente única).
        elapsed_min = max(0, int((sh.end_time - sh.start_time).total_seconds() // 60))
        dealer_cost += services.shift_payment_breakdown(
            round(elapsed_min / 60.0, 2), sh.tournament_hourly_rate_cop or 0, 0, None
        )["club_payment"]
    players_count = (await db.execute(
        select(func.count(models.TournamentPlayer.id)).where(models.TournamentPlayer.tournament_id == tournament_id)
    )).scalar() or 0
    snapshot = {
        "name": tournament.name,
        "status": tournament.status,
        "players": players_count,
        "transactions_deleted": sum(int(n) for _, n, _ in money_rows),
        "money_by_type": {str(getattr(ty, "value", ty)): float(total) for ty, _, total in money_rows},
        "rake_percentage": tournament.rake_percentage,
        "dealer_shifts": len(shifts),
        "dealer_cost": round(dealer_cost, 2),
    }

    try:
        # C. LIMPIEZA EN CASCADA (El orden es vital) 🧹
        
        # 1. Borrar Transacciones vinculadas (Rebuys, Addons pagados, etc.)
        # Si no borras esto, la BD gritará porque hay dinero vinculado al ID del torneo.
        await db.execute(
            delete(models.Transaction).where(models.Transaction.tournament_id == tournament_id)
        )
        
        # 2. Borrar Jugadores Inscritos (TournamentPlayers)
        # Esto es único de torneos. Si no borras la lista de inscritos, no puedes borrar el torneo.
        await db.execute(
            delete(models.TournamentPlayer).where(models.TournamentPlayer.tournament_id == tournament_id)
        )

        # 2.b Pre-inscripciones del formulario público (la FK ya es ON DELETE
        # CASCADE; explícito igual, como el resto de esta limpieza).
        await db.execute(
            delete(models.TournamentPreregistration)
            .where(models.TournamentPreregistration.tournament_id == tournament_id)
        )

        # 2.c Mesas del torneo y lo que cuelga de ellas. Sin esto, borrar un
        # torneo que alguna vez tuvo mesas reventaba con FK (500). Orden:
        # alertas de dealer y turnos apuntan a la mesa; la mesa al torneo. Los
        # TournamentPlayer (table_id) ya se borraron en el paso 2.
        table_ids = select(models.TournamentTable.id).where(
            models.TournamentTable.tournament_id == tournament_id
        )
        await db.execute(
            delete(models.DealerAlert).where(models.DealerAlert.tournament_table_id.in_(table_ids))
        )
        await db.execute(
            delete(models.TournamentDealerShift)
            .where(models.TournamentDealerShift.tournament_id == tournament_id)
        )
        await db.execute(
            delete(models.TournamentTable).where(models.TournamentTable.tournament_id == tournament_id)
        )

        # 3. Borrar el Torneo
        await db.execute(delete(models.Tournament).where(models.Tournament.id == tournament_id))
        await log_action(
            db, request=request, club=current_club,
            action=AuditAction.TOURNAMENT_DELETE,
            entity_type="Tournament", entity_id=tournament_id,
            meta=snapshot,
        )
        await db.commit()

        return None # 204 No Content

    except Exception as e:
        await db.rollback()
        logger.error("Error borrando torneo %d: %s", tournament_id, e)
        raise HTTPException(status_code=500, detail=f"Error interno BD: {str(e)}")

@router.post("/{tournament_id}/players/{player_id}/toggle-paid", response_model=schemas.TournamentPlayerSchema)
async def toggle_tournament_buyin_paid(
    tournament_id: int,
    player_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    """Toggle del estado de pago de la entrada del jugador en el torneo."""
    t_result = await db.execute(
        select(models.Tournament)
        .where(models.Tournament.id == tournament_id)
        .where(models.Tournament.club_id == current_club.id)
    )
    if not t_result.scalars().first():
        raise HTTPException(status_code=404, detail="Torneo no encontrado")

    p_result = await db.execute(
        select(models.TournamentPlayer)
        .where(models.TournamentPlayer.tournament_id == tournament_id)
        .where(models.TournamentPlayer.player_id == player_id)
    )
    t_player = p_result.scalars().first()
    if not t_player:
        raise HTTPException(status_code=404, detail="Jugador no encontrado")

    t_player.is_buyin_paid = not (t_player.is_buyin_paid or False)
    await db.commit()
    await db.refresh(t_player)
    return t_player
