# app/models.py
from sqlalchemy import Column, Integer, BigInteger, String, Float, DateTime, Date, ForeignKey, Boolean, Enum as SqEnum, JSON, Index, text
from sqlalchemy.orm import relationship
from datetime import datetime
import enum
from .database import Base

# --- ENUMS (Opciones fijas) ---
class TransactionType(str, enum.Enum):
    BUYIN = "buyin"
    CASHOUT = "cashout"
    SPEND = "spend"
    REBUY = "rebuy"
    TIP = "tip"
    JACKPOT_PAYOUT = "jackpot-payout"
    BONUS = "BONUS"
    BUST = "BUST"
    TOURNAMENT_ENTRY = "TOURNAMENT_ENTRY"
    TOURNAMENT_TIP = "TOURNAMENT_TIP"
    TOURNAMENT_REBUY = "TOURNAMENT_REBUY"
    TOURNAMENT_ADDON = "TOURNAMENT_ADDON"

class SessionStatus(str, enum.Enum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"

class UserRole(str, enum.Enum):
    SUPERADMIN = "superadmin"  # Yo (Dueno del SaaS, no se asigna desde UI)
    OWNER = "owner"            # Dueno del Club: gestiona usuarios, suscripcion, todo
    MANAGER = "manager"        # Encargado: operacion + finanzas, no gestiona usuarios
    CASHIER = "cashier"        # Cajero: solo operacion de mesa, no ve reportes globales
    DEALER = "dealer"          # Dealer: solo su mesa (turno abierto) + su portal (pago/historial)
    PLAYER = "player"          # Jugador (cliente del club): solo su panel de stats (/player)

class RuleType(str, enum.Enum):
    FIXED = "FIXED"           # Ej: Alquiler diario
    MONTHLY_QUOTA = "QUOTA"   # Ej: Deuda mensual
    PERCENTAGE = "PERCENTAGE" # Ej: Socio %

# --- MODELOS SAAS (Tablas) ---

class Club(Base):
    """
    Representa a tu CLIENTE (El Club de Poker).
    """
    __tablename__ = "clubs"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    code = Column(String, unique=True, index=True) 
    
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    
    is_active = Column(Boolean, default=True)
    plan_type = Column(String, default="BASIC")
    # Internacionalización del club (defaults = Colombia; Mambo no nota nada).
    # timezone: IANA ("America/Bogota"); currency: ISO 4217 ("COP");
    # locale: BCP-47 para formatear números/fechas ("es-CO").
    timezone = Column(String, nullable=False, default="America/Bogota", server_default=text("'America/Bogota'"))
    currency = Column(String, nullable=False, default="COP", server_default=text("'COP'"))
    locale = Column(String, nullable=False, default="es-CO", server_default=text("'es-CO'"))
    jackpot_adjustment = Column(Float, default=0.0)
    # Mostrar el jackpot a los jugadores (link público /c/{token} + panel).
    # Default TRUE: el jackpot es el gancho del club, los jugadores lo piden;
    # el club que no quiera exponerlo lo apaga en Config → Link público.
    show_jackpot = Column(Boolean, default=True, server_default=text("true"), nullable=False)
    email_verified = Column(Boolean, default=False)
    setup_completed = Column(Boolean, default=False)
    subscription_active = Column(Boolean, default=False)
    subscription_trial_end = Column(DateTime, nullable=True)
    email_verification_token = Column(String, nullable=True)
    password_reset_token = Column(String, nullable=True)
    password_reset_expires = Column(DateTime, nullable=True)
    rankings_reset_at = Column(DateTime, nullable=True)
    terms_accepted_at = Column(DateTime, nullable=True)
    # Wompi: tarjeta tokenizada del cliente para cobro recurrente
    wompi_payment_source_id = Column(Integer, nullable=True)
    wompi_customer_email = Column(String, nullable=True)
    wompi_card_brand = Column(String, nullable=True)   # VISA, MC, AMEX
    wompi_card_last4 = Column(String, nullable=True)
    subscription_period_end = Column(DateTime, nullable=True)  # cuando expira el periodo actual
    # Precio personalizado para grandfathered customers; si null usa el default global
    subscription_price_cop = Column(Integer, nullable=True)
    # Capa pública: token imposible de adivinar para el link público del club
    # (rakeflow.site/c/{public_token}) y mensaje "Hoy se rompe".
    public_token = Column(String, unique=True, index=True, nullable=True)
    public_announcement = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relaciones
    users = relationship("User", back_populates="club")
    players = relationship("Player", back_populates="club")
    sessions = relationship("Session", back_populates="club")
    rules = relationship("DistributionRule", back_populates="club") # Agregado
    tournaments = relationship("Tournament", back_populates="club")

class User(Base):
    """
    Usuarios que pueden entrar al sistema (Login).
    Cada User pertenece a un Club. El Club es el cliente SaaS;
    el User es la persona fisica que opera (dueno, encargado, cajero).
    """
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    # email opcional: los dealers entran por teléfono (sin email). El índice único
    # permite múltiples NULL en Postgres.
    email = Column(String, unique=True, index=True, nullable=True)
    # Teléfono = login de jugadores y dealers. YA NO es único global: una persona
    # puede tener cuenta de jugador Y de dealer, o jugar en varios clubes. La
    # unicidad es (phone, club_id, role) — índice parcial uq_users_phone_club_role
    # (migración ii6e7f8a9b0c). OJO: el teléfono NO prueba identidad (el OTP se lo
    # damos al club que invita); lo que agrupa las cuentas de una persona es su
    # CLAVE (ver app/accounts.py).
    phone = Column(String, index=True, nullable=True)
    phone_verified = Column(Boolean, default=False)
    # Intentos de activación fallidos: lockout anti-fuerza-bruta del OTP por teléfono.
    invitation_attempts = Column(Integer, default=0)
    name = Column(String, nullable=True)
    hashed_password = Column(String, nullable=True)  # null hasta aceptar invitacion
    role = Column(SqEnum(UserRole), default=UserRole.CASHIER, nullable=False)
    is_active = Column(Boolean, default=True)

    # Invitacion
    invitation_token = Column(String, nullable=True, index=True)
    invitation_expires_at = Column(DateTime, nullable=True)
    invitation_sent_at = Column(DateTime, nullable=True)
    invited_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    # Canal de la invitación PENDIENTE: 'twilio' = RakeFlow mandó el código por
    # Twilio Verify (número queda probado al activar); 'manual'/NULL = código
    # local + wa.me (plan B, y todo lo previo a esta feature). Ver phone_verify.
    verification_channel = Column(String, nullable=True)

    last_login_at = Column(DateTime, nullable=True)
    # Última apertura del panel (rol PLAYER). Se actualiza con throttle diario en
    # GET /player/my-profile: throttle del evento PANEL_OPEN + "último visto" para
    # medir retención / segmentar inactivos (PR8). NULL = nunca abrió el panel.
    last_seen_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    # Username legacy (se mantiene por compat con datos viejos, no se usa)
    username = Column(String, unique=True, index=True, nullable=True)

    club = relationship("Club", back_populates="users")


class Player(Base):
    """
    Jugadores vinculados a un Club específico.
    """
    __tablename__ = "players"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    name = Column(String, index=True)
    phone = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Vínculo 1:1 con una cuenta de usuario (rol PLAYER). NULL = jugador sin
    # cuenta (la mayoría). Único parcial garantizado por la migración. Si algún
    # día se fusionan jugadores, mover user_id al sobreviviente.
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, unique=True, index=True)
    # Corte del histórico del panel del jugador: NULL = histórico completo
    # desbloqueado (pagó en caja / club nuevo); con fecha = sus stats corren
    # desde ahí. Se setea a now() al activar la cuenta.
    stats_since = Column(DateTime, nullable=True)
    # Experimento de reactivación (PR9): grupo ESTABLE 'treatment'/'control'
    # (NULL = todavía no calificó como inactivo). Se asigna la 1ª vez que el
    # jugador entra al pool de inactivos y NO se re-balancea (cambiarlo
    # invalidaría el experimento). qualified_at = esa 1ª calificación = baseline
    # para medir el retorno post-mensaje contra el grupo de control.
    reengagement_group = Column(String, nullable=True)
    reengagement_qualified_at = Column(DateTime, nullable=True)
    # Marca que la cuenta de panel de esta ficha nació de un auto-registro por QR
    # (self-service), no de una invitación del staff. NULL = flujo normal.
    self_registered_at = Column(DateTime, nullable=True)

    # Relaciones
    club = relationship("Club", back_populates="players")
    transactions = relationship("Transaction", back_populates="player")
    user = relationship("User")


