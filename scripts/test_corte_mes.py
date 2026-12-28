#!/usr/bin/env python3
"""E2E del corte de día y de mes en la hora del club. LOCAL, con datos inventados; no toca prod.

El cierre y los reportes cortaban a medianoche UTC (7 p. m. en Colombia): una mesa
cerrada el 31 a las 8 p. m. contaba para la meta del mes siguiente.
Regla: manda la hora de CIERRE, en la fecha del club. El reporte de Dealers queda como
estaba (corte UTC y cada turno por su propia hora): moverlo pediría otra vez turnos ya pagados.

La app corre en este proceso con el reloj fijo: no depende del día en que se ejecute.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_corte_mes.py
"""
import asyncio
import datetime as dt
import logging
import os
import pathlib
import random
import sys
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
DB_URL = os.environ["DATABASE_URL"].replace("+asyncpg", "").replace("postgres://", "postgresql://")
_url = urlsplit(DB_URL)
# Sin parámetros: ?host= podría desviar la conexión a otro servidor.
if _url.hostname not in ("localhost", "127.0.0.1") or _url.query:
    sys.exit("Este script solo corre contra una base local.")
os.environ["RESEND_API_KEY"] = ""  # sin correos reales

sys.path.insert(0, str(ROOT))
from app import auth_utils, main, player_stats, rate_limit  # noqa: E402
from app.routers import dealers, reports, sessions, stats  # noqa: E402

logging.disable(logging.INFO)
rate_limit.limiter.enabled = False  # registra varios clubes seguidos
UTC = dt.timezone.utc
BOGOTA = "America/Bogota"
META = 400_000


class Reloj(dt.datetime):
    """datetime con el 'ahora' fijo en Reloj.instante (UTC naive)."""
    instante = None

    @classmethod
    def utcnow(cls):
        return cls.instante

    @classmethod
    def now(cls, tz=None):
        # Sin tz es la hora del servidor: Railway corre en UTC.
        return cls.instante.replace(tzinfo=UTC).astimezone(tz) if tz else cls.instante


for modulo in (player_stats, dealers, reports, sessions, stats):
    modulo.datetime = Reloj


def utc(local, tz=BOGOTA):
    """'AAAA-MM-DD HH:MM[:SS]' en la hora del club → UTC naive, como se guarda en la base."""
    return dt.datetime.fromisoformat(local).replace(tzinfo=ZoneInfo(tz)).astimezone(UTC).replace(tzinfo=None)


_ok = 0
_fallas = []


def check(cond, m):
    global _ok
    if cond:
        _ok += 1
        print(f"  \033[92m✓\033[0m {m}")
    else:
        _fallas.append(m)
        print(f"  \033[91m✗ {m}\033[0m")


def igual(real, esperado, m):
    check(real == esperado, f"{m}: {real}" + ("" if real == esperado else f" (esperado {esperado})"))


def titulo(t):
    print(f"\n\033[1m{t}\033[0m")


