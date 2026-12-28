#!/usr/bin/env python3
"""E2E de la barra "Meta Mensual" de Caja. LOCAL, con datos inventados; no toca prod.

La barra sumaba el rake bruto del periodo visible: contaba como apartada la plata que
se fue en dealers y cortesías, y en Día o Semana comparaba unos días contra la meta del mes.
Regla: muestra lo que el mes lleva apartado hasta el final del periodo, igual que la vista Mensual.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_barra_meta.py
"""
import asyncio
import os
import pathlib
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import asyncpg
import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8036
BASE = f"http://127.0.0.1:{PORT}"
EMAIL = "barra-meta@rakeflow.local"
PW = "TestPass1234"

load_dotenv(ROOT / ".env")
DB_URL = os.environ["DATABASE_URL"].replace("+asyncpg", "").replace("postgres://", "postgresql://")
_url = urlsplit(DB_URL)
# Sin parámetros: ?host= podría desviar la conexión a otro servidor.
if _url.hostname not in ("localhost", "127.0.0.1") or _url.query:
    sys.exit("Este script solo corre contra una base local.")

sys.path.insert(0, str(ROOT))
from app import auth_utils  # noqa: E402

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


def sql(q, *args):
    async def run():
        con = await asyncpg.connect(DB_URL)
        try:
            return await con.fetch(q, *args)
        finally:
            await con.close()
    return asyncio.run(run())


META = 400_000


def limpiar(club):
    sql("DELETE FROM sessions WHERE club_id=$1", club)
    sql("DELETE FROM tournament_dealer_shifts WHERE club_id=$1", club)
    sql("DELETE FROM tournament_players WHERE tournament_id IN (SELECT id FROM tournaments WHERE club_id=$1)", club)
    sql("DELETE FROM tournament_tables WHERE tournament_id IN (SELECT id FROM tournaments WHERE club_id=$1)", club)
    sql("DELETE FROM tournaments WHERE club_id=$1", club)


def mesa(club, cuando, rake, dealers=0, cortesias=0):
    """Mesa cash ya cerrada. cuando: 'AAAA-MM-DD' (a las 5 a. m.) o un datetime."""
    fin = cuando if isinstance(cuando, datetime) else datetime.fromisoformat(f"{cuando} 05:00")
    sql("""INSERT INTO sessions (club_id, name, status, start_time, end_time, declared_rake_cash, dealer_cost,
             courtesy_cost, net_rake) VALUES ($1, 'Mesa inventada', 'CLOSED', $2, $3, $4, $5, $6, $7)""",
        club, fin - timedelta(hours=4), fin, float(rake), float(dealers), float(cortesias),
        float(rake - dealers - cortesias))


def torneo(club, dia, rake, dealers):
    """Torneo terminado con ese rake y un turno de una hora que cuesta `dealers`."""
    fin = datetime.fromisoformat(f"{dia} 05:00")
    tid = sql("""INSERT INTO tournaments (club_id, name, status, start_time, end_time, buyin_amount, rake_percentage,
                   rebuy_price, double_rebuy_price, addon_price, double_addon_price)
                 VALUES ($1, 'Torneo inventado', 'COMPLETED', $2, $3, $4, 10, 0, 0, 0, 0) RETURNING id""",
              club, fin - timedelta(hours=4), fin, rake * 10)[0]["id"]
    pid = sql("INSERT INTO players (club_id, name) VALUES ($1, 'Jugador inventado') RETURNING id", club)[0]["id"]
    sql("INSERT INTO tournament_players (tournament_id, player_id, status, entries_count) VALUES ($1, $2, 'ACTIVE', 1)",
        tid, pid)
    mid = sql("INSERT INTO tournament_tables (club_id, tournament_id, table_number) VALUES ($1, $2, 1) RETURNING id",
              club, tid)[0]["id"]
    did = sql("INSERT INTO dealers (club_id, name) VALUES ($1, 'Dealer inventado') RETURNING id", club)[0]["id"]
    sql("""INSERT INTO tournament_dealer_shifts (club_id, tournament_id, table_id, dealer_id, start_time, end_time,
             tournament_hourly_rate_cop) VALUES ($1, $2, $3, $4, $5, $6, $7)""",
        club, tid, mid, did, fin - timedelta(hours=1), fin, float(dealers))


