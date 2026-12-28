#!/usr/bin/env python3
"""E2E: repetir "Cambiar dealer" no cuenta dos veces el rake. LOCAL, no toca prod.

Si se cae la conexión, el cambio puede quedar guardado aunque el cajero vea un
error. Antes, repetirlo cerraba el turno del entrante con el rake del saliente.

Cada caso se prueba, cuando aplica, con la página nueva (manda shift_id) y con
una pestaña de la versión anterior (no lo manda). No se detiene en la primera
falla: al final lista todas.

Requisitos: Docker Postgres :5433 arriba, SECRET_KEY y DATABASE_URL local.
Uso: python scripts/test_repetir_cambio_dealer.py
"""
import os
import pathlib
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

ROOT = pathlib.Path(__file__).resolve().parent.parent
PORT = 8037
BASE = f"http://127.0.0.1:{PORT}"
DB = ["docker", "exec", "-i", "poker_db", "psql", "-U", "poker_admin", "-d", "poker_treasury_db"]

for line in (ROOT / ".env").read_text().splitlines() if (ROOT / ".env").exists() else []:
    if "=" in line and not line.strip().startswith("#"):
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip("\"'"))
if not any(h in os.environ.get("DATABASE_URL", "") for h in ("@localhost:", "@127.0.0.1:")):
    sys.exit("DATABASE_URL no es local: esta prueba no corre contra otra base.")

sys.path.insert(0, str(ROOT))
from app import auth_utils  # noqa: E402

SUF = os.urandom(4).hex()
fallas = []
total = 0


def psql(sql):
    r = subprocess.run([*DB, "-qtA", "-F", "|", "-c", sql], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"psql falló: {r.stderr}\nSQL: {sql}")
    return r.stdout.strip()


def check(cond, m):
    global total
    total += 1
    print(f"  {'✓' if cond else '✗ FALLA:'} {m}")
    if not cond:
        fallas.append(m)


def crear_club(c, tag):
    email = f"repcambio-{tag}-{SUF}@rakeflow.local"
    r = c.post("/auth/register", json={"name": f"Club {tag}", "email": email,
                                       "password": "TestPass1234", "accept_terms": True})
    if r.status_code != 201:
        sys.exit(f"registro {r.status_code}: {r.text}")
    club, user = psql(f"SELECT c.id, u.id FROM clubs c JOIN users u ON u.club_id=c.id WHERE c.email='{email}'").split("|")
    auths = {"owner": token(user, club, "owner")}
    for rol in ("manager", "cashier", "dealer", "player"):
        uid = psql(f"INSERT INTO users (club_id,name,email,role,is_active,hashed_password) VALUES "
                   f"({club},'{rol}','{rol}-{email}','{rol.upper()}',true,'x') RETURNING id")
        auths[rol] = token(uid, club, rol)
    return int(club), auths


def token(uid, club, rol):
    t = auth_utils.create_access_token({"sub": f"u{uid}", "club_id": int(club), "user_id": int(uid), "role": rol})
    return {"Authorization": f"Bearer {t}"}