class Club:
    """Un club inventado con su dueño, y atajos para crear su actividad."""

    def __init__(self, con, http, cid, uid, tz):
        self.con, self.http, self.id, self.uid, self.tz = con, http, cid, uid, tz

    @classmethod
    async def crear(cls, con, http, correo, tz=BOGOTA):
        r = await http.post("/auth/register", json={
            "name": f"Club {correo}", "email": f"{correo}@rakeflow.local", "password": "TestPass1234",
            "accept_terms": True})
        if r.status_code != 201:
            sys.exit(f"register {r.status_code}: {r.text}\nEste script necesita una base sin ese club.")
        cid = r.json()["club_id"]
        await con.execute("UPDATE clubs SET timezone=$2 WHERE id=$1", cid, tz)
        uid = await con.fetchval("SELECT id FROM users WHERE club_id=$1 AND role='OWNER' LIMIT 1", cid)
        club = cls(con, http, cid, uid, tz)
        await club.reglas()
        return club

    def cabecera(self, uid=None, rol="owner"):
        uid = uid or self.uid
        t = auth_utils.create_access_token({"sub": f"u{uid}", "club_id": self.id, "user_id": uid, "role": rol})
        return {"Authorization": f"Bearer {t}"}

    async def get(self, ruta, codigo=200, headers=None, **params):
        r = await self.http.get(ruta, params=params, headers=headers or self.cabecera())
        assert r.status_code == codigo, f"{ruta} {r.status_code}: {r.text}"
        return r.json()

    async def rango(self, ruta, desde, hasta):
        return await self.get(ruta, start_date=desde, end_date=hasta)

    async def reglas(self, con_reglas=True):
        lista = [{"name": "Arriendo", "rule_type": "QUOTA", "value": META, "priority": 1},
                 {"name": "Socio", "rule_type": "PERCENTAGE", "value": 100, "priority": 2}]
        r = await self.http.post("/config/distribution", json=lista, headers=self.cabecera())
        assert r.status_code == 200, r.text
        if not con_reglas:
            await self.con.execute("DELETE FROM distribution_rules WHERE club_id=$1", self.id)

    async def limpiar(self):
        for q in ("DELETE FROM dealer_payouts WHERE club_id=$1",
                  "DELETE FROM partner_payouts WHERE club_id=$1",
                  "DELETE FROM dealer_shifts WHERE club_id=$1",
                  "DELETE FROM tournament_dealer_shifts WHERE club_id=$1",
                  "DELETE FROM financial_distributions WHERE session_id IN (SELECT id FROM sessions WHERE club_id=$1)",
                  "DELETE FROM transactions WHERE session_id IN (SELECT id FROM sessions WHERE club_id=$1)",
                  "DELETE FROM sessions WHERE club_id=$1",
                  "DELETE FROM tournament_players WHERE tournament_id IN (SELECT id FROM tournaments WHERE club_id=$1)",
                  "DELETE FROM tournament_tables WHERE tournament_id IN (SELECT id FROM tournaments WHERE club_id=$1)",
                  "DELETE FROM tournaments WHERE club_id=$1"):
            await self.con.execute(q, self.id)

    async def abrir(self, local):
        return await self.con.fetchval(
            """INSERT INTO sessions (club_id, name, status, start_time, declared_rake_cash)
               VALUES ($1, 'Mesa inventada', 'OPEN', $2, 0) RETURNING id""", self.id, utc(local, self.tz))

    async def cerrar(self, local, rake, sid=None):
        """Cierra una mesa por la API a esa hora local. Devuelve (id, {línea del recibo: monto})."""
        sid = sid or await self.abrir(f"{local[:10]} 00:00")
        Reloj.instante = utc(local, self.tz)
        r = await self.http.post(f"/sessions/{sid}/close", headers=self.cabecera(), json={
            "declared_rake_cash": rake, "declared_jackpot_cash": 0, "force_close": True})
        assert r.status_code == 200, r.text
        return sid, {d["name"]: round(d["amount"]) for d in r.json()["distributions"]}

    async def mesa(self, local, rake, dealers=0):
        """Mesa ya cerrada, puesta directo en la base."""
        fin = utc(local, self.tz)
        return await self.con.fetchval(
            """INSERT INTO sessions (club_id, name, status, start_time, end_time, declared_rake_cash, dealer_cost,
                 courtesy_cost, net_rake) VALUES ($1, 'Mesa inventada', 'CLOSED', $2, $3, $4, $5, 0, $6) RETURNING id""",
            self.id, fin - dt.timedelta(hours=4), fin, float(rake), float(dealers), float(rake - dealers))

    async def jugador(self):
        return await self.con.fetchval(
            "INSERT INTO players (club_id, name) VALUES ($1, 'Jugador inventado') RETURNING id", self.id)

    async def torneo(self, local, rake, pid=None):
        """Torneo ya terminado (local=None: sigue en juego)."""
        fin = utc(local, self.tz) if local else None
        tid = await self.con.fetchval(
            """INSERT INTO tournaments (club_id, name, status, start_time, end_time, buyin_amount, rake_percentage,
                 rebuy_price, double_rebuy_price, addon_price, double_addon_price)
               VALUES ($1, 'Torneo inventado', $2, $3, $4, $5, 10, 0, 0, 0, 0) RETURNING id""",
            self.id, "COMPLETED" if fin else "RUNNING", fin and fin - dt.timedelta(hours=4), fin, rake * 10)
        await self.con.execute(
            """INSERT INTO tournament_players (tournament_id, player_id, status, entries_count)
               VALUES ($1, $2, 'ACTIVE', 1)""", tid, pid or await self.jugador())
        return tid

    async def dealer(self):
        return await self.con.fetchval(
            "INSERT INTO dealers (club_id, name) VALUES ($1, 'Dealer inventado') RETURNING id", self.id)

    async def turno(self, did, local, pago, sid=None, tid=None):
        """Turno de una hora que cuesta `pago`, en una mesa cash (sid) o en un torneo (tid)."""
        fin = utc(local, self.tz)
        ini = fin - dt.timedelta(hours=1)
        if sid:
            await self.con.execute(
                """INSERT INTO dealer_shifts (club_id, session_id, dealer_id, start_time, end_time, hourly_rate_cop,
                     rake_pct, declared_rake) VALUES ($1, $2, $3, $4, $5, $6, 0, 0)""",
                self.id, sid, did, ini, fin, float(pago))
            return
        mid = await self.con.fetchval(
            "INSERT INTO tournament_tables (club_id, tournament_id, table_number) VALUES ($1, $2, 1) RETURNING id",
            self.id, tid)
        await self.con.execute(
            """INSERT INTO tournament_dealer_shifts (club_id, tournament_id, table_id, dealer_id, start_time, end_time,
                 tournament_hourly_rate_cop) VALUES ($1, $2, $3, $4, $5, $6, $7)""",
            self.id, tid, mid, did, ini, fin, float(pago))

    async def caja(self, desde, hasta):
        """(ingresos, meta, socios) de la pantalla Caja."""
        d = await self.rango("/stats/weekly-distribution", desde, hasta)
        assert "distribution" in d, d
        tipo = {}
        for x in d["distribution"]:
            tipo[x["type"]] = tipo.get(x["type"], 0) + x["total"]
        return d["gross_week"], tipo.get("META", 0), tipo.get("PARTNER", 0) + tipo.get("FUND", 0)

    async def de_dealer(self, did, desde, hasta):
        """(devengado, pagado, pendiente, aviso de otro periodo) o None si no aparece."""
        d = await self.rango("/stats/dealer-payments", desde, hasta)
        return next(((x["club_payment"], x["paid"], x["pending"], x["paid_external"])
                     for x in d["dealers"] if x["dealer_id"] == did), None)


