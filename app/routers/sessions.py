# app/routers/sessions.py
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.future import select
from sqlalchemy import func, case, text, delete
from typing import List
from decimal import Decimal
from datetime import datetime, date
import secrets
import traceback
import logging

logger = logging.getLogger(__name__)

# Importamos modelos y esquemas
from .. import models, schemas, services, player_stats, push_triggers
# Importamos las dependencias SaaS
from ..dependencies import get_db, get_current_club, require_role
from ..audit import log_action, AuditAction

router = APIRouter(
    prefix="/sessions",
    tags=["Sessions"]
)
logger = logging.getLogger("uvicorn.error")

# Nombres reservados de líneas de GASTO en FinancialDistribution. Se excluyen del
# tracking mensual de meta para que no se cuenten como abono aunque un club nombre
# una regla igual.
_EXPENSE_LINE_NAMES = ("Salario Dealers", "Cortesías")

# ---------------------------------------------------------
# 1. ABRIR SESIÓN (Start Session)
# ---------------------------------------------------------
@router.post("/", response_model=schemas.SessionResponse)
async def create_session(
    session_in: schemas.SessionCreate,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Crear una nueva sesion. Multi-mesa: pueden coexistir varias sesiones OPEN en el mismo club."""
    new_session = models.Session(
        status=models.SessionStatus.OPEN,
        start_time=datetime.utcnow(),
        club_id=current_club.id,
        name=(session_in.name or None) if session_in else None,
        public_token=secrets.token_urlsafe(12),  # link público del dealer
        max_players=(session_in.max_players if session_in else 9),
    )
    db.add(new_session)
    await db.commit()
    await db.refresh(new_session)
    # "Hoy hay mesa": push a los jugadores suscritos del club. Fire-and-forget
    # DESPUÉS del commit (sesión DB propia, dedupe 1/día adentro): abrir la mesa
    # jamás se demora ni falla por culpa de las notificaciones.
    push_triggers.spawn(push_triggers.notify_table_open(current_club.id, current_club.name))
    return new_session


# ---------------------------------------------------------
# 2. LISTAR SESIONES (History)
# ---------------------------------------------------------
@router.get("/", response_model=List[schemas.SessionResponse])
async def read_sessions(skip: int = 0, limit: int = 100, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    result = await db.execute(
        select(models.Session)
        .where(models.Session.club_id == current_club.id)
        .order_by(models.Session.id.desc())
        .offset(skip)
        .limit(limit)
    )
    return result.scalars().all()


# ---------------------------------------------------------
# 2.b RESUMEN DE MESAS ACTIVAS (multi-mesa: stats agregados por sesion)
# ---------------------------------------------------------
@router.get("/active-summary")
async def get_active_sessions_summary(
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """
    Devuelve la lista de mesas OPEN del club con stats agregados por mesa
    (player_count, total_buyin, last_activity_at) en una sola query.
    Util para mostrar indicadores en la lista de mesas y en los tabs.
    """
    sql = text("""
        SELECT
            s.id,
            s.name,
            s.public_token,
            s.max_players,
            s.start_time,
            CAST(s.status AS TEXT) AS status,
            -- Jugador EN MESA = su última entrada (BUYIN/REBUY) es posterior a su
            -- última salida (CASHOUT o BUST). El cashout también libera el cupo
            -- (bug 2026-07-03: solo se restaba el BUST); si recompra, cuenta de nuevo.
            COALESCE(a.cnt, 0) AS players_count,
            COALESCE(SUM(CASE WHEN CAST(t.type AS TEXT) IN ('BUYIN', 'REBUY')
                              THEN t.amount ELSE 0 END), 0) AS total_buyin,
            COALESCE(SUM(CASE WHEN CAST(t.type AS TEXT) = 'CASHOUT'
                              THEN t.amount ELSE 0 END), 0) AS total_cashout,
            MAX(t.timestamp) AS last_activity_at
        FROM sessions s
        LEFT JOIN transactions t ON t.session_id = s.id
        LEFT JOIN (
            SELECT session_id, COUNT(*) AS cnt FROM (
                SELECT tx.session_id, tx.player_id,
                    MAX(CASE WHEN CAST(tx.type AS TEXT) IN ('BUYIN','REBUY') THEN tx.timestamp END) AS in_ts,
                    MAX(CASE WHEN CAST(tx.type AS TEXT) IN ('CASHOUT','BUST') THEN tx.timestamp END) AS out_ts
                FROM transactions tx
                WHERE tx.session_id IN (SELECT id FROM sessions WHERE club_id = :cid AND status = 'OPEN')
                GROUP BY tx.session_id, tx.player_id
            ) x
            WHERE x.in_ts IS NOT NULL AND (x.out_ts IS NULL OR x.in_ts > x.out_ts)
            GROUP BY session_id
        ) a ON a.session_id = s.id
        WHERE s.club_id = :cid
          AND s.status = 'OPEN'
        GROUP BY s.id, s.name, s.max_players, s.start_time, s.status, a.cnt
        ORDER BY s.id DESC
    """)
    rows = (await db.execute(sql, {"cid": current_club.id})).fetchall()
    return [
        {
            "id": r.id,
            "name": r.name,
            "public_token": r.public_token,
            "max_players": int(r.max_players) if r.max_players else None,
            "seats_available": max(0, int(r.max_players) - int(r.players_count or 0)) if r.max_players else None,
            "status": r.status,
            "start_time": r.start_time.isoformat() if r.start_time else None,
            "players_count": int(r.players_count or 0),
            "total_buyin": float(r.total_buyin or 0),
            "total_cashout": float(r.total_cashout or 0),
            "last_activity_at": r.last_activity_at.isoformat() if r.last_activity_at else None,
        }
        for r in rows
    ]


# ---------------------------------------------------------
# 3. ESTADÍSTICAS / AUDITORÍA EN TIEMPO REAL
# ---------------------------------------------------------
async def _build_players_stats(db: AsyncSession, session: models.Session) -> dict:
    """Calcula los stats de jugadores y detalle de transacciones para una sesion dada."""
    # 1. SQL para TOTALES (Incluye la lógica de BONOS)
    sql = text("""
        SELECT 
            p.id as player_id,
            p.name,
            p.phone,
            COALESCE(SUM(CASE WHEN t.type IN ('BUYIN', 'REBUY') THEN t.amount ELSE 0 END), 0) as total_buyin,
            COALESCE(SUM(CASE WHEN t.type = 'CASHOUT' THEN t.amount ELSE 0 END), 0) as total_cashout,
            COALESCE(SUM(CASE WHEN t.type IN ('SPEND', 'TIP') THEN t.amount ELSE 0 END), 0) as total_spend,
            COALESCE(SUM(CASE WHEN t.type = 'JACKPOT_PAYOUT' THEN t.amount ELSE 0 END), 0) as total_jackpot,
            -- 👇 Lógica de Bonos
            COALESCE(SUM(CASE WHEN t.type = 'BONUS' THEN t.amount ELSE 0 END), 0) as total_bonus,
            MAX(CASE WHEN (t.type = 'BUYIN' OR t.type = 'REBUY') AND t.method = 'DIGITAL' THEN 1 ELSE 0 END) as has_digital,
            MAX(CASE WHEN t.type IN ('BUYIN', 'REBUY') AND COALESCE(t.is_paid, TRUE) = FALSE THEN 1 ELSE 0 END) as has_pending_payment,
            SUM(CASE WHEN t.type IN ('BUYIN', 'REBUY') THEN 1 ELSE 0 END) as buyins_count,
            SUM(CASE WHEN t.type IN ('BUYIN', 'REBUY') AND COALESCE(t.is_paid, FALSE) = TRUE THEN 1 ELSE 0 END) as paid_buyins_count,
            MAX(CASE WHEN t.type = 'BUST' THEN 1 ELSE 0 END) as is_busted,
            MAX(CASE WHEN t.type = 'BUST' THEN t.timestamp END) as busted_at
        FROM players p
        JOIN transactions t ON p.id = t.player_id
        WHERE t.session_id = :sid
          AND p.club_id = :cid  -- defensa: solo jugadores de ESTE club
        GROUP BY p.id, p.name, p.phone
        -- Orden ESTABLE por llegada (primer buy-in): sin ORDER BY, Postgres
        -- devolvía orden arbitrario que cambiaba con cada UPDATE y la tabla
        -- "bailaba" en la UI tras cada cashout/recompra.
        ORDER BY MIN(t.timestamp), p.id
    """)
    
    result = await db.execute(sql, {"sid": session.id, "cid": session.club_id})
    rows = result.fetchall()

    # Estatus VIP (pilar del club por volumen) para distinguir a los jugadores clave
    # EN LA MESA mientras juegan. Solo el booleano; standings cacheado por club. Sin
    # gate de pago: el staff ve a todos los pilares (igual que el directorio).
    standings = await player_stats.compute_club_standings(db, session.club_id)

    # 3. INICIALIZAR EL DICCIONARIO
    players_map = {}

    for r in rows:
        # 👇 Fórmula Contable Actualizada: El bono suma al balance del jugador
        balance = (r.total_cashout + r.total_jackpot + r.total_bonus) - r.total_buyin - r.total_spend

        players_map[r.player_id] = {
            "player_id": r.player_id,
            "name": r.name,
            "is_vip": player_stats.is_vip(standings, r.player_id),
            "phone": r.phone,
            "total_buyin": r.total_buyin,
            "total_cashout": r.total_cashout,
            "total_spend": r.total_spend,
            "total_jackpot": r.total_jackpot,
            "total_bonus": r.total_bonus,  # Guardamos el bono
            "current_balance": balance,
            "has_digital_payments": bool(r.has_digital),
            "has_pending_payment": bool(r.has_pending_payment),
            "buyins_count": int(r.buyins_count or 0),
            "paid_buyins_count": int(r.paid_buyins_count or 0),
            "is_busted": bool(r.is_busted),
            "busted_at": r.busted_at.isoformat() if r.busted_at else None,
            "transactions": []
        }

    # 4. SQL BLINDADO PARA DETALLES 🛡️
    #    Fusiona: Corrección 'timestamp' + Corrección 'Hora Colombia' + Conversión Texto
    sql_details = text("""
        SELECT
            id,
            player_id,
            CAST(type AS TEXT) as type_str,
            amount,
            CAST(method AS TEXT) as method_str,
            COALESCE(is_paid, FALSE) as is_paid,
            -- UTC crudo, como busted_at y el resto de la API: el frontend convierte
            -- UNA sola vez (parseServerDate + America/Bogota). Antes este campo
            -- venía ya en hora Bogotá y el resto en UTC: dos formatos en la misma
            -- respuesta, y cada uno se pintaba con una regla distinta.
            timestamp as created_at
        FROM transactions
        WHERE session_id = :sid
        ORDER BY timestamp DESC
    """)
    
    details_result = await db.execute(sql_details, {"sid": session.id})
    raw_transactions = details_result.fetchall()

    # 5. LLENAR EL DICCIONARIO CON SEGURIDAD
    for tx in raw_transactions:
        try:
            if tx.player_id in players_map:
                # Limpieza de string por si acaso (ej: "TransactionType.BUYIN")
                raw_type = str(tx.type_str)
                clean_type = raw_type.split('.')[-1] if '.' in raw_type else raw_type

                players_map[tx.player_id]["transactions"].append({
                    "id": tx.id,
                    "type": clean_type,
                    "amount": tx.amount,
                    "created_at": tx.created_at.isoformat() if tx.created_at else None,
                    "method": tx.method_str or "CASH",
                    "is_paid": bool(tx.is_paid),
                })
        except Exception as e:
            logger.warning("Error procesando transacción: %s", e)
            continue

    # 6. Bono de mesa: BONUS sin jugador (cortesía de toda la mesa, ej. pizza).
    #    No entra en ningún jugador (join por player_id), lo exponemos aparte.
    table_bonus = float((await db.execute(
        select(func.sum(models.Transaction.amount)).where(
            models.Transaction.session_id == session.id,
            models.Transaction.type == models.TransactionType.BONUS,
            models.Transaction.player_id.is_(None),
        )
    )).scalar() or 0)

    return {"players": list(players_map.values()), "table_bonus": table_bonus}


@router.get("/current/players-stats")
async def get_current_session_stats(
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """[DEPRECADO en multi-mesa] Devuelve stats de la primera sesion OPEN del club.
    Mantener para compat. Usar GET /sessions/{id}/players-stats."""
    stmt = select(models.Session).where(
        models.Session.club_id == current_club.id,
        models.Session.status == models.SessionStatus.OPEN,
    ).order_by(models.Session.id.asc())
    session = (await db.execute(stmt)).scalars().first()
    if not session:
        raise HTTPException(status_code=404, detail="No hay sesión activa")
    return await _build_players_stats(db, session)


@router.get("/{session_id}/players-stats")
async def get_session_players_stats(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Stats de jugadores y detalle de transacciones para una mesa especifica."""
    stmt = select(models.Session).where(
        models.Session.id == session_id,
        models.Session.club_id == current_club.id,
    )
    session = (await db.execute(stmt)).scalars().first()
    if not session:
        raise HTTPException(status_code=404, detail="Mesa no encontrada")
    return await _build_players_stats(db, session)


# ---------------------------------------------------------
# 4. AUDITORÍA FINANCIERA (Para el botón de auditar)
# ---------------------------------------------------------
@router.get("/{session_id}/audit")
async def audit_session_by_id(
    session_id: int,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club)
):
    """Auditoría de una sesión específica por ID."""
    stmt = select(models.Session).where(
        models.Session.id == session_id,
        models.Session.club_id == current_club.id
    )
    session = (await db.execute(stmt)).scalars().first()

    if not session:
        raise HTTPException(status_code=404, detail="Sesión no encontrada")

    sql = text("""
        SELECT
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) IN ('BUYIN', 'REBUY') THEN amount ELSE 0 END), 0) as total_buyins,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'CASHOUT' THEN amount ELSE 0 END), 0) as total_cashouts,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'SPEND' THEN amount ELSE 0 END), 0) as total_expenses,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'JACKPOT_PAYOUT' THEN amount ELSE 0 END), 0) as total_jackpot_payouts,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'TIP' THEN amount ELSE 0 END), 0) as total_tips,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) LIKE '%BONUS%' THEN amount ELSE 0 END), 0) as total_bonuses
        FROM transactions
        WHERE session_id = :sid
    """)

    result = await db.execute(sql, {"sid": session.id})
    data = result.fetchone()
    expected_cash = data.total_buyins - data.total_cashouts - data.total_expenses - data.total_jackpot_payouts - data.total_tips

    return {
        "total_buyins": data.total_buyins,
        "total_cashouts": data.total_cashouts,
        "total_expenses": data.total_expenses,
        "total_jackpot_payouts": data.total_jackpot_payouts,
        "total_tips": data.total_tips,
        "total_bonuses": data.total_bonuses,
        "expected_cash_in_box": expected_cash,
        "transactions_count": 0
    }