class Mesa:
    """Mesa nueva con Ana (5 %) sentada, más Beto (10 %) y Carla libres. $20.000/h."""

    def __init__(self, c, club, auths, rol="cashier", sentar=True):
        self.c, self.club, self.auths, self.h = c, club, auths, auths[rol]
        sx = os.urandom(3).hex()
        self.d = {n: int(psql(f"INSERT INTO dealers (club_id,name,hourly_rate_cop,rake_pct,is_active) VALUES "
                              f"({club},'{n} {sx}',20000,{pct},true) RETURNING id"))
                  for n, pct in (("Ana", 5), ("Beto", 10), ("Carla", 0))}
        self.nombres = {v: k for k, v in self.d.items()}
        self.sid = int(psql(f"INSERT INTO sessions (club_id,name,start_time,status) VALUES "
                            f"({club},'Mesa {sx}',now() at time zone 'utc','OPEN') RETURNING id"))
        if sentar:
            r = self.post("start", dealer_id=self.d["Ana"])
            assert r.status_code == 200, r.text

    def post(self, op, h=None, **body):
        # Conexión propia: los casos simultáneos la comparten entre hilos.
        return httpx.post(f"{BASE}/sessions/{self.sid}/dealer-shifts/{op}", headers=h or self.h, json=body, timeout=30)

    def cambiar(self, a, rake, turno=None, **kw):
        extra = {"shift_id": turno} if turno else {}
        return self.post("change", dealer_id=self.d[a], declared_rake=rake, **extra, **kw)

    def abierto(self):
        v = psql(f"SELECT id FROM dealer_shifts WHERE session_id={self.sid} AND end_time IS NULL")
        return int(v) if v else None

    def turnos(self):
        """[(dealer, rake, abierto)] en orden."""
        filas = psql(f"SELECT dealer_id, declared_rake, end_time IS NULL FROM dealer_shifts "
                     f"WHERE session_id={self.sid} ORDER BY id").splitlines()
        return [(self.nombres[int(d)], float(r) if r else None, a == "t") for d, r, a in (f.split("|") for f in filas)]

    def cambios_auditados(self):
        return int(psql(f"SELECT count(*) FROM audit_logs WHERE club_id={self.club} AND action='DEALER_SHIFT_CHANGE' "
                        f"AND (meta->>'session_id')::int={self.sid}"))

    def atras(self, minutos, turno):
        psql(f"UPDATE dealer_shifts SET start_time=start_time-interval '{minutos} minutes' WHERE id={turno}")

    def rake_vivo(self):
        return self.c.get(f"/sessions/{self.sid}/rake-summary", headers=self.auths["owner"]).json()["rake_total"]


BASE_OK = [("Ana", 400000, False), ("Beto", None, True)]


def sin_cambios(m, r, codigo, titulo):
    check(r.status_code == codigo, f"{titulo}: responde {codigo} (dio {r.status_code}: {r.text[:200]})")
    check(m.turnos() == BASE_OK and m.cambios_auditados() == 1,
          f"{titulo}: un solo cambio y un solo rake (quedó {m.turnos()})")


def dice(r, titulo, *textos):
    d = str(r.json().get("detail", "")) if r.status_code != 200 else ""
    check(all(t in d for t in textos) and "turno abierto en" not in d, f"{titulo}: el aviso lo explica ({d!r})")