async def cierre_y_reportes(c):
    titulo("Cierre: cada mesa abona a la meta de SU mes")
    await c.limpiar()
    _, r = await c.cerrar("2026-12-15 20:00", 1_000_000)
    igual(r, {"Arriendo": 400_000, "Socio": 600_000}, "15 dic, 8 p. m.")
    _, r = await c.cerrar("2026-12-31 20:00", 300_000)
    igual(r, {"Socio": 300_000}, "31 dic, 8 p. m., diciembre ya cubierto")
    _, r = await c.cerrar("2027-01-02 21:00", 500_000)
    igual(r, {"Arriendo": 400_000, "Socio": 100_000}, "2 ene, 9 p. m.")

    titulo("Caja, indicadores y barra: mismas mesas en cada vista")
    # La barra es el acumulado del mes hasta el final de la vista, topado en la meta.
    for vista, desde, hasta, esperado, mesas, barra in (
            ("31 dic", "2026-12-31", "2026-12-31", (300_000, 0, 300_000), 1, 400_000),
            ("1 ene", "2027-01-01", "2027-01-01", (0, 0, 0), 0, 0),
            ("semana del cruce", "2026-12-28", "2027-01-03", (800_000, 400_000, 400_000), 2, 400_000),
            ("diciembre", "2026-12-01", "2026-12-31", (1_300_000, 400_000, 900_000), 2, 400_000),
            ("enero", "2027-01-01", "2027-01-31", (500_000, 400_000, 100_000), 1, 400_000)):
        igual(await c.caja(desde, hasta), esperado, f"{vista}: ingresos, meta y socios")
        k = await c.rango("/stats/dashboard", desde, hasta)
        q = await c.rango("/stats/monthly-debt-quota", desde, hasta)
        igual((k["rake_range"], k["total_sessions"], q["paid_so_far"]), (esperado[0], mesas, barra),
              f"{vista}: rake y mesas del indicador, y barra")
    d = await c.rango("/stats/weekly-distribution", "2026-12-28", "2027-01-03")
    igual(d["range"], {"start": "28 Dec", "end": "03 Jan"}, "el rango que devuelve son las fechas pedidas")

    titulo("Sin fechas: el periodo actual del club, no el del servidor")
    Reloj.instante = utc("2026-12-31 21:00")
    igual((await c.get("/stats/monthly-debt-quota"))["month"], "2026-12", "barra, 31 dic 9 p. m.: sigue siendo diciembre")
    Reloj.instante = utc("2027-01-03 21:00")  # domingo: en UTC ya es lunes
    igual((await c.get("/stats/weekly-distribution"))["gross_week"], 800_000, "semanal, domingo 9 p. m.")

    titulo("Mensual del mes en curso = Crecimiento")
    Reloj.instante = utc("2026-12-31 23:00")
    igual(await neto_crecimiento(c), 1_300_000, "neto de diciembre")