@router.get("/audit/current-session")
async def audit_current_session(
    db: AsyncSession = Depends(get_db), 
    current_club: models.Club = Depends(get_current_club)
):
    # 1. Buscar sesión activa
    stmt = select(models.Session).where(
        models.Session.status == models.SessionStatus.OPEN,
        models.Session.club_id == current_club.id
    )
    session = (await db.execute(stmt)).scalars().first()
    
    if not session:
        return {"expected_cash_in_box": 0}

    # 2. CONSULTA SQL ROBUSTA (Busca 'BONUS' aunque esté en mayúscula/minúscula)
    sql = text("""
        SELECT 
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) IN ('BUYIN', 'REBUY') THEN amount ELSE 0 END), 0) as total_buyins,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'CASHOUT' THEN amount ELSE 0 END), 0) as total_cashouts,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'SPEND' THEN amount ELSE 0 END), 0) as total_expenses,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'JACKPOT_PAYOUT' THEN amount ELSE 0 END), 0) as total_jackpot_payouts,
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) = 'TIP' THEN amount ELSE 0 END), 0) as total_tips,
            
            -- 👇 EL FIX DEL BONO: Usamos LIKE para atrapar cualquier variante
            COALESCE(SUM(CASE WHEN CAST(type AS TEXT) LIKE '%BONUS%' THEN amount ELSE 0 END), 0) as total_bonuses
            
        FROM transactions
        WHERE session_id = :sid
    """)
    
    result = await db.execute(sql, {"sid": session.id})
    data = result.fetchone()

    # 3. 🕵️‍♂️ DEBUG EN TERMINAL (Ahora sí lo verás)
    logger.info("Auditoría sesión %d: buyins=%.0f, bonos=%.0f", session.id, data.total_buyins, data.total_bonuses)

    # 4. CÁLCULO DE CAJA
    expected_cash = (data.total_buyins) - data.total_cashouts - data.total_expenses - data.total_jackpot_payouts - data.total_tips

    return {
        "total_buyins": data.total_buyins,
        "total_cashouts": data.total_cashouts,
        "total_expenses": data.total_expenses,
        "total_jackpot_payouts": data.total_jackpot_payouts,
        "total_tips": data.total_tips,
        "total_bonuses": data.total_bonuses,
        "expected_cash_in_box": expected_cash
    }