class Dealer(Base):
    """
    Dealers del club. Cobran por hora dealeada + % del rake de su turno.
    Soft delete via is_active (los turnos históricos los referencian).
    """
    __tablename__ = "dealers"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    name = Column(String, nullable=False, index=True)
    phone = Column(String, nullable=True)
    hourly_rate_cop = Column(Float, default=0.0, nullable=False)  # tarifa por hora dealeada (cash)
    rake_pct = Column(Float, default=0.0, nullable=False)         # % del rake del turno (0-100, cash)
    # Tarifa por hora en TORNEO (distinta a la de cash; sin %rake). Fase 1b.
    tournament_hourly_rate_cop = Column(Float, default=0.0, nullable=False)
    is_active = Column(Boolean, default=True)
    # Cuándo se desactivó (para la purga automática a 60 días). NULL si está activo.
    deactivated_at = Column(DateTime, nullable=True)
    # Vínculo 1:1 con una cuenta de usuario (rol DEALER). NULL = dealer sin cuenta
    # (usa el link público anónimo). Único parcial garantizado por la migración.
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    club = relationship("Club")
    user = relationship("User")
    shifts = relationship("DealerShift", back_populates="dealer")


class DealerShift(Base):
    """
    Turno de un dealer en una mesa cash. end_time NULL => turno abierto.
    declared_rake: rake contado por el cajero al terminar el turno (el último
    turno de la sesión se auto-calcula al cierre como total - suma de previos).
    Las tarifas se copian del Dealer al INICIAR (snapshot): editar al dealer
    no cambia el valor de turnos históricos.
    """
    __tablename__ = "dealer_shifts"

    id = Column(Integer, primary_key=True, index=True)
    # club_id redundante a propósito: tenant isolation sin join
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    session_id = Column(Integer, ForeignKey("sessions.id"), nullable=False, index=True)
    dealer_id = Column(Integer, ForeignKey("dealers.id"), nullable=False, index=True)

    start_time = Column(DateTime, default=datetime.utcnow, nullable=False)
    end_time = Column(DateTime, nullable=True)
    declared_rake = Column(Float, nullable=True)

    # Snapshot de tarifas al momento de iniciar el turno
    hourly_rate_cop = Column(Float, nullable=False, default=0.0)
    rake_pct = Column(Float, nullable=False, default=0.0)

    dealer = relationship("Dealer", back_populates="shifts")
    session = relationship("Session")