async def neto_crecimiento(c):
    return round((await c.get("/reports/bi"))["pulso"]["rake_neto"]["actual"])


async def bordes(c):
    titulo("El segundo exacto del cambio de mes y la madrugada")
    await c.limpiar()
    await c.cerrar("2026-12-15 20:00", 400_000)
    _, r = await c.cerrar("2026-12-31 23:59:59", 100_000)
    igual(r, {"Socio": 100_000}, "11:59:59 p. m. es de diciembre")
    _, r = await c.cerrar("2027-01-01 00:00:00", 100_000)
    igual(r, {"Arriendo": 100_000}, "12:00:00 a. m. es de enero")
    sid = await c.abrir("2026-12-31 20:00")
    _, r = await c.cerrar("2027-01-01 03:00", 500_000, sid)
    igual(r, {"Arriendo": 300_000, "Socio": 200_000}, "abierta el 31 a las 8 p. m. y cerrada el 1 a las 3 a. m.")
    igual((await c.caja("2026-12-31", "2026-12-31"))[0], 100_000, "31 dic en Caja")
    igual((await c.caja("2027-01-01", "2027-01-01"))[0], 600_000, "1 ene en Caja")

    titulo("Cambio de mes normal, domingo por la noche y febrero")
    await c.limpiar()
    await c.cerrar("2027-02-10 20:00", 400_000)
    _, r = await c.cerrar("2027-02-28 22:00", 250_000)  # domingo
    igual(r, {"Socio": 250_000}, "28 feb, 10 p. m.")
    igual(await c.caja("2027-02-22", "2027-02-28"), (250_000, 0, 250_000), "queda en la semana que termina ese domingo")
    igual(await c.caja("2027-03-01", "2027-03-07"), (0, 0, 0), "y no en la siguiente")

    titulo("Torneo del 31 por la noche")
    await c.limpiar()
    await c.torneo("2026-12-31 20:00", 150_000)
    _, r = await c.cerrar("2026-12-31 22:00", 400_000)
    igual(r, {"Arriendo": 250_000, "Socio": 150_000}, "su rake cubre meta de diciembre")
    _, r = await c.cerrar("2027-01-02 22:00", 500_000)
    igual(r, {"Arriendo": 400_000, "Socio": 100_000}, "y nada de la de enero")
    igual(await c.caja("2026-12-01", "2026-12-31"), (550_000, 400_000, 150_000), "diciembre en Caja")

    titulo("Club sin reglas")
    await c.limpiar()
    await c.reglas(False)
    await c.cerrar("2026-12-15 20:00", 400_000)
    _, r = await c.cerrar("2026-12-31 20:00", 300_000)
    igual(r, {"Utilidad Socios": 300_000}, "31 dic, 8 p. m., diciembre ya cubierto")
    _, r = await c.cerrar("2027-01-02 20:00", 300_000)
    igual(r, {"Caja (Gastos Fijos)": 300_000}, "2 ene")
    await c.reglas()