def casos(c, club, auths, club2, auths2):
    for pagina in ("nueva", "anterior"):
        nueva = pagina == "nueva"
        print(f"\nPágina {pagina}")

        def base():
            m = Mesa(c, club, auths)
            ana = m.abierto()
            turno = ana if nueva else None
            assert m.cambiar("Beto", 400000, turno).status_code == 200
            return m, turno

        m, t = base()
        r = m.cambiar("Beto", 400000, t)
        sin_cambios(m, r, 200, "repetición idéntica")
        check(r.status_code == 200 and r.json()["id"] == m.abierto() and r.json()["dealer_name"].startswith("Beto"),
              "repetición idéntica: devuelve el turno de Beto")
        check(m.rake_vivo() == 400000, f"rake en vivo $400.000 (dio {m.rake_vivo()})")

        m, t = base()
        r = m.cambiar("Beto", 450000, t)
        sin_cambios(m, r, 409, "repetición con otro rake")
        dice(r, "repetición con otro rake", "$400.000", "$450.000", "Beto")

        # Beto sigue en otra mesa y el cajero usó "Asignar igual"; repite sin force.
        m, t = Mesa(c, club, auths), None
        otra = Mesa(c, club, auths, sentar=False)
        assert otra.post("start", dealer_id=m.d["Beto"]).status_code == 200
        t = m.abierto() if nueva else None
        r = m.cambiar("Beto", 400000, t)
        check(r.status_code == 409 and "turno abierto en" in r.json()["detail"], "dealer en otra mesa: sigue preguntando")
        assert m.cambiar("Beto", 400000, t, force=True).status_code == 200
        sin_cambios(m, m.cambiar("Beto", 400000, t), 200, "repetición tras \"Asignar igual\"")

        for n in (2, 10):
            m = Mesa(c, club, auths)
            t = m.abierto() if nueva else None
            with ThreadPoolExecutor(n) as ex:
                codigos = [r.status_code for r in ex.map(lambda _: m.cambiar("Beto", 400000, t), range(n))]
            check(codigos == [200] * n and m.turnos() == BASE_OK and m.cambios_auditados() == 1,
                  f"{n} envíos a la vez: todos responden bien y un solo cambio ({codigos}, {m.turnos()})")

        # Cambios legítimos: no se frenan aunque el rake sea igual o vuelva el mismo dealer.
        def seguidos(pasos):
            m = Mesa(c, club, auths)
            cods = [m.cambiar(a, rake, m.abierto() if nueva else None).status_code for a, rake in pasos]
            return m, cods

        m, cods = seguidos([("Beto", 400000), ("Carla", 400000)])
        check(cods == [200, 200] and m.rake_vivo() == 800000, f"dos cambios seguidos con el mismo rake ({cods}, {m.rake_vivo()})")
        m, cods = seguidos([("Beto", 100000), ("Ana", 100000), ("Beto", 100000)])
        check(cods == [200] * 3 and m.rake_vivo() == 300000, f"Ana, Beto, Ana, Beto seguidos ({cods}, {m.rake_vivo()})")

        # Declarar y terminar, como siempre.
        m = Mesa(c, club, auths)
        ex = {"shift_id": m.abierto()} if nueva else {}
        cods = [m.post(op, declared_rake=v, **ex).status_code
                for op, v in (("declare-rake", 100000), ("declare-rake", 150000), ("declare-rake", 150000), ("end", 200000))]
        check(cods == [200] * 4 and m.turnos() == [("Ana", 200000, False)], f"declarar, repetir y terminar ({cods}, {m.turnos()})")
        r = m.post("end", declared_rake=200000, **ex)
        check(r.status_code == 409 and m.turnos() == [("Ana", 200000, False)], "repetir \"Terminar\" no agrega nada")
        m = Mesa(c, club, auths)
        r = m.post("start", dealer_id=m.d["Ana"])
        check(r.status_code == 409 and len(m.turnos()) == 1, "repetir \"Iniciar\" no agrega nada")

    print("\nSolo página nueva: otra persona cambió la mesa")
    m = Mesa(c, club, auths)
    ana = m.abierto()
    m.cambiar("Beto", 400000)
    r = m.cambiar("Carla", 400000, ana)
    sin_cambios(m, r, 409, "repetir con otro dealer")
    dice(r, "repetir con otro dealer", "Ana", "$400.000", "Beto", "no se guardó")
    for op in ("end", "declare-rake"):
        r = m.post(op, declared_rake=400000, shift_id=ana)
        sin_cambios(m, r, 409, f"{op} sobre un turno que ya terminó")
        dice(r, op, "Ana", "Beto")
    check(m.cambiar("Carla", 50000, m.abierto()).status_code == 200, "con el turno al día sí pasa a Carla")

    m = Mesa(c, club, auths)
    ana = m.abierto()
    m.cambiar("Beto", 100000)
    m.cambiar("Ana", 100000)
    antes = m.turnos()
    r = m.cambiar("Beto", 100000, ana)
    check(r.status_code == 409 and m.turnos() == antes, "un turno anterior de la misma Ana no cierra el de ahora")

    m = Mesa(c, club, auths)
    ana = m.abierto()
    with ThreadPoolExecutor(2) as ex:
        cods = sorted(r.status_code for r in ex.map(lambda a: m.cambiar(a, 400000, ana), ("Beto", "Carla")))
    check(cods == [200, 409] and m.rake_vivo() == 400000, f"Beto y Carla a la vez: entra uno ({cods}, {m.rake_vivo()})")

    # "Terminar" y "Rake" que esperaban el turno de Ana mientras otro la cambiaba.
    # Se retiene el turno con un lock para que el cruce ocurra siempre.
    for op in ("end", "declare-rake"):
        for con_turno in (True, False):
            m = Mesa(c, club, auths)
            ana = m.abierto()
            extra = {"shift_id": ana} if con_turno else {}
            freno = subprocess.Popen([*DB, "-q", "-c", f"BEGIN; SELECT 1 FROM dealer_shifts WHERE id={ana} FOR UPDATE; "
                                      f"SELECT pg_sleep(1.5); COMMIT;"], stdout=subprocess.DEVNULL)
            time.sleep(0.5)
            with ThreadPoolExecutor(2) as ex:
                cambio = ex.submit(m.cambiar, "Beto", 400000, ana)
                time.sleep(0.4)
                r = ex.submit(m.post, op, declared_rake=400000, **extra).result()
                cambio = cambio.result()
            freno.wait()
            titulo = f"cambio y {op} a la vez, página {'nueva' if con_turno else 'anterior'}"
            check(cambio.status_code == 200, f"{titulo}: el cambio se guarda")
            sin_cambios(m, r, 409, titulo)
            dice(r, titulo, "Ahora está Beto" if con_turno else "acaba de cambiar")

    print("\nCierre de mesa después de repetir")
    # Ana 2 h ($400.000), Beto 2 h ($200.000), Ana 2 h (el resto de $1.000.000).
    m = Mesa(c, club, auths)
    ana = m.abierto()
    m.cambiar("Beto", 400000)
    m.cambiar("Beto", 400000)  # la repetición, desde una pestaña anterior
    m.cambiar("Ana", 200000)
    psql(f"UPDATE sessions SET start_time=start_time-interval '6 hours' WHERE id={m.sid}")
    ids = [int(x) for x in psql(f"SELECT id FROM dealer_shifts WHERE session_id={m.sid} ORDER BY id").splitlines()]
    for i in ids:
        m.atras(120, i)
    r = c.post(f"/sessions/{m.sid}/close", headers=auths["owner"], json={"declared_rake_cash": 1000000, "force_close": True})
    pago = {}
    for d in r.json().get("dealers_report", []):
        pago[d["dealer_name"].split()[0]] = pago.get(d["dealer_name"].split()[0], 0) + d["payment"]
    check(r.status_code == 200 and pago == {"Ana": 120000, "Beto": 60000} and r.json()["net_rake"] == 820000,
          f"Ana $120.000, Beto $60.000 y neto $820.000 (dio {pago}, {r.json().get('net_rake')})")

    print("\nClubes y roles")
    m, ajena = Mesa(c, club, auths), Mesa(c, club2, auths2)
    otra = Mesa(c, club, auths)
    for turno, de in ((ajena.abierto(), "otro club"), (otra.abierto(), "otra mesa")):
        cods = [m.cambiar("Beto", 1000, turno), m.post("end", declared_rake=1000, shift_id=turno),
                m.post("declare-rake", declared_rake=1000, shift_id=turno)]
        check(all(r.status_code == 409 and "El turno de" not in r.text for r in cods)
              and m.turnos() == [("Ana", None, True)], f"turno de {de}: 409 y no muestra nada de ese turno")
    check(ajena.turnos() == [("Ana", None, True)], "la mesa del otro club queda igual")
    cods = [ajena.post(op, h=auths["owner"], dealer_id=m.d["Beto"], declared_rake=1000, shift_id=ajena.abierto()).status_code
            for op in ("change", "end", "declare-rake")]
    check(cods == [404] * 3, f"mesa de otro club: 404 ({cods})")
    for rol in ("owner", "manager", "cashier"):
        x = Mesa(c, club, auths, rol)
        check(x.cambiar("Beto", 1000, x.abierto()).status_code == 200, f"{rol} puede cambiar dealer")
    cods = [m.post("change", h=auths[r], dealer_id=m.d["Beto"], declared_rake=1000).status_code for r in ("dealer", "player")]
    check(cods == [403, 403], f"dealer y jugador no pueden ({cods})")


def main():
    log = open("/tmp/test_repetir_cambio_dealer.log", "w")
    proc = subprocess.Popen([str(ROOT / "venv/bin/uvicorn"), "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
                            cwd=ROOT, env={**os.environ}, stdout=log, stderr=subprocess.STDOUT)
    try:
        for _ in range(60):
            try:
                if httpx.get(f"{BASE}/", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.5)
        else:
            sys.exit("el backend no levantó: ver /tmp/test_repetir_cambio_dealer.log")
        with httpx.Client(base_url=BASE, timeout=30) as c:
            casos(c, *crear_club(c, "uno"), *crear_club(c, "dos"))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    print(f"\n{total - len(fallas)} de {total} comprobaciones pasaron")
    if fallas:
        sys.exit("Fallaron:\n- " + "\n- ".join(fallas))


if __name__ == "__main__":
    main()