class PartnerPayout(Base):
    """
    Ledger del reparto a SOCIOS/fondos: registro de que la plata de la
    distribución YA se entregó (espejo de DealerPayout). NO mueve la caja —
    la utilidad ya se reconoció en el cierre; esto es solo "quién recibió qué
    y cuándo", para que el pago a socios no viva en un cuaderno.
    pendiente del periodo = total distribuido (weekly-distribution) − Σ payouts
    del mismo beneficiario en ese periodo.
    """
    __tablename__ = "partner_payouts"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    # Snapshot del nombre (la regla puede renombrarse/borrarse; el ledger no).
    beneficiary_name = Column(String, nullable=False)
    rule_id = Column(Integer, ForeignKey("distribution_rules.id"), nullable=True)
    period_start = Column(Date, nullable=False, index=True)
    period_end = Column(Date, nullable=False)
    amount = Column(Integer, nullable=False)
    method = Column(String, default="cash")  # cash | transfer
    note = Column(String, nullable=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class DealerPayout(Base):
    """
    Liquidación: registro de un pago físico a un dealer (ledger de caja).
    NO genera gasto financiero (el costo del dealer ya se reconoce en el cierre
    de la sesión vía net_rake). Sirve para llevar pendiente vs pagado.
    pendiente = devengado (turnos cerrados) - Σ payouts.
    """
    __tablename__ = "dealer_payouts"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    dealer_id = Column(Integer, ForeignKey("dealers.id"), nullable=False, index=True)
    # Mesa donde se le pagó (control por-mesa en la mesa activa). NULL = pago
    # general por rango (liquidación de Reportes). No cambia la contabilidad:
    # el costo del dealer ya se reconoció en el cierre; esto es solo ledger.
    session_id = Column(Integer, ForeignKey("sessions.id"), nullable=True, index=True)

    amount = Column(Float, nullable=False, default=0.0)
    method = Column(String, nullable=True)   # 'cash' | 'transfer' | ...
    note = Column(String, nullable=True)
    period_start = Column(DateTime, nullable=True)  # rango que cubre el pago (informativo)
    period_end = Column(DateTime, nullable=True)
    paid_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    paid_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    dealer = relationship("Dealer")


class Session(Base):
    """
    Una mesa o sesión de juego.
    """
    __tablename__ = "sessions"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    name = Column(String, nullable=True)  # "Mesa VIP", "Mesa 1"... null => "Mesa #ID"
    # Token del link público del dealer (rakeflow.site/mesa/{public_token}/dealer)
    public_token = Column(String, unique=True, index=True, nullable=True)
    # Capacidad de asientos de la mesa (para mostrar cupos disponibles en el link público)
    max_players = Column(Integer, default=9)

    start_time = Column(DateTime, default=datetime.utcnow)
    end_time = Column(DateTime, nullable=True)
    status = Column(SqEnum(SessionStatus), default=SessionStatus.OPEN)
    
    # Contadores financieros
    rake_total = Column(Float, default=0.0)
    
    # Cierre de Caja (Inputs)
    declared_rake_cash = Column(Float, default=0.0)    
    declared_jackpot_cash = Column(Float, default=0.0) 
    
    # Resultados del Cierre (Calculados por el Backend) 👇 CRÍTICO
    debt_payment = Column(Float, default=0.0)    # Cuánto se pagó a deuda
    partner_profit = Column(Float, default=0.0)  # Cuánto ganaron los socios (ya neto de gastos)

    # Gastos del cierre y rake neto (monitoreo bruto vs neto)
    dealer_cost = Column(Float, default=0.0)     # Salario de dealers (horas + % rake)
    courtesy_cost = Column(Float, default=0.0)   # Cortesías = Σ BONUS de la sesión
    net_rake = Column(Float, default=0.0)        # declared_rake_cash - dealer_cost - courtesy_cost

    notes = Column(String, nullable=True)

    # Relaciones
    club = relationship("Club", back_populates="sessions")
    transactions = relationship("Transaction", back_populates="session")
    distributions = relationship("FinancialDistribution", back_populates="session") # Agregado


class DealerAlert(Base):
    """
    Alerta que el dealer envía al staff desde el link público de la mesa
    (necesito fichas / mesero / director / urgencia). El staff la recibe por
    polling y la marca resuelta. No es realtime: polling REST.
    """
    __tablename__ = "dealer_alerts"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    # Origen de la alerta: mesa CASH (session_id) o mesa de TORNEO
    # (tournament_table_id). Exactamente uno de los dos está seteado.
    session_id = Column(Integer, ForeignKey("sessions.id"), nullable=True, index=True)
    tournament_table_id = Column(Integer, ForeignKey("tournament_tables.id"), nullable=True, index=True)

    alert_type = Column(String, nullable=False)   # CHIPS | WAITER | MANAGER | URGENT
    message = Column(String, nullable=True)
    dealer_name = Column(String, nullable=True)    # nombre del turno abierto al alertar
    status = Column(String, nullable=False, default="PENDING", index=True)  # PENDING | RESOLVED
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    resolved_at = Column(DateTime, nullable=True)
    resolved_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)

    # Una sola alerta PENDING por (mesa, tipo): backstop anti-flood (cash y
    # torneo por separado; los NULL no colisionan en índices únicos de PG).
    # Declarado también acá para que metadata.create_all lo replique en DBs nuevas.
    __table_args__ = (
        Index(
            "uq_dealer_alerts_pending", "session_id", "alert_type",
            unique=True, postgresql_where=text("status = 'PENDING'"),
        ),
        Index(
            "uq_dealer_alerts_pending_ttable", "tournament_table_id", "alert_type",
            unique=True, postgresql_where=text("status = 'PENDING' AND tournament_table_id IS NOT NULL"),
        ),
    )

    session = relationship("Session")
    tournament_table = relationship("TournamentTable")