async def medianoche(c):
    titulo("Mesa y torneo que cruzan la medianoche: el gasto en Caja va con su rake")
    await c.limpiar()
    did = await c.dealer()
    sid = await c.abrir("2026-12-31 20:00")
    await c.turno(did, "2026-12-31 23:30", 80_000, sid=sid)
    await c.cerrar("2027-01-01 01:00", 500_000, sid)
    await c.turno(did, "2026-12-31 23:30", 60_000, tid=await c.torneo("2027-01-01 01:00", 300_000))
    for dia, esperado in (("2026-12-31", (0, 0, 0)), ("2027-01-01", (800_000, 140_000, 660_000))):
        d = await c.rango("/stats/weekly-distribution", dia, dia)
        igual((d["gross_week"], d["expenses_week"], d["net_week"]), esperado, f"{dia}: ingresos, gastos y neto")
    Reloj.instante = utc("2027-01-01 12:00")
    igual(await neto_crecimiento(c), 660_000, "Crecimiento: neto de enero")

    titulo("Jugador nuevo en una mesa que cruza la medianoche")
    await c.limpiar()
    pid = await c.jugador()
    sid = await c.mesa("2027-01-01 02:00", 100_000)
    await c.con.execute("""INSERT INTO transactions (session_id, player_id, type, amount, timestamp)
                           VALUES ($1, $2, 'BUYIN', 50000, $3)""", sid, pid, utc("2026-12-31 22:00"))
    await c.torneo("2027-01-01 01:00", 0, pid=await c.jugador())
    k = await c.rango("/stats/dashboard", "2027-01-01", "2027-01-01")
    igual((k["players_range"], k["new_players_range"]), (2, 2), "el 1 ene juegan 2 y los 2 son nuevos")
    await c.mesa("2027-01-05 02:00", 100_000)
    await c.con.execute("""INSERT INTO transactions (session_id, player_id, type, amount, timestamp)
        SELECT max(id), $2, 'BUYIN', 50000, $3 FROM sessions WHERE club_id=$1""", c.id, pid, utc("2027-01-05 01:00"))
    k = await c.rango("/stats/dashboard", "2027-01-05", "2027-01-05")
    igual((k["players_range"], k["new_players_range"]), (1, 0), "el 5 ene ya no es nuevo")