def reglas(c, meta=META, tipo="QUOTA", socio=True):
    lista = []
    if meta is not None:
        lista.append({"name": "Arriendo", "rule_type": tipo, "value": meta, "priority": 1})
    if socio:
        lista.append({"name": "Socio", "rule_type": "PERCENTAGE", "value": 100, "priority": 2})
    r = c.post("/config/distribution", json=lista)
    assert r.status_code == 200, r.text


def titulo(t):
    print(f"\n\033[1m{t}\033[0m")


def barra(c, desde=None, hasta=None):
    r = c.get("/stats/monthly-debt-quota", params={"start_date": desde, "end_date": hasta} if desde else {})
    assert r.status_code == 200, r.text
    return r.json()


def espera(c, desde, hasta, apartado, mes, titulo, meta=META):
    b = barra(c, desde, hasta)
    esperado = {"target": meta, "paid_so_far": apartado, "remaining": meta - apartado,
                "is_completed": apartado == meta, "month": mes}
    check(b == esperado, f"{titulo}: {b.get('paid_so_far'):,} de {b['target']:,.0f} en {b.get('month')}"
                         f" (esperado {apartado:,} de {meta:,} en {mes})")


def abono_mensual(c, desde, hasta):
    r = c.get("/stats/weekly-distribution", params={"start_date": desde, "end_date": hasta})
    assert r.status_code == 200 and "distribution" in r.json(), r.text
    return sum(x["total"] for x in r.json()["distribution"] if x["type"] == "META")


def casos(c, club):
    # La meta puede venir de la pantalla de reglas (QUOTA) o del asistente inicial (FIXED).
    for tipo in ("QUOTA", "FIXED"):
        titulo(f"{tipo}: los gastos no cubren la meta")
        limpiar(club)
        reglas(c, tipo=tipo)
        mesa(club, "2025-06-10", 400_000, dealers=120_000, cortesias=30_000)
        torneo(club, "2025-06-12", 100_000, 50_000)
        espera(c, "2025-06-01", "2025-06-30", 300_000, "2025-06", "junio")
        check(abono_mensual(c, "2025-06-01", "2025-06-30") == 300_000, "igual al abono de la vista Mensual")

    titulo("Semana y día: acumulado del mes hasta el final del periodo")
    limpiar(club)
    mesa(club, "2025-06-03", 350_000, dealers=70_000)
    mesa(club, "2025-06-10", 120_000)
    mesa(club, "2025-06-20", 500_000)
    espera(c, "2025-06-02", "2025-06-08", 280_000, "2025-06", "1ª semana")
    espera(c, "2025-06-09", "2025-06-15", 400_000, "2025-06", "2ª semana")
    espera(c, "2025-06-02", "2025-06-02", 0, "2025-06", "día antes de la primera mesa")
    espera(c, "2025-06-05", "2025-06-05", 280_000, "2025-06", "día sin mesas")
    espera(c, "2025-06-01", "2025-06-30", 400_000, "2025-06", "mes, se topa en la meta")
    espera(c, "2025-07-01", "2025-07-31", 0, "2025-07", "mes sin actividad")

    titulo("Semana terminada que cruza de mes: el mes del último día")
    limpiar(club)
    mesa(club, "2025-06-30", 100_000)
    mesa(club, "2025-07-02", 60_000)
    espera(c, "2025-06-30", "2025-07-06", 60_000, "2025-07", "30 jun a 6 jul")
    espera(c, "2025-06-30", "2025-06-30", 100_000, "2025-06", "30 jun")

    titulo("El mes corta en la medianoche del club")
    limpiar(club)
    mesa(club, datetime(2025, 7, 1, 4, 59), 100_000)  # 30 jun 11:59 p. m. en Bogotá
    mesa(club, datetime(2025, 7, 1, 5, 0), 60_000)    # 1 jul, 12:00 a. m.
    espera(c, "2025-06-01", "2025-06-30", 100_000, "2025-06", "junio")
    espera(c, "2025-07-01", "2025-07-31", 60_000, "2025-07", "julio")

    titulo("Periodo en curso que cruza de mes: el mes de hoy")
    limpiar(club)
    ahora = datetime.now(ZoneInfo("America/Bogota"))
    mesa(club, datetime.utcnow() - timedelta(seconds=1), 90_000, dealers=20_000)
    espera(c, f"{ahora:%Y-%m-%d}", f"{ahora + timedelta(days=40):%Y-%m-%d}", 70_000, f"{ahora:%Y-%m}", "hoy + 40 días")
    espera(c, None, None, 70_000, f"{ahora:%Y-%m}", "sin fechas")

    titulo("Mes en pérdida")
    limpiar(club)
    mesa(club, "2025-06-10", 20_000, dealers=100_000)
    espera(c, "2025-06-01", "2025-06-30", 0, "2025-06", "nunca es negativo")

    titulo("Varias metas, sin meta y meta en 0")
    limpiar(club)
    mesa(club, "2025-06-10", 250_000)
    r = c.post("/config/distribution", json=[
        {"name": "Arriendo", "rule_type": "QUOTA", "value": 100_000, "priority": 1},
        {"name": "Servicios", "rule_type": "FIXED", "value": 200_000, "priority": 2}])
    assert r.status_code == 200, r.text
    espera(c, "2025-06-01", "2025-06-30", 250_000, "2025-06", "suma las dos metas", meta=300_000)
    for nombre, meta in (("sin meta", None), ("meta en 0", 0)):
        reglas(c, meta=meta)
        b = barra(c, "2025-06-01", "2025-06-30")
        check((b["target"], b["paid_so_far"]) == (0, 0), f"{nombre}: la pantalla oculta la barra")
    reglas(c)