class Transaction(Base):
    """
    Movimientos de dinero.
    """
    __tablename__ = "transactions"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey("sessions.id"), nullable=True, index=True)

    tournament_id = Column(Integer, ForeignKey("tournaments.id"), nullable=True, index=True)
    # 👇 Se cambia a nullable=True para permitir propinas anónimas
    player_id = Column(Integer, ForeignKey("players.id"), nullable=True, index=True)
    # Dealer destinatario (solo TIPs por ahora): a quién le dieron la propina
    dealer_id = Column(Integer, ForeignKey("dealers.id"), nullable=True, index=True)

    type = Column(SqEnum(TransactionType))
    amount = Column(Float, nullable=False)
    method = Column(String, default="CASH")
    is_paid = Column(Boolean, default=False)  # false = jugador debe (estado inicial)

    timestamp = Column(DateTime, default=datetime.utcnow)
    description = Column(String, nullable=True)

    # Relaciones
    session = relationship("Session", back_populates="transactions")
    tournament = relationship("Tournament", foreign_keys=[tournament_id])
    player = relationship("Player", back_populates="transactions")


class DistributionRule(Base):
    """
    Reglas de negocio SaaS (Cómo se reparte el dinero).
    """
    __tablename__ = "distribution_rules"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    name = Column(String)
    rule_type = Column(SqEnum(RuleType), default=RuleType.PERCENTAGE)
    value = Column(Float, nullable=False) 
    priority = Column(Integer, default=10) 
    active = Column(Boolean, default=True)

    club = relationship("Club", back_populates="rules")