# ---------------------------------------------------------
# 4.b PREVIEW DEL CIERRE (rake bruto vs neto, read-only, no cierra nada)
# ---------------------------------------------------------
@router.post("/{session_id}/close-preview")
async def close_preview(
    session_id: int,
    input_data: schemas.SessionCloseRequest,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
):
    """Calcula bruto/gastos/neto ANTES de cerrar, sin mutar nada. Usa la misma
    lógica que el cierre (services.shift_payment) para que el preview cuadre."""
    session = (await db.execute(
        select(models.Session).where(
            models.Session.id == session_id,
            models.Session.club_id == current_club.id,
        )
    )).scalars().first()
    if not session or session.status == models.SessionStatus.CLOSED:
        raise HTTPException(status_code=400, detail="Sesión inválida o cerrada")

    declared = float(input_data.declared_rake_cash or 0)

    # Costo de dealers: réplica read-only del cierre. El turno abierto toma
    # declared - Σ(turnos cerrados) como su rake (igual que el auto-cálculo).
    shifts = (await db.execute(
        select(models.DealerShift).where(
            models.DealerShift.session_id == session.id,
            models.DealerShift.club_id == current_club.id,
        ).order_by(models.DealerShift.start_time)
    )).scalars().all()
    closed_sum = sum((s.declared_rake or 0.0) for s in shifts if s.end_time is not None)
    now = datetime.utcnow()
    dealer_cost = 0.0
    for s in shifts:
        if s.end_time is None:
            rake_for_shift = declared - closed_sum
            elapsed_min = max(0, int((now - s.start_time).total_seconds() // 60))
        else:
            rake_for_shift = s.declared_rake
            elapsed_min = max(0, int((s.end_time - s.start_time).total_seconds() // 60))
        hours = round(elapsed_min / 60.0, 2)
        dealer_cost += services.shift_payment(hours, s.hourly_rate_cop or 0, s.rake_pct or 0, rake_for_shift)
    dealer_cost = round(dealer_cost)

    courtesy = float((await db.execute(
        select(func.sum(models.Transaction.amount)).where(
            models.Transaction.session_id == session_id,
            models.Transaction.type == models.TransactionType.BONUS,
        )
    )).scalar() or 0)

    return {
        "gross_rake": declared,
        "dealer_cost": dealer_cost,
        "courtesy_cost": courtesy,
        "net_rake": declared - dealer_cost - courtesy,
    }


# ---------------------------------------------------------
# 5. CERRAR SESIÓN (Motor de Reglas SaaS + Fallback)
# ---------------------------------------------------------
@router.post("/{session_id}/close")
async def close_session(session_id: int, input_data: schemas.SessionCloseRequest, request: Request, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    """
    Cierra caja, audita y DISTRIBUYE EL DINERO.
    MODO TOTAL: Suma todo (Físico + Digital) al esperado.
    CORRECCIÓN: Calcula el % efectivo de la utilidad para que no salga 0%.
    """
    # 1. Validar Sesión (con lock para evitar cierre simultáneo)
    result = await db.execute(
        select(models.Session)
        .where(
            models.Session.id == session_id,
            models.Session.club_id == current_club.id
        )
        .with_for_update()
    )
    session = result.scalars().first()

    if not session or session.status == models.SessionStatus.CLOSED:
        raise HTTPException(status_code=400, detail="Sesión inválida o cerrada")

    # -----------------------------------------------------------------------
    # 2. CALCULAR AUDITORÍA (TOTAL GLOBAL)
    # -----------------------------------------------------------------------
    async def get_global_sum(tx_type_list):
        stmt = select(func.sum(models.Transaction.amount)).where(
            models.Transaction.session_id == session_id,
            models.Transaction.type.in_(tx_type_list)
        )
        return Decimal(str((await db.execute(stmt)).scalar() or 0))

    total_buyins = await get_global_sum([models.TransactionType.BUYIN, models.TransactionType.REBUY])
    total_cashouts = await get_global_sum([models.TransactionType.CASHOUT])
    total_spends = await get_global_sum([models.TransactionType.SPEND, models.TransactionType.TIP])
    total_jackpot_payouts = await get_global_sum([models.TransactionType.JACKPOT_PAYOUT])

    expected_total = total_buyins - total_cashouts - total_spends - total_jackpot_payouts

    # -----------------------------------------------------------------------
    # 3. VERIFICAR DESCUADRE
    # -----------------------------------------------------------------------
    declared_rake = input_data.declared_rake_cash
    declared_jackpot = input_data.declared_jackpot_cash

    total_declared = declared_rake + declared_jackpot

    difference = total_declared - expected_total
    is_valid = abs(difference) <= 2000

    if not is_valid and not input_data.force_close:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Descuadre detectado",
                "expected": float(expected_total),
                "declared": float(total_declared),
                "difference": float(difference)
            }
        )

    # ---------------------------------------------------
    # 3b. GASTOS DEL CIERRE (dealers + cortesías). Se reparte sobre el rake NETO
    #     (bruto - gastos): los gastos del club se descuentan ANTES de repartir,
    #     así meta y socios salen del neto y las líneas reconcilian al bruto.
    #     Las propinas NO entran (son del dealer, no gasto del club).
    # ---------------------------------------------------
    session.end_time = datetime.utcnow()  # el cierre de turnos lo usa
    from .dealers import close_dealer_shifts_and_build_report
    dealers_info = await close_dealer_shifts_and_build_report(db, session, float(declared_rake))
    dealer_cost = Decimal(str(dealers_info.get("total_dealers_payment", 0) or 0))
    courtesy_cost = await get_global_sum([models.TransactionType.BONUS])
    expenses_total = dealer_cost + courtesy_cost
    net_rake = declared_rake - expenses_total
    distributable = max(Decimal(0), net_rake)  # no se reparte en negativo

    # ---------------------------------------------------
    # 4. ALGORITMO DE DISTRIBUCIÓN (sobre el rake NETO)
    # ---------------------------------------------------
    final_debt_payment = Decimal(0)
    final_partner_profit = Decimal(0)

    cash_remaining = distributable
    calculation_base = distributable

    # Los torneos SI cuentan para la meta: el rake de torneos del mes cubre las
    # obligaciones fijas antes que el cash de hoy. Se consume en orden de prioridad
    # entre las reglas de meta para no doble-contarlo. Es el mismo numero que muestra
    # el dashboard (services.tournament_rake_in_range = fuente unica de verdad).
    _month_start = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    tourney_credit = Decimal(str(await services.tournament_rake_in_range(
        db, current_club.id, _month_start, datetime.utcnow()
    )))

    stmt_rules = (
        select(models.DistributionRule)
        .where(
            models.DistributionRule.club_id == current_club.id,
            models.DistributionRule.active == True
        )
        .order_by(models.DistributionRule.priority.asc())
    )
    rules = (await db.execute(stmt_rules)).scalars().all()

    # El formato (0-100 o fracción) se decide con todas las reglas de socios juntas.
    partner_rules = [r for r in rules if r.rule_type == models.RuleType.PERCENTAGE]
    partner_pct = dict(zip((r.id for r in partner_rules),
                           services.partner_percents([r.value for r in partner_rules])))

    if rules:
        for rule in rules:
            if cash_remaining <= 0: break

            amount_to_pay = Decimal(0)

            # --- LÓGICA DE META/DEUDA (FIXED y QUOTA) ---
            # Las dos son la meta del mes: el asistente inicial la guarda como FIXED;
            # el registro y la pantalla de reglas, como QUOTA.
            if rule.rule_type in (models.RuleType.FIXED, models.RuleType.MONTHLY_QUOTA):
                # Excluimos las líneas de gasto reservadas: aunque un club nombre
                # una regla igual, nunca cuentan como abono a la meta.
                paid_stmt = select(func.sum(models.FinancialDistribution.amount)).join(models.Session).where(
                    models.Session.club_id == current_club.id,
                    models.FinancialDistribution.name == rule.name,
                    models.FinancialDistribution.name.notin_(_EXPENSE_LINE_NAMES),
                    models.Session.end_time >= _month_start,
                    models.Session.status == models.SessionStatus.CLOSED
                )
                total_paid_already = Decimal(str((await db.execute(paid_stmt)).scalar() or 0))

                remaining_gap = max(Decimal(0), Decimal(str(rule.value)) - total_paid_already)

                # El rake de torneos del mes cubre el gap antes que el cash de hoy.
                # No reduce calculation_base (la base del % de socios) porque no es
                # cash que entra en este cierre.
                covered_by_tourney = min(tourney_credit, remaining_gap)
                tourney_credit -= covered_by_tourney
                remaining_gap -= covered_by_tourney

                amount_to_pay = min(remaining_gap, cash_remaining)

                calculation_base -= amount_to_pay
                final_debt_payment += amount_to_pay

            # --- LÓGICA DE REGLA PORCENTUAL (SOCIOS) ---
            elif rule.rule_type == models.RuleType.PERCENTAGE:
                percentage = Decimal(str(partner_pct[rule.id])) / Decimal(100)
                amount_to_pay = min(calculation_base * percentage, cash_remaining)
                final_partner_profit += amount_to_pay

            # Registrar la distribución si hubo monto
            if amount_to_pay > 0:
                db.add(models.FinancialDistribution(
                    session_id=session.id,
                    name=rule.name,
                    amount=float(amount_to_pay),
                    percentage_applied=rule.value if rule.rule_type == models.RuleType.PERCENTAGE else 0.0
                ))
                cash_remaining -= amount_to_pay

        # 4b. REMANENTE FINAL: lo que sobra del neto va a utilidad de socios
        if cash_remaining > 0:
            final_partner_profit += cash_remaining
            db.add(models.FinancialDistribution(
                session_id=session.id,
                name="Utilidad Socios (Sobrante)",
                amount=float(cash_remaining),
                percentage_applied=0.0
            ))

    else:
        # C. FALLBACK (Sin reglas)
        MONTHLY_TARGET = Decimal(400000)

        current_month = datetime.utcnow().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        stmt_paid = select(func.sum(models.Session.debt_payment)).where(
            models.Session.club_id == current_club.id,
            models.Session.status == models.SessionStatus.CLOSED,
            models.Session.end_time >= current_month
        )
        paid_so_far = Decimal(str((await db.execute(stmt_paid)).scalar() or 0))
        # Los torneos tambien cuentan para la meta en el fallback sin reglas.
        paid_so_far += tourney_credit
        remaining_debt = max(Decimal(0), MONTHLY_TARGET - paid_so_far)

        # El reparto corre sobre el rake NETO (distributable).
        if distributable >= remaining_debt:
            final_debt_payment = remaining_debt
            final_partner_profit = distributable - remaining_debt
        else:
            final_debt_payment = distributable
            final_partner_profit = Decimal(0)

        # REGISTROS EXPLÍCITOS CON % CALCULADO
        if final_debt_payment > 0:
            effective_pct_debt = (final_debt_payment / distributable) if distributable > 0 else Decimal(0)

            db.add(models.FinancialDistribution(
                session_id=session.id,
                name="Caja (Gastos Fijos)",
                amount=float(final_debt_payment),
                percentage_applied=float(effective_pct_debt)
            ))

        if final_partner_profit > 0:
            effective_pct_profit = (final_partner_profit / distributable) if distributable > 0 else Decimal(0)

            db.add(models.FinancialDistribution(
                session_id=session.id,
                name="Utilidad Socios",
                amount=float(final_partner_profit),
                percentage_applied=float(effective_pct_profit)
            ))

    # Líneas de gasto (transparencia): bruto = meta + socios(neto) + gastos.
    if dealer_cost > 0:
        db.add(models.FinancialDistribution(
            session_id=session.id, name="Salario Dealers",
            amount=float(dealer_cost), percentage_applied=0.0))
    if courtesy_cost > 0:
        db.add(models.FinancialDistribution(
            session_id=session.id, name="Cortesías",
            amount=float(courtesy_cost), percentage_applied=0.0))

    # ---------------------------------------------------
    # 5. GUARDAR (gastos y utilidad neta ya calculados arriba)
    # ---------------------------------------------------
    session.status = models.SessionStatus.CLOSED
    session.declared_rake_cash = float(declared_rake)
    session.declared_jackpot_cash = float(declared_jackpot)

    session.debt_payment = float(final_debt_payment)
    session.partner_profit = float(final_partner_profit)
    session.dealer_cost = float(dealer_cost)
    session.courtesy_cost = float(courtesy_cost)
    session.net_rake = float(net_rake)

    await log_action(
        db, request=request, club=current_club,
        action=AuditAction.SESSION_CLOSE,
        entity_type="Session", entity_id=session.id,
        meta={
            "declared_rake_cash": float(declared_rake),
            "declared_jackpot_cash": float(declared_jackpot),
            "debt_payment": float(final_debt_payment),
            "partner_profit": float(final_partner_profit),
            "dealer_cost": float(dealer_cost),
            "courtesy_cost": float(courtesy_cost),
            "net_rake": float(net_rake),
        },
    )
    await db.commit()

    dist_result = await db.execute(
        select(models.FinancialDistribution).where(models.FinancialDistribution.session_id == session.id)
    )

    distributions = dist_result.scalars().all()

    return {
        "status": "CLOSED",
        "declared_rake_cash": float(declared_rake),
        "declared_jackpot_cash": float(declared_jackpot),
        # Rake bruto vs neto (gastos del cierre)
        "gross_rake": float(declared_rake),
        "dealer_cost": float(dealer_cost),
        "courtesy_cost": float(courtesy_cost),
        "net_rake": float(net_rake),
        "debt_payment": float(final_debt_payment),
        "partner_profit": float(final_partner_profit),
        # 2. Enviamos la lista detallada
        "distributions": [
            {
                "name": d.name,
                "amount": d.amount,
                "percentage_applied": d.percentage_applied
            } for d in distributions
        ],
        # 3. Informe de dealers (vacío si la mesa no usó dealers)
        **dealers_info,
    }
# ---------------------------------------------------------
# 6. DETALLES DE SESIÓN (HISTORIAL)
# ---------------------------------------------------------
@router.get("/{session_id}/details")
async def get_session_details(session_id: int, db: AsyncSession = Depends(get_db), current_club: models.Club = Depends(get_current_club)):
    """
    Reporte final de una sesión específica (Jugadores + Distribución).
    Usado por el historial para ver qué pasó ese día.
    """
    # 1. Validar sesión y propiedad del club
    result = await db.execute(
        select(models.Session).where(
            models.Session.id == session_id,
            models.Session.club_id == current_club.id
        )
    )
    session = result.scalars().first()
    if not session:
        raise HTTPException(status_code=404, detail="Sesión no encontrada")

    # 2. Resumen de Jugadores (Aggregation Query)
    # Recuperamos cuánto compró, sacó y gastó cada jugador en ESA sesión
    stmt = (
        select(
            models.Player.name,
            func.sum(case((models.Transaction.type.in_([models.TransactionType.BUYIN, models.TransactionType.REBUY]), models.Transaction.amount), else_=0)).label("total_buyin"),
            func.sum(case((models.Transaction.type == models.TransactionType.CASHOUT, models.Transaction.amount), else_=0)).label("total_cashout"),
            func.sum(case((models.Transaction.type.in_([models.TransactionType.SPEND, models.TransactionType.TIP]), models.Transaction.amount), else_=0)).label("total_spend"),
            func.sum(case((models.Transaction.type == models.TransactionType.JACKPOT_PAYOUT, models.Transaction.amount), else_=0)).label("total_jackpot"),
            # Solo bonos individuales: el bono de mesa (bonus-all) tiene
            # player_id NULL y el JOIN lo excluye — no toca saldos de jugador.
            func.sum(case((models.Transaction.type == models.TransactionType.BONUS, models.Transaction.amount), else_=0)).label("total_bonus"),
        )
        .join(models.Transaction, models.Transaction.player_id == models.Player.id)
        .where(models.Transaction.session_id == session_id)
        .group_by(models.Player.id, models.Player.name)
    )
    players_data = (await db.execute(stmt)).all()

    players_list = []
    for row in players_data:
        # Balance final del jugador — misma fórmula que la mesa en vivo
        # (active-summary): el bono individual es plata que se le da al jugador.
        balance = (row.total_cashout + row.total_jackpot + row.total_bonus) - row.total_buyin - row.total_spend

        players_list.append({
            "name": row.name,
            "buyin": row.total_buyin,
            "cashout": row.total_cashout,
            "spend": row.total_spend,
            "jackpot": row.total_jackpot,
            "bonus": row.total_bonus,
            "balance": balance
        })

    # 3. Distribución (¿A dónde se fue el dinero?)
    dist_query = select(models.FinancialDistribution).where(models.FinancialDistribution.session_id == session_id)
    dist_results = (await db.execute(dist_query)).scalars().all()
    
    distribution_list = [
        {"name": d.name, "amount": d.amount, "percent": d.percentage_applied} 
        for d in dist_results
    ]

    # 4. Turnos de dealers (vacío si la sesión no los usó)
    dealers_q = (
        select(models.DealerShift, models.Dealer.name)
        .join(models.Dealer, models.Dealer.id == models.DealerShift.dealer_id)
        .where(
            models.DealerShift.session_id == session_id,
            models.DealerShift.club_id == current_club.id,
        )
        .order_by(models.DealerShift.start_time)
    )
    from .dealers import _shift_to_dict
    dealers_list = [_shift_to_dict(s, n) for s, n in (await db.execute(dealers_q)).all()]

    return {
        "players": players_list,
        "distribution": distribution_list,
        "dealers": dealers_list
    }


@router.delete("/{session_id}")
async def delete_session(
    session_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_club: models.Club = Depends(get_current_club),
    _: models.User = Depends(require_role([models.UserRole.OWNER])),
):
    # A. Buscar la sesión
    result = await db.execute(select(models.Session).where(models.Session.id == session_id))
    session = result.scalars().first()

    if not session:
        raise HTTPException(status_code=404, detail="Sesión no encontrada")

    # B. Verificar seguridad (que sea del club correcto)
    if session.club_id != current_club.id:
        raise HTTPException(status_code=403, detail="No tienes permiso para eliminar esta sesión")

    try:
        # Contar transacciones para snapshot de auditoria
        tx_count = (await db.execute(
            select(func.count(models.Transaction.id)).where(models.Transaction.session_id == session_id)
        )).scalar() or 0

        # C. Eliminar primero TODO lo que referencia a la sesión (FKs sin cascade):
        # transacciones, turnos de dealer, alertas del dealer y las líneas de
        # distribución del cierre (si la sesión se cerró). Si falta alguna, el
        # DELETE de la sesión viola la FK → 500 (bug: alertas, 2026-07-01).
        await db.execute(delete(models.Transaction).where(models.Transaction.session_id == session_id))
        await db.execute(delete(models.DealerShift).where(models.DealerShift.session_id == session_id))
        await db.execute(delete(models.DealerAlert).where(models.DealerAlert.session_id == session_id))
        await db.execute(delete(models.FinancialDistribution).where(models.FinancialDistribution.session_id == session_id))

        # D. Eliminar la sesión
        await db.execute(delete(models.Session).where(models.Session.id == session_id))
        await log_action(
            db, request=request, club=current_club,
            action=AuditAction.SESSION_DELETE,
            entity_type="Session", entity_id=session_id,
            # Snapshot financiero: al borrar una sesión CERRADA se evaporan estos
            # números; quedan acá para poder reconstruir el efecto de la eliminación.
            meta={
                "status": str(session.status),
                "transactions_deleted": tx_count,
                "declared_rake_cash": session.declared_rake_cash,
                "net_rake": session.net_rake,
                "debt_payment": session.debt_payment,
                "partner_profit": session.partner_profit,
                "dealer_cost": session.dealer_cost,
                "courtesy_cost": session.courtesy_cost,
            },
        )
        await db.commit()

        return {"message": "Sesión eliminada correctamente"}

    except Exception as e:
        await db.rollback()
        logger.error("Error borrando sesión %d: %s", session_id, e)
        raise HTTPException(status_code=500, detail="Error interno al eliminar la sesión")