def cierre_real(c, club):
    titulo("Igual que lo que apartan los cierres de verdad")
    limpiar(club)
    for rake, apartado in ((250_000, 250_000), (300_000, META)):
        r = c.post("/sessions/", json={})
        assert r.status_code in (200, 201), r.text
        r = c.post(f"/sessions/{r.json()['id']}/close", json={
            "declared_rake_cash": rake, "declared_jackpot_cash": 0, "force_close": True})
        assert r.status_code == 200, r.text
        abonado = sql("SELECT coalesce(sum(debt_payment), 0) AS s FROM sessions WHERE club_id=$1", club)[0]["s"]
        b = barra(c)
        check(b["paid_so_far"] == abonado == apartado, f"barra {b['paid_so_far']:,}, cierres {abonado:,.0f}")
    sql("DELETE FROM financial_distributions WHERE session_id IN (SELECT id FROM sessions WHERE club_id=$1)", club)


def acceso(c, club, uid):
    titulo("Otro club y roles")
    limpiar(club)
    mesa(club, "2025-06-10", 100_000)
    otro = sql("""INSERT INTO clubs (name, email, hashed_password)
                  VALUES ('Otro club inventado', 'otro-barra@rakeflow.local', 'x') RETURNING id""")[0]["id"]
    mesa(otro, "2025-06-10", 5_000_000, dealers=1_000_000)
    torneo(otro, "2025-06-11", 5_000_000, 60_000)
    espera(c, "2025-06-01", "2025-06-30", 100_000, "2025-06", "la actividad de otro club no cambia nada")
    for rol, codigo in (("MANAGER", 200), ("CASHIER", 403)):
        sql("UPDATE users SET role=$2::text::userrole WHERE id=$1", uid, rol)
        r = c.get("/stats/monthly-debt-quota")
        check(r.status_code == codigo, f"{rol}: {r.status_code}")
    sql("UPDATE users SET role='OWNER' WHERE id=$1", uid)
    limpiar(otro)


def main():
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", PORT)) == 0:
            sys.exit(f"El puerto {PORT} ya está en uso: no se prueba contra un backend ajeno.")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd=ROOT, env={**os.environ, "RESEND_API_KEY": ""},  # sin correos reales
        stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        for _ in range(40):
            time.sleep(0.5)
            try:
                if httpx.get(f"{BASE}/", timeout=3).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
        else:
            sys.exit("el backend no levantó")

        r = httpx.post(f"{BASE}/auth/register", timeout=30, json={
            "name": "Club Barra Meta", "email": EMAIL, "password": PW, "accept_terms": True})
        if r.status_code != 201:
            sys.exit(f"register {r.status_code}: {r.text}\nEste script necesita una base donde {EMAIL} no exista.")
        club = r.json()["club_id"]
        uid = sql("SELECT id FROM users WHERE club_id=$1 AND role='OWNER' ORDER BY id LIMIT 1", club)[0]["id"]
        token = auth_utils.create_access_token({"sub": f"u{uid}", "club_id": club, "user_id": uid, "role": "owner"})
        with httpx.Client(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            casos(c, club)
            cierre_real(c, club)
            acceso(c, club, uid)
        limpiar(club)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    if _fallas:
        print(f"\n\033[91m✗ {len(_fallas)} de {_ok + len(_fallas)} chequeos fallaron\033[0m")
        sys.exit(1)
    print(f"\n\033[92m✓ TODO OK — {_ok} chequeos pasaron\033[0m")


if __name__ == "__main__":
    main()