# ---------------------------------------------------------
# RESULTADOS FINANCIEROS
# ---------------------------------------------------------
class FinancialDistribution(Base):
    __tablename__ = "financial_distributions"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(Integer, ForeignKey("sessions.id"), index=True)

    name = Column(String)
    amount = Column(Float)
    percentage_applied = Column(Float, default=0.0) 
    
    session = relationship("Session", back_populates="distributions")

# ---------------------------------------------------------
# TORNEOS
# ---------------------------------------------------------
class Tournament(Base):
    __tablename__ = "tournaments"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), index=True)

    name = Column(String, nullable=False)
    start_time = Column(DateTime, default=datetime.utcnow)
    end_time = Column(DateTime, nullable=True)
    scheduled_start = Column(DateTime, nullable=True)  # programado para esta fecha (status SCHEDULED)
    
    # --- ESTRUCTURA DE COSTOS ---
    buyin_amount = Column(Integer, default=0)    # Costo base de entrada (Va al Pozo Bruto)
    rake_percentage = Column(Integer, default=10) # % que la casa quita del Pozo Bruto al final
    rebuy_price = Column(Integer, default=0)          # Rebuy Sencillo
    double_rebuy_price = Column(Integer, default=0)
    addon_price = Column(Integer, default=0)          # Add-on Sencillo
    double_addon_price = Column(Integer, default=0)
    # EXTRAS (Pagos Adicionales Fijos)
    dealer_tip_amount = Column(Integer, default=0) # Ej: 10.000 (Va a Dealers, no al pozo)
    bounty_amount = Column(Integer, default=0)     # Ej: 20.000 (Va directo al jugador que elimina)
    
    # Estado
    status = Column(String, default="REGISTERING")

    # --- RELOJ / NIVELES (T3) ---
    # blind_structure: lista de niveles [{level, small_blind, big_blind, ante,
    #   duration_min, is_break}]. El reloj es server-authoritative (igual que el
    #   elapsed del dealer): el cliente solo tickea local y resincroniza al pollear.
    blind_structure = Column(JSON, default=list)        # niveles de blinds
    starting_stack = Column(Integer, default=0)         # fichas iniciales (informativo, se muestra en TV)
    rebuy_until_level = Column(Integer, nullable=True)  # rebuys disponibles hasta este nivel (NULL = sin límite)
    addon_until_level = Column(Integer, nullable=True)  # add-ons disponibles hasta este nivel (NULL = sin límite)
    # Fichas (no plata) que suma cada jugada al stack, para el stack promedio.
    rebuy_chips = Column(Integer, default=0)
    double_rebuy_chips = Column(Integer, default=0)
    addon_chips = Column(Integer, default=0)
    double_addon_chips = Column(Integer, default=0)
    tip_chips = Column(Integer, default=0)
    current_level = Column(Integer, default=1)          # nivel activo (1-based en la estructura)
    clock_status = Column(String, default="STOPPED")    # STOPPED | RUNNING | PAUSED
    level_started_at = Column(DateTime, nullable=True)  # cuándo arrancó el reloj del nivel actual
    clock_elapsed_seconds = Column(Integer, default=0)  # segundos acumulados antes de la última pausa
    # Token del link público de la vista TV (rakeflow.site/torneo/{public_token}/tv)
    public_token = Column(String, unique=True, index=True, nullable=True)
    # Cupo de inscritos (pre-inscripción pública). NULL = sin límite. Ocupan cupo
    # los inscritos al torneo + las pre-inscripciones pendientes; el resto queda
    # en lista de espera (ver app/tournament_prereg.py).
    max_entries = Column(Integer, nullable=True)

    # Relaciones
    club = relationship("Club", back_populates="tournaments")
    # order_by: orden ESTABLE de inscripción — sin él, el orden era arbitrario y
    # cambiaba con cada UPDATE (rebuy/eliminar), haciendo "bailar" la tabla en la UI.
    players = relationship("TournamentPlayer", back_populates="tournament", cascade="all, delete-orphan", lazy="selectin", order_by="TournamentPlayer.id")

    payout_structure = Column(JSON, default=[])