async def dealers_como_antes(c):
    titulo("Dealers: un turno liquidado no se vuelve a pedir ni se da por pagado sin estarlo")

    async def liquidar(did, monto, desde, hasta):
        r = await c.http.post(f"/dealers/{did}/payouts", headers=c.cabecera(), json={
            "amount": monto, "method": "cash", "period_start": desde, "period_end": hasta})
        assert r.status_code == 201, r.text

    await c.limpiar()
    did = await c.dealer()
    await c.turno(did, "2026-11-11 15:00", 200_000, sid=await c.mesa("2026-11-11 16:00", 500_000))
    await liquidar(did, 260_000, "2026-11-09", "2026-11-15")  # con la propina incluida
    await c.turno(did, "2026-12-30 15:00", 50_000, sid=await c.mesa("2026-12-30 16:00", 500_000))
    igual(await c.de_dealer(did, "2026-12-28", "2027-01-03"), (50_000, 0, 50_000, False),
          "un pago viejo de más no esconde un turno nuevo")

    for registrado in (True, False):
        await c.limpiar()
        did = await c.dealer()
        await c.turno(did, "2026-10-10 15:00", 80_000, sid=await c.mesa("2026-10-10 16:00", 500_000))
        if registrado:
            await liquidar(did, 80_000, "2026-10-10", "2026-10-10")
        sid = await c.abrir("2026-12-31 15:00")
        await c.turno(did, "2026-12-31 18:30", 80_000, sid=sid)
        await liquidar(did, 80_000, "2026-12-31", "2026-12-31")  # con la mesa abierta
        await c.cerrar("2027-01-01 02:00", 500_000, sid)
        que = f"liquidado con la mesa abierta, lo viejo {'registrado' if registrado else 'sin registrar'}"
        igual(await c.de_dealer(did, "2026-12-31", "2026-12-31"), (80_000, 80_000, 0, False), f"{que}: el 31")
        igual(await c.de_dealer(did, "2027-01-01", "2027-01-01"), None, f"{que}: el 1 no lo vuelve a pedir")

    titulo("Dealers: lo ya liquidado antes de este cambio queda igual")
    await c.limpiar()
    did = await c.dealer()
    for dia in ("2026-12-10", "2026-12-13", "2026-12-17"):
        await c.turno(did, f"{dia} 20:00", 80_000, sid=await c.mesa(f"{dia} 20:30", 500_000))
    await liquidar(did, 80_000, "2026-12-07", "2026-12-13")
    await liquidar(did, 160_000, "2026-12-14", "2026-12-20")
    igual(await c.de_dealer(did, "2026-12-07", "2026-12-13"), (80_000, 80_000, 0, False), "semana del 7 al 13")
    igual(await c.de_dealer(did, "2026-12-14", "2026-12-20"), (160_000, 160_000, 0, False), "semana del 14 al 20")
    igual(await c.de_dealer(did, "2026-12-01", "2026-12-31"), (240_000, 240_000, 0, False), "diciembre")


