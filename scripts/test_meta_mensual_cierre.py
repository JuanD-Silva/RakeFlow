#!/usr/bin/env python3
"""E2E de la "Meta Mensual" (QUOTA) en el cierre de mesa. LOCAL, con datos inventados; no toca prod.

El cierre ignoraba las reglas QUOTA y le daba esa plata a los socios, mientras que
el reparto semanal sí las descontaba. La meta se acumula en el mes y al llenarse para.

Requisitos: DATABASE_URL apuntando a una base local y SECRET_KEY.
Uso: python scripts/test_meta_mensual_cierre.py
"""
import asyncio
import os
import pathlib
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

import asyncpg
import httpx
from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8028
BASE = f"http://127.0.0.1:{PORT}"
EMAIL = "meta-mensual@rakeflow.local"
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


def limpiar(club):
    sql("DELETE FROM financial_distributions WHERE session_id IN (SELECT id FROM sessions WHERE club_id=$1)", club)
    sql("DELETE FROM sessions WHERE club_id=$1", club)


def regla(nombre, tipo, valor, prioridad):
    return {"name": nombre, "rule_type": tipo, "value": valor, "priority": prioridad}


def guardar_reglas(c, *reglas):
    r = c.post("/config/distribution", json=list(reglas))
    assert r.status_code == 200, r.text


def cerrar(c, rake, esperado, meta, titulo):
    """Cierra una mesa y revisa las líneas del recibo, los totales y que todo sume el rake."""
    r = c.post("/sessions/", json={"name": "Mesa meta"})
    assert r.status_code in (200, 201), r.text
    sid = r.json()["id"]
    r = c.post(f"/sessions/{sid}/close", json={"declared_rake_cash": rake, "force_close": True})
    assert r.status_code == 200, r.text
    d = r.json()
    lineas = {x["name"]: round(x["amount"], 2) for x in d["distributions"]}
    check(lineas == esperado, f"{titulo}: {lineas} (esperado {esperado})")
    check(d["debt_payment"] == meta and d["partner_profit"] == rake - meta,
          f"{titulo}: meta {d['debt_payment']:.0f}, socios {d['partner_profit']:.0f}")
    check(abs(sum(lineas.values()) - rake) < 0.01, f"{titulo}: el cierre reparte exactamente el rake")
    return sid


def semanal(c, esperado):
    r = c.get("/stats/weekly-distribution", params={"start_date": "2020-01-01", "end_date": "2099-12-31"})
    assert r.status_code == 200 and "distribution" in r.json(), r.text
    d = {x["name"]: x["total"] for x in r.json()["distribution"]}
    check(d == esperado, f"el reparto semanal da lo mismo: {d}")


def casos(c, club):
    socios = regla("Socios", "PERCENTAGE", 100, 2)

    print("\n\033[1mClub recién registrado (reglas que crea el registro)\033[0m")
    esperado = {"Caja (Gastos Fijos)": 400_000, "Utilidad Socios": 600_000}
    cerrar(c, 1_000_000, esperado, 400_000, "cierre")
    # El semanal lee la regla 1.00 del registro como 1 %: es el error del PR #171, aquí solo se mira la meta.
    r = c.get("/stats/weekly-distribution", params={"start_date": "2020-01-01", "end_date": "2099-12-31"})
    meta = [x["total"] for x in r.json()["distribution"] if x["type"] == "META"]
    check(meta == [400_000], f"el semanal descuenta la misma meta: {meta}")

    # Meta Mensual y Monto Fijo comparten la lógica: el asistente inicial guarda su meta como FIXED.
    for tipo in ("QUOTA", "FIXED"):
        print(f"\n\033[1m{tipo}: se acumula entre cierres y se detiene al llenarse\033[0m")
        limpiar(club)
        guardar_reglas(c, regla("Arriendo", tipo, 400_000, 1), socios)
        cerrar(c, 250_000, {"Arriendo": 250_000}, 250_000, "1er cierre")
        cerrar(c, 250_000, {"Arriendo": 150_000, "Socios": 100_000}, 150_000, "2º cierre")
        cerrar(c, 250_000, {"Socios": 250_000}, 0, "3er cierre")
        semanal(c, {"Arriendo": 400_000, "Socios": 350_000})

    print("\n\033[1mLo abonado en un mes anterior no cuenta\033[0m")
    limpiar(club)
    guardar_reglas(c, regla("Arriendo", "QUOTA", 400_000, 1), socios)
    sid = cerrar(c, 500_000, {"Arriendo": 400_000, "Socios": 100_000}, 400_000, "mes pasado")
    sql("UPDATE sessions SET end_time = end_time - interval '40 days' WHERE id=$1", sid)
    cerrar(c, 500_000, {"Arriendo": 400_000, "Socios": 100_000}, 400_000, "este mes")

    print("\n\033[1mMeta en 0\033[0m")
    limpiar(club)
    guardar_reglas(c, regla("Arriendo", "QUOTA", 0, 1), socios)
    cerrar(c, 500_000, {"Socios": 500_000}, 0, "cierre")

    print("\n\033[1mDos metas y dos socios\033[0m")
    limpiar(club)
    guardar_reglas(c, regla("Arriendo", "QUOTA", 100_000, 1), regla("Deuda", "QUOTA", 200_000, 2),
                   regla("Ana", "PERCENTAGE", 40, 3), regla("Beto", "PERCENTAGE", 60, 3))
    cerrar(c, 1_000_000, {"Arriendo": 100_000, "Deuda": 200_000, "Ana": 280_000, "Beto": 420_000}, 300_000, "cierre")

    print("\n\033[1mEl rake de torneos del mes cubre la meta antes que el cash\033[0m")
    limpiar(club)
    guardar_reglas(c, regla("Arriendo", "QUOTA", 400_000, 1), socios)
    tid = sql("""INSERT INTO tournaments (club_id, name, status, start_time, end_time, buyin_amount, rake_percentage,
                   rebuy_price, double_rebuy_price, addon_price, double_addon_price)
                 VALUES ($1, 'Torneo meta', 'COMPLETED', (now() at time zone 'utc'), (now() at time zone 'utc'),
                   1500000, 10, 0, 0, 0, 0) RETURNING id""", club)[0]["id"]
    pid = sql("INSERT INTO players (club_id, name) VALUES ($1, 'Jugador inventado') RETURNING id", club)[0]["id"]
    sql("INSERT INTO tournament_players (tournament_id, player_id, status, entries_count) VALUES ($1, $2, 'ACTIVE', 1)",
        tid, pid)
    # Rake del torneo: 150.000; a la meta le faltan 250.000.
    cerrar(c, 1_000_000, {"Arriendo": 250_000, "Socios": 750_000}, 250_000, "cierre")
    sql("DELETE FROM tournament_players WHERE tournament_id=$1", tid)
    sql("DELETE FROM tournaments WHERE id=$1", tid)
    sql("DELETE FROM players WHERE id=$1", pid)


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
            "name": "Club Meta", "email": EMAIL, "password": PW, "accept_terms": True})
        if r.status_code != 201:
            sys.exit(f"register {r.status_code}: {r.text}\nEste script necesita una base donde {EMAIL} no exista.")
        club = r.json()["club_id"]
        uid = sql("SELECT id FROM users WHERE club_id=$1 AND role='OWNER' ORDER BY id LIMIT 1", club)[0]["id"]
        token = auth_utils.create_access_token({"sub": f"u{uid}", "club_id": club, "user_id": uid, "role": "owner"})
        with httpx.Client(base_url=BASE, timeout=30, headers={"Authorization": f"Bearer {token}"}) as c:
            casos(c, club)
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