class BlindTemplate(Base):
    """Plantilla de estructura de blinds reutilizable, guardada por club (PR3).
    Los presets fijos (Estándar/Turbo/Deep/Hyper) NO viven acá: son constantes en
    app/blind_presets.py. Esta tabla guarda solo las plantillas propias del club.
    No toca plata: blind_structure son fichas/ciegas, starting_stack son fichas."""
    __tablename__ = "blind_templates"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    name = Column(String, nullable=False)
    blind_structure = Column(JSON, default=list)   # [{level, small_blind, big_blind, ante, duration_min, is_break}]
    starting_stack = Column(Integer, default=0)    # fichas iniciales sugeridas por la plantilla

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SubscriptionPayment(Base):
    """Libro de pagos de suscripción: UNA fila por referencia de Wompi.

    Es la fuente de idempotencia de la plata de suscripciones. Todo camino que
    extiende el plan (confirm, webhook, subscribe, cron) pasa por
    subscription_ledger.apply_approved(): una referencia o transacción que ya
    quedó APPROVED no vuelve a sumar días. El cron reserva la fila (PENDING)
    ANTES de cobrar, así dos corridas no cobran el mismo periodo."""
    __tablename__ = "subscription_payments"

    id = Column(Integer, primary_key=True)
    club_id = Column(Integer, ForeignKey("clubs.id", ondelete="CASCADE"), nullable=False, index=True)
    reference = Column(String, nullable=False, unique=True)
    provider_tx_id = Column(String, nullable=True, unique=True)
    kind = Column(String, nullable=False)        # renew / subscribe / checkout / legacy
    status = Column(String, nullable=False)      # PENDING / APPROVED / DECLINED / ERROR
    amount_cop = Column(Integer, nullable=True)
    period_key = Column(String, nullable=True)   # renovación: vencimiento que cubre (YYYY-MM-DD)
    period_end_applied = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class AuditLog(Base):
    """
    Registro de acciones relevantes por club para trazabilidad legal y operativa.
    Immutable: no se edita ni se borra (solo se puede purgar por retención).
    """
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)

    # Actor (quien hizo la accion). Hoy es siempre el club; en el futuro podria ser user_id.
    actor_type = Column(String, default="CLUB", nullable=False)   # CLUB / USER / SYSTEM
    actor_id = Column(Integer, nullable=True)                       # id del actor
    actor_email = Column(String, nullable=True)                     # denormalizado

    action = Column(String, nullable=False, index=True)             # TRANSACTION_CREATE, SESSION_CLOSE, etc.
    entity_type = Column(String, nullable=True)                     # Transaction, Session, Tournament, ...
    entity_id = Column(Integer, nullable=True)

    meta = Column(JSON, nullable=True)                              # detalles especificos de la accion
    ip = Column(String, nullable=True)
    user_agent = Column(String, nullable=True)
    request_id = Column(String, nullable=True, index=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)