async def cuadre(c):
    titulo("Cuadre con cierres a cualquier hora: días y semanas suman la Mensual")
    await c.limpiar()
    azar = random.Random(11)
    dia, did = dt.date(2026, 12, 1), await c.dealer()
    while dia <= dt.date(2027, 1, 31):
        for _ in range(azar.choice((1, 1, 2))):
            rake = azar.randrange(20, 120) * 1_000
            cierre = dt.datetime.combine(dia, dt.time(azar.choice((0, 1, 3, 18, 19, 20, 22, 23)), azar.randrange(60)))
            sid = await c.mesa(str(cierre), rake, dealers=rake // 4)
            await c.turno(did, str(cierre - dt.timedelta(hours=azar.choice((0, 2)))), rake // 4, sid=sid)
        dia += dt.timedelta(days=1)
    for desde, hasta in ((dt.date(2026, 12, 1), dt.date(2026, 12, 31)), (dt.date(2027, 1, 1), dt.date(2027, 1, 31))):
        mensual = await c.caja(str(desde), str(hasta))
        # La verdad, contada aparte con la zona de Postgres.
        bruto = await c.con.fetchval("""SELECT sum(declared_rake_cash)::bigint FROM sessions WHERE club_id=$1
            AND ((end_time AT TIME ZONE 'UTC') AT TIME ZONE 'America/Bogota')::date BETWEEN $2 AND $3""",
                                     c.id, desde, hasta)
        igual((mensual[0], mensual[1]), (bruto, META), f"{desde:%m/%Y}: ingresos y meta")
        for nombre, paso in (("días", 1), ("semanas", 7)):
            suma, ini = [0, 0, 0], desde
            while ini <= hasta:
                fin = min(hasta, ini + dt.timedelta(days=6 - ini.weekday()) if paso == 7 else ini)
                suma = [a + b for a, b in zip(suma, await c.caja(str(ini), str(fin)))]
                ini = fin + dt.timedelta(days=1)
            igual(tuple(suma), mensual, f"{desde:%m/%Y}, {nombre}")
    # Dealers corta distinto, pero cada turno sale una sola vez: en total es el mismo gasto.
    gasto = (await c.rango("/stats/weekly-distribution", "2026-11-30", "2027-02-07"))["expenses_week"]
    semanas = [await c.de_dealer(did, str(d), str(d + dt.timedelta(days=6)))
               for d in (dt.date(2026, 11, 30) + dt.timedelta(days=7 * i) for i in range(10))]
    igual(sum(x[0] for x in semanas if x), gasto, "10 semanas de Dealers = gasto total de Caja")


async def zonas_y_acceso(c, http, con):
    titulo("Otras zonas horarias")
    for zona, correo in (("America/Mexico_City", "corte-mx"), ("Europe/Madrid", "corte-es"),
                         ("America/Santiago", "corte-cl")):
        o = await Club.crear(con, http, correo, zona)
        await o.cerrar("2027-03-10 20:00", 400_000)
        _, r = await o.cerrar("2027-03-31 23:30", 100_000)
        igual(r, {"Socio": 100_000}, f"{zona}: 31 mar 11:30 p. m. es de marzo")
        _, r = await o.cerrar("2027-04-01 00:30", 70_000)
        igual(r, {"Arriendo": 70_000}, f"{zona}: 1 abr 12:30 a. m. es de abril")
        igual(await o.caja("2027-04-01", "2027-04-30"), (70_000, 70_000, 0), f"{zona}: abril en Caja")
        igual((await o.caja("2027-03-29", "2027-04-04"))[:2], (170_000, 70_000), f"{zona}: semana del cruce")
    # Santiago adelanta el reloj a medianoche: el 5 sep 2027 no tiene 00:00.
    await o.mesa("2027-09-04 23:30", 10_000)
    await o.mesa("2027-09-05 01:30", 20_000)
    igual([(await o.caja(d, d))[0] for d in ("2027-09-04", "2027-09-05")], [10_000, 20_000],
          "día sin medianoche por horario de verano")
    await c.limpiar()
    for mala in ("", "No/Existe"):
        await con.execute("UPDATE clubs SET timezone=$2 WHERE id=$1", c.id, mala)
        await c.limpiar()
        await c.cerrar("2026-12-31 20:00", 90_000)
        igual((await c.caja("2026-12-31", "2026-12-31"))[0], 90_000, f"zona {mala!r}: usa Bogotá")
    await con.execute("UPDATE clubs SET timezone=$2 WHERE id=$1", c.id, BOGOTA)

    titulo("Otro club y roles")
    igual((await c.caja("2027-03-01", "2027-04-30")), (0, 0, 0), "la actividad de otros clubes no aparece")
    did = await o.dealer()
    await o.turno(did, "2026-12-31 20:00", 99_000, sid=await o.mesa("2026-12-31 21:00", 1_000))
    igual(await c.de_dealer(did, "2026-12-01", "2027-01-31"), None, "ni sus dealers")
    rutas = ("weekly-distribution", "dashboard", "monthly-debt-quota", "dealer-payments")
    for rol, codigo in (("MANAGER", 200), ("CASHIER", 403)):
        await con.execute("UPDATE users SET role=$2::text::userrole WHERE id=$1", c.uid, rol)
        for ruta in rutas:
            await c.get(f"/stats/{ruta}", codigo, start_date="2026-12-31", end_date="2026-12-31")
        check(True, f"{rol}: {codigo} en los {len(rutas)} reportes")
    await con.execute("UPDATE users SET role='OWNER' WHERE id=$1", c.uid)


async def correr():
    con = await asyncpg.connect(DB_URL)
    Reloj.instante = utc("2026-12-01 12:00")
    try:
        async with main.app.router.lifespan_context(main.app):
            transporte = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transporte, base_url="http://prueba", timeout=60) as http:
                c = await Club.crear(con, http, "corte-mes")
                await cierre_y_reportes(c)
                await bordes(c)
                await medianoche(c)
                await dealers_como_antes(c)
                await cuadre(c)
                await zonas_y_acceso(c, http, con)
    finally:
        await con.close()

    if _fallas:
        print(f"\n\033[91m✗ {len(_fallas)} de {_ok + len(_fallas)} chequeos fallaron\033[0m")
        sys.exit(1)
    print(f"\n\033[92m✓ TODO OK — {_ok} chequeos pasaron\033[0m")


if __name__ == "__main__":
    asyncio.run(correr())
