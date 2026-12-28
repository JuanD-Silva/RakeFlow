#!/usr/bin/env python3
"""E2E de la meta del mes en el reparto semanal. LOCAL, con datos inventados; no toca prod.

Dos errores le mostraban a los socios plata que era de la meta:
  - una semana que cruza de mes solo usaba la meta del mes en que empieza;
  - lo ya cubierto se medía con rake bruto, sin restar dealers ni cortesías.
Regla: cada mes aparta su propia meta y las semanas (partidas por mes) suman lo que dice la vista Mensual.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_meta_semanal.py
"""
import asyncio
import os
import pathlib
import random
import socket
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

import asyncpg
import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8029
BASE = f"http://127.0.0.1:{PORT}"
EMAIL = "meta-semanal@rakeflow.local"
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


def consultar(c, desde, hasta):
    r = c.get("/stats/weekly-distribution", params={"start_date": str(desde), "end_date": str(hasta)})
    assert r.status_code == 200 and "distribution" in r.json(), r.text
    d = r.json()
    por_tipo = {}
    for x in d["distribution"]:
        por_tipo[x["type"]] = por_tipo.get(x["type"], 0) + x["total"]
    return d, por_tipo.get("META", 0), por_tipo.get("PARTNER", 0) + por_tipo.get("FUND", 0)


def espera(c, desde, hasta, meta, socios, titulo):
    d, m, s = consultar(c, desde, hasta)
    check((m, s) == (meta, socios), f"{titulo}: meta {m:,}, socios {s:,} (esperado {meta:,} y {socios:,})")
    check(m + s == max(0, d["net_week"]), f"{titulo}: lo repartido suma el neto ({d['net_week']:,})")
    lineas = sum(x["type"] == "META" for x in d["distribution"])
    check(lineas == (1 if meta else 0), f"{titulo}: {lineas} línea(s) de meta")


def titulo(t):
    print(f"\n\033[1m{t}\033[0m")