class TournamentPlayer(Base):
    __tablename__ = "tournament_players"
    # Un solo jugador ACTIVE por (mesa, asiento): red de seguridad contra carreras
    # al sentar/mover (mismo patrón que el turno único por mesa cash). Parcial:
    # sólo aplica a sentados activos (los eliminados/sin mesa tienen NULLs).
    __table_args__ = (
        Index(
            "uq_tournament_player_seat", "table_id", "seat_number", unique=True,
            postgresql_where=text("status = 'ACTIVE' AND table_id IS NOT NULL AND seat_number IS NOT NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tournament_id = Column(Integer, ForeignKey("tournaments.id"), index=True)
    player_id = Column(Integer, ForeignKey("players.id"), index=True)
    
    # Estado
    status = Column(String, default="ACTIVE") # ACTIVE, ELIMINATED

    # Mesa/asiento (Fase 1 mesas de torneo). NULL = sin sentar. La ocupación de una
    # mesa cuenta solo jugadores ACTIVE con ese table_id (eliminar libera el cupo).
    table_id = Column(Integer, ForeignKey("tournament_tables.id"), nullable=True, index=True)
    seat_number = Column(Integer, nullable=True)

    is_tip_paid = Column(Boolean, default=False)
    tips_count = Column(Integer, default=0)
    is_buyin_paid = Column(Boolean, default=False)  # false = jugador debe la(s) entrada(s)

    # Entradas pagadas al pozo: 1 normal, +1 por cada RE-ENTRADA (eliminado que
    # vuelve a entrar). El pozo cuenta entries_count * buyin, no len(players).
    entries_count = Column(Integer, nullable=False, default=1, server_default="1")

    # Contadores de Dinero
    rebuys_count = Column(Integer, default=0) # Cantidad de recompras hechas
    addons_count = Column(Integer, default=0) # Cantidad de add-ons hechos

    double_rebuys_count = Column(Integer, default=0) 
    double_addons_count = Column(Integer, default=0)
    
    # Resultados
    rank = Column(Integer, nullable=True) 
    prize_collected = Column(Integer, default=0)

    tournament = relationship("Tournament", back_populates="players")
    player = relationship("Player")
    table = relationship("TournamentTable", back_populates="players")


class TournamentPreregistration(Base):
    """Pre-inscripción pública a un torneo (formulario del link público).

    NO es un TournamentPlayer: no toca el pozo ni crea transacciones. Queda
    PENDING hasta que el staff la confirma al llegar el jugador (CONFIRMED: ahí
    recién se busca/crea la ficha por teléfono y se inscribe con el flujo normal,
    que cobra el buy-in) o la cancela (CANCELLED). Así un no-show nunca infla el
    pozo y el formulario anónimo no ensucia el directorio con fichas falsas.

    Cupo / espera no se guarda: se deriva por orden de llegada (created_at) en
    app/tournament_prereg.py, así una cancelación sube la espera sola."""
    __tablename__ = "tournament_preregistrations"
    # Un teléfono, una pre-inscripción viva por torneo (las canceladas no cuentan).
    __table_args__ = (
        Index(
            "uq_tournament_prereg_phone", "tournament_id", "phone", unique=True,
            postgresql_where=text("status != 'CANCELLED'"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    tournament_id = Column(Integer, ForeignKey("tournaments.id", ondelete="CASCADE"),
                           nullable=False, index=True)

    name = Column(String, nullable=False)
    phone = Column(String, nullable=False)  # normalizado (phone_utils.normalize_phone)

    status = Column(String, nullable=False, default="PENDING")  # PENDING | CONFIRMED | CANCELLED

    # Se llenan al confirmar (llegó al club y el staff lo inscribió).
    player_id = Column(Integer, ForeignKey("players.id", ondelete="SET NULL"), nullable=True)
    confirmed_at = Column(DateTime, nullable=True)
    cancelled_at = Column(DateTime, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class TournamentTable(Base):
    """Mesa física de un torneo (Fase 1). Los jugadores se reparten entre mesas
    (auto-balanceado al registrar). La ocupación = jugadores ACTIVE con este
    table_id; cupos = max_seats − ocupación. No toca plata."""
    __tablename__ = "tournament_tables"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)  # redundante: tenant isolation
    tournament_id = Column(Integer, ForeignKey("tournaments.id"), nullable=False, index=True)

    table_number = Column(Integer, nullable=False)        # número visible de la mesa (1-based)
    max_seats = Column(Integer, default=9)                # cupos de la mesa
    status = Column(String, default="OPEN")               # OPEN | CLOSED (CLOSED = rota/consolidada, Fase 3)
    public_token = Column(String, unique=True, index=True, nullable=True)  # link del dealer (anónimo, respaldo)

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    tournament = relationship("Tournament")
    players = relationship("TournamentPlayer", back_populates="table")


class TournamentDealerShift(Base):
    """Turno de un dealer en una MESA de torneo (Fase 1b). Análogo a DealerShift
    pero para torneos: paga sólo horas × tarifa de torneo (sin %rake). end_time
    NULL => turno abierto. La tarifa se snapshotea al iniciar."""
    __tablename__ = "tournament_dealer_shifts"
    # Un solo turno abierto por mesa Y un solo turno abierto por dealer (red de
    # seguridad anti carrera: el dealer no puede quedar en dos mesas a la vez).
    __table_args__ = (
        Index(
            "uq_tournament_dealer_shift_open", "table_id", unique=True,
            postgresql_where=text("end_time IS NULL"),
        ),
        Index(
            "uq_tournament_dealer_shift_dealer_open", "dealer_id", unique=True,
            postgresql_where=text("end_time IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)  # redundante: tenant
    tournament_id = Column(Integer, ForeignKey("tournaments.id"), nullable=False, index=True)
    table_id = Column(Integer, ForeignKey("tournament_tables.id"), nullable=False, index=True)
    dealer_id = Column(Integer, ForeignKey("dealers.id"), nullable=False, index=True)

    start_time = Column(DateTime, default=datetime.utcnow, nullable=False)
    end_time = Column(DateTime, nullable=True)
    # Snapshot de la tarifa/hora de torneo al iniciar el turno.
    tournament_hourly_rate_cop = Column(Float, nullable=False, default=0.0)

    dealer = relationship("Dealer")
    table = relationship("TournamentTable")


class MonthlyChallenge(Base):
    """Reto rotativo del mes por club (combate el novelty effect de los badges
    fijos). El staff define objetivos mensuales (métrica + meta + recompensa que
    entrega en caja) y el panel del jugador muestra su progreso. Hasta 3 retos
    activos por (club, año, mes): el tope lo aplica la capa de aplicación (schema
    + reemplazo en bloque con advisory lock), no un índice único. Antes había un
    índice parcial de 1-activo (uq_monthly_challenge_active) que la migración
    ff2a3b4c5d6e quita."""
    __tablename__ = "monthly_challenges"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    year = Column(Integer, nullable=False)
    month = Column(Integer, nullable=False)  # 1-12

    title = Column(String, nullable=False)
    description = Column(String, nullable=True)
    # Métrica contable en el mes: 'visitas' | 'horas' | 'torneos'.
    metric = Column(String, nullable=False)
    target = Column(Float, nullable=False)          # meta a alcanzar (reto de meta única; = tramo mayor si es escalonado)
    reward_text = Column(String, nullable=True)      # qué gana (lo entrega el staff en caja)
    # Reto ESCALONADO (opcional): lista de tramos ordenada ascendente por target
    # [{"target": n, "reward": str|null, "reward_vip": str|null}]. NULL => meta
    # única (usa target/reward_text de arriba). El VIP ve reward_vip si existe.
    tiers = Column(JSON, nullable=True)
    active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    club = relationship("Club")


class PushSubscription(Base):
    """Suscripción Web Push de una cuenta (hoy solo rol PLAYER). Una fila por
    navegador/dispositivo instalado; un mismo user puede tener varias (teléfono
    + PC). El endpoint es único GLOBAL (lo emite el push service del navegador):
    si otro user se loguea en el mismo navegador, el subscribe re-asigna la fila
    (el navegador solo puede tener UNA suscripción por service worker, así que la
    fila vieja quedaría muerta de todos modos). Las suscripciones vencidas se
    borran al recibir 404/410 del push service (push_service.py)."""
    __tablename__ = "push_subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    club_id = Column(Integer, ForeignKey("clubs.id"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)

    # unique+index juntos => create_all genera el índice ix_push_subscriptions_endpoint,
    # EXACTAMENTE el mismo nombre que crea la migración (evita índices duplicados).
    endpoint = Column(String, nullable=False, unique=True, index=True)
    # Claves del navegador para cifrar el payload (RFC 8291); opacas para nosotros.
    p256dh = Column(String, nullable=False)
    auth = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class PasskeyCredential(Base):
    """Passkey (WebAuthn) de un jugador: entrar con huella o cara.

    La llave PRIVADA nunca sale del teléfono; acá solo vive la pública para
    verificar la firma. Hoy solo la registra el rol PLAYER.

    `opens` = las cuentas que la CLAVE de la sesión abría cuando se activó la
    huella (el claim `uids`), cada una con la huella digital de su hash:
    [{"uid": 12, "fp": "<sha256(hashed_password)>"}]. Al entrar con la huella
    solo se ofrecen las cuentas cuyo hash NO cambió: si la clave se cambia o la
    cuenta se libera y la activa otra persona, la huella deja de abrirla sola,
    sin tener que perseguir cada lugar donde se escribe una clave. Igual que el
    login multi-cuenta: nunca se re-deriva del teléfono (ver app/accounts.py)."""
    __tablename__ = "passkey_credentials"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # id de la credencial (base64url) que manda el navegador: así se busca al entrar.
    credential_id = Column(String, nullable=False, unique=True, index=True)
    public_key = Column(String, nullable=False)        # COSE, base64url
    sign_count = Column(BigInteger, nullable=False, default=0)
    transports = Column(String, nullable=True)         # "internal,hybrid"
    device_label = Column(String, nullable=True)       # "iPhone", "Android" (del user-agent)
    opens = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_used_at = Column(DateTime, nullable=True)


class PasskeyChallenge(Base):
    """Desafío WebAuthn de un solo uso (5 min). Se BORRA al usarse: la misma
    firma no se puede reenviar (muchas passkeys sincronizadas reportan
    sign_count=0 siempre, así que el contador no protege contra replay)."""
    __tablename__ = "passkey_challenges"

    id = Column(Integer, primary_key=True, index=True)
    challenge = Column(String, nullable=False, unique=True)   # base64url
    purpose = Column(String, nullable=False)                  # 'register' | 'login'
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    # Solo en 'register': las cuentas que la clave confirmada abrió (pasan tal
    # cual a PasskeyCredential.opens si la huella se verifica).
    opens = Column(JSON, nullable=True)
    expires_at = Column(DateTime, nullable=False, index=True)