def casos(c, club):
    # La meta puede venir de la pantalla de reglas (QUOTA) o del asistente inicial (FIXED).
    for tipo in ("QUOTA", "FIXED"):
        titulo(f"{tipo}: semana que cruza de mes, diciembre ya cubierto")
        limpiar(club)
        if tipo == "QUOTA":
            reglas(c)
        else:
            r = c.post("/config/initial-setup", json={
                "monthly_goal": META, "partners": [{"name": "Socio", "percentage": 100}]})
            assert r.status_code == 200, r.text
        mesa(club, "2026-12-15", 1_000_000)
        mesa(club, "2026-12-30", 300_000)
        mesa(club, "2027-01-02", 500_000)
        mesa(club, "2027-01-06", 600_000)
        espera(c, "2026-12-28", "2027-01-03", 400_000, 400_000, "semana del cruce")
        espera(c, "2026-12-28", "2026-12-31", 0, 300_000, "sus días de diciembre")
        espera(c, "2027-01-01", "2027-01-03", 400_000, 100_000, "sus días de enero")
        espera(c, "2027-01-04", "2027-01-10", 0, 600_000, "semana siguiente")
        espera(c, "2027-01-01", "2027-01-31", 400_000, 700_000, "enero mensual")

        titulo(f"{tipo}: gastos del mes antes de la semana")
        for que, gasto in (("dealers", {"dealers": 200_000}), ("cortesías", {"cortesias": 200_000}),
                           ("ambos", {"dealers": 150_000, "cortesias": 50_000})):
            limpiar(club)
            mesa(club, "2027-03-02", 400_000, **gasto)
            mesa(club, "2027-03-09", 500_000)
            espera(c, "2027-03-01", "2027-03-07", 200_000, 0, f"{que}, 1ª semana")
            espera(c, "2027-03-08", "2027-03-14", 200_000, 300_000, f"{que}, 2ª semana")
            espera(c, "2027-03-01", "2027-03-31", 400_000, 300_000, f"{que}, marzo mensual")

    reglas(c)
    titulo("Semana que cruza de mes con las dos metas pendientes")
    limpiar(club)
    mesa(club, "2026-12-15", 100_000)
    mesa(club, "2026-12-30", 200_000)
    mesa(club, "2027-01-02", 500_000)
    espera(c, "2026-12-28", "2027-01-03", 600_000, 100_000, "semana del cruce")

    titulo("Torneo con dealers, vista diaria")
    limpiar(club)
    torneo(club, "2027-03-10", 300_000, 60_000)
    mesa(club, "2027-03-11", 500_000)
    espera(c, "2027-03-10", "2027-03-10", 240_000, 0, "día del torneo")
    espera(c, "2027-03-11", "2027-03-11", 160_000, 340_000, "día siguiente")
    espera(c, "2027-03-01", "2027-03-31", 400_000, 340_000, "marzo mensual")

    titulo("Enero solo con un torneo en la semana del cruce")
    limpiar(club)
    mesa(club, "2026-12-15", 1_000_000)
    torneo(club, "2027-01-02", 500_000, 60_000)
    espera(c, "2026-12-28", "2027-01-03", 400_000, 40_000, "semana del cruce")

    titulo("Cierre en el último segundo del día anterior")
    limpiar(club)
    mesa(club, datetime(2027, 3, 14, 23, 59, 59, 500_000), 300_000)
    mesa(club, "2027-03-15", 500_000)
    espera(c, "2027-03-15", "2027-03-21", 100_000, 400_000, "semana siguiente")

    titulo("Rangos largos")
    limpiar(club)
    for dia, rake in (("2027-01-15", 500_000), ("2027-02-15", 300_000), ("2027-03-15", 1_000_000)):
        mesa(club, dia, rake)
    espera(c, "2027-01-01", "2027-03-31", 1_100_000, 700_000, "trimestre")
    inicio = time.monotonic()
    espera(c, "2020-01-01", "2099-12-31", 1_100_000, 700_000, "80 años")
    check(time.monotonic() - inicio < 5, "80 años responde en menos de 5 segundos")

    titulo("Semanas con pérdida: no reparten y nunca se reparte más que el neto")
    limpiar(club)
    mesa(club, "2027-03-02", 100_000, dealers=200_000)
    mesa(club, "2027-03-09", 500_000)
    espera(c, "2027-03-01", "2027-03-07", 0, 0, "semana en pérdida")
    espera(c, "2027-03-08", "2027-03-14", 400_000, 100_000, "semana siguiente")
    limpiar(club)
    mesa(club, "2026-12-15", 1_000_000)
    mesa(club, "2026-12-30", 0, dealers=100_000)
    mesa(club, "2027-01-02", 300_000)
    espera(c, "2026-12-28", "2027-01-03", 200_000, 0, "cruce con diciembre en pérdida")

    titulo("Sin meta, meta en 0 y sin actividad")
    limpiar(club)
    mesa(club, "2026-12-30", 300_000)
    mesa(club, "2027-01-02", 500_000)
    for nombre, kw in (("sin meta", {"meta": None}), ("meta en 0", {"meta": 0}),
                       ("sin meta ni socios", {"meta": None, "socio": False})):
        reglas(c, **kw)
        espera(c, "2026-12-28", "2027-01-03", 0, 800_000, nombre)
    reglas(c)
    d, _, _ = consultar(c, "2025-05-05", "2025-05-11")
    check(d["distribution"] == [] and d["total_week"] == 0, "un rango sin actividad sale vacío")

    titulo("Cuadre: semanas partidas por mes y días suman lo que dice la Mensual")
    azar = random.Random(7)
    limpiar(club)
    dia, fin = date(2026, 12, 1), date(2027, 2, 28)
    while dia <= fin:
        if azar.random() < 0.6:
            rake = azar.randrange(20, 120) * 1_000
            mesa(club, dia, rake, dealers=rake // 4, cortesias=azar.choice((0, 2_000)))
        dia += timedelta(days=1)
    for desde, hasta in ((date(2026, 12, 1), date(2026, 12, 31)), (date(2027, 1, 1), date(2027, 1, 31)),
                         (date(2027, 2, 1), date(2027, 2, 28))):
        _, meta, socios = consultar(c, desde, hasta)
        for nombre, paso in (("semanas", 7), ("días", 1)):
            suma_m = suma_s = 0
            ini = desde
            while ini <= hasta:
                corte = ini + timedelta(days=6 - ini.weekday()) if paso == 7 else ini
                _, m, s = consultar(c, ini, min(corte, hasta))
                suma_m, suma_s, ini = suma_m + m, suma_s + s, corte + timedelta(days=1)
            check((suma_m, suma_s) == (meta, socios) and meta == META,
                  f"{desde:%m/%Y}, {nombre}: meta {suma_m:,} y socios {suma_s:,}; mensual {meta:,} y {socios:,}")
    # Las semanas completas, sin partir: las que cruzan de mes suman los dos meses.
    total = [0, 0]
    ini = date(2026, 11, 30)
    while ini <= fin:
        _, m, s = consultar(c, ini, ini + timedelta(days=6))
        total, ini = [total[0] + m, total[1] + s], ini + timedelta(days=7)
    _, m, s = consultar(c, date(2026, 12, 1), fin)
    check(total == [m, s] and m == 3 * META, f"13 semanas completas {total} = los tres meses {[m, s]}")


def acceso(c, club, uid):
    titulo("Otro club y roles")
    limpiar(club)
    mesa(club, "2026-12-30", 300_000)
    mesa(club, "2027-01-02", 500_000)
    otro = sql("""INSERT INTO clubs (name, email, hashed_password)
                  VALUES ('Otro club inventado', 'otro-semanal@rakeflow.local', 'x') RETURNING id""")[0]["id"]
    for dia in ("2026-12-15", "2026-12-30", "2027-01-02"):
        mesa(otro, dia, 5_000_000, dealers=1_000_000)
    torneo(otro, "2026-12-16", 5_000_000, 60_000)
    espera(c, "2026-12-28", "2027-01-03", 700_000, 100_000, "la actividad de otro club no cambia nada")
    for rol, codigo in (("MANAGER", 200), ("CASHIER", 403)):
        sql("UPDATE users SET role=$2::text::userrole WHERE id=$1", uid, rol)
        r = c.get("/stats/weekly-distribution", params={"start_date": "2026-12-28", "end_date": "2027-01-03"})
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
            "name": "Club Meta Semanal", "email": EMAIL, "password": PW, "accept_terms": True})
        if r.status_code != 201:
            sys.exit(f"register {r.status_code}: {r.text}\nEste script necesita una base donde {EMAIL} no exista.")
        club = r.json()["club_id"]
        uid = sql("SELECT id FROM users WHERE club_id=$1 AND role='OWNER' ORDER BY id LIMIT 1", club)[0]["id"]
        token = auth_utils.create_access_token({"sub": f"u{uid}", "club_id": club, "user_id": uid, "role": "owner"})
        with httpx.Client(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            casos(c, club)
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
