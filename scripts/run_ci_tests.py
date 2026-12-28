#!/usr/bin/env python3
"""Corre las pruebas de scripts/ contra una base TEMPORAL. Lo usa .github/workflows/tests.yml.

BORRA y recrea la base local `poker_treasury_db` del contenedor `poker_db` antes de
cada script, así ninguno depende de lo que dejó el anterior. Por eso fuera de CI
exige --borrar-base-local (tu base local puede ser un clon con datos reales).

Nunca habla con producción: la conexión es fija a localhost:5433 y las
credenciales externas (Wompi, Twilio, Resend, Sentry) se vacían.

Todo test_*.py / e2e_*.py debe estar en una de las listas de abajo; si agregas un
script y no lo anotas, la corrida falla en vez de ignorarlo.

Uso: venv/bin/python scripts/run_ci_tests.py --borrar-base-local [script.py ...]
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
PY = str(ROOT / "venv/bin/python")
CONTAINER, DB_USER, DB_NAME = "poker_db", "poker_admin", "poker_treasury_db"
TEMPLATE = "ci_plantilla"
DATABASE_URL = f"postgresql://{DB_USER}:secure_password@localhost:5433/{DB_NAME}"
TIMEOUT_S = 180
# La migración siguiente ya da por hecha la tabla tournaments (ver esquema_previo_ci.sql).
REV_ANTES_DE_TORNEOS = "6d5341ac6e47"

# Sin base, o levantan su propio backend.
AUTONOMOS = [
    "test_meta_mensual_cierre.py", "test_editar_montos.py",
    "test_phone_verify.py", "test_pr5_vip.py", "test_push_service.py", "test_push_triggers.py",
    "test_rebalance_min5.py", "test_reto_escalonado.py",
    "test_repetir_cambio_dealer.py",
    "test_adoption_funnel.py", "test_auto_seat.py", "test_declare_rake.py", "test_details_bonus.py",
    "test_pr11_highlight.py", "test_pr8_retention.py", "test_rate_limit_ip.py", "test_security_hotfix.py",
    "test_self_register.py", "test_session_dealer_payments.py", "test_session_rake_summary.py",
    "test_subscription_ledger.py", "test_tournament_seating.py", "test_verify_flow.py",
    "test_reparto_socios.py", "test_jackpot_simultaneo.py", "test_meta_semanal.py",
    "e2e_delete_torneo.py", "e2e_preinscripcion.py",
]
# Esperan un backend ya corriendo en :8010.
CON_BACKEND = [
    "e2e_club_info_tables.py", "e2e_jackpot_publico.py", "e2e_multi_cuenta.py", "e2e_players_insights.py",
    "e2e_push.py", "e2e_push_triggers.py", "e2e_reto_escalonado.py",
    "e2e_cambio_cuenta.py",
    "e2e_sesion_tras_cambio_clave.py",
]
# No se automatizan: se informan en cada corrida con su motivo.
EXCLUIDOS = {
    "test_recurring_billing.py": "cobra en el sandbox real de Wompi: necesita claves (.env.sandbox) y red externa",
}
# Datos previos que necesita algún script.
SEMILLAS = {"test_pr11_highlight.py": "seed_ci_highlight.sql"}


def psql(sql, db="postgres"):
    subprocess.run(["docker", "exec", "-i", CONTAINER, "psql", "-U", DB_USER, "-d", db,
                    "-v", "ON_ERROR_STOP=1", "-q", "-o", "/dev/null"],
                   input=sql, text=True, check=True)


def entorno():
    env = {**os.environ, "DATABASE_URL": DATABASE_URL, "E2E_DATABASE_URL": DATABASE_URL,
           "SECRET_KEY": "solo-para-pruebas", "INTERNAL_CRON_TOKEN": "solo-para-pruebas",
           "PYTHONUNBUFFERED": "1"}
    # Vacías y no ausentes: así un .env local no las vuelve a definir.
    for k in ("WOMPI_PUBLIC_KEY", "WOMPI_PRIVATE_KEY", "WOMPI_INTEGRITY_KEY", "WOMPI_EVENTS_KEY",
              "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_VERIFY_SERVICE_SID",
              "RESEND_API_KEY", "SENTRY_DSN"):
        env[k] = ""
    # Claves de Web Push de un solo uso.
    claves = subprocess.run([PY, str(SCRIPTS / "generate_vapid_keys.py")],
                            capture_output=True, text=True, check=True).stdout
    env.update(line.split("=", 1) for line in claves.splitlines() if line.startswith("VAPID_"))
    return env


def crear_plantilla(env):
    """Esquema con TODAS las migraciones, como producción: si una migración nueva falla, falla la corrida."""
    psql(f"DROP DATABASE IF EXISTS {TEMPLATE} WITH (FORCE);")
    psql(f"CREATE DATABASE {TEMPLATE};")
    env = {**env, "DATABASE_URL": DATABASE_URL.replace(DB_NAME, TEMPLATE)}

    def migrar(revision):
        r = subprocess.run([PY, "-m", "alembic", "upgrade", revision], cwd=ROOT, env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if r.returncode != 0:
            sys.exit(f"{r.stdout}\n::error title=Migraciones::alembic upgrade {revision} falló")

    migrar(REV_ANTES_DE_TORNEOS)
    psql((SCRIPTS / "esquema_previo_ci.sql").read_text(), TEMPLATE)
    migrar("head")


def base_limpia(script):
    psql(f"DROP DATABASE IF EXISTS {DB_NAME} WITH (FORCE);")
    psql(f"CREATE DATABASE {DB_NAME} TEMPLATE {TEMPLATE};")
    if script in SEMILLAS:
        psql((SCRIPTS / SEMILLAS[script]).read_text(), DB_NAME)


def levantar_backend(env, log):
    proc = subprocess.Popen([str(ROOT / "venv/bin/uvicorn"), "app.main:app", "--host", "127.0.0.1", "--port", "8010"],
                            cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
    for _ in range(60):
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen("http://127.0.0.1:8010/", timeout=2):
                return proc
        except OSError:
            time.sleep(0.5)
    parar(proc)
    return None


def parar(proc):
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def correr(script, env):
    """Devuelve (pasó, segundos, salida)."""
    inicio = time.monotonic()
    base_limpia(script)
    log_path = pathlib.Path(tempfile.gettempdir()) / "backend-ci.log"
    backend = None
    with open(log_path, "w") as log:
        try:
            if script in CON_BACKEND:
                backend = levantar_backend(env, log)
                if backend is None:
                    return False, time.monotonic() - inicio, "El backend no levantó.\n" + log_path.read_text()[-5000:]
            r = subprocess.run([PY, str(SCRIPTS / script)], cwd=ROOT, env=env, timeout=TIMEOUT_S,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            paso, salida = r.returncode == 0, r.stdout
        except subprocess.TimeoutExpired as e:
            paso, salida = False, (e.stdout or b"").decode(errors="replace") + f"\nNo terminó en {TIMEOUT_S} s."
        finally:
            if backend:
                parar(backend)
    if not paso and script in CON_BACKEND:
        salida += "\n--- log del backend (final) ---\n" + log_path.read_text()[-5000:]
    return paso, time.monotonic() - inicio, salida


def main():
    args = [a for a in sys.argv[1:] if a != "--borrar-base-local"]
    if os.environ.get("CI") != "true" and "--borrar-base-local" not in sys.argv:
        sys.exit(f"Esto BORRA la base local {DB_NAME}. Si estás de acuerdo, agrega --borrar-base-local.")

    anotados = AUTONOMOS + CON_BACKEND + list(EXCLUIDOS)
    existentes = {p.name for patron in ("test_*.py", "e2e_*.py") for p in SCRIPTS.glob(patron)}
    if existentes != set(anotados):
        sys.exit("Las listas de run_ci_tests.py no coinciden con scripts/: "
                 f"{sorted(existentes.symmetric_difference(anotados))}")
    if set(args) - set(AUTONOMOS + CON_BACKEND):
        sys.exit(f"No se pueden correr: {sorted(set(args) - set(AUTONOMOS + CON_BACKEND))}")

    (ROOT / ".env").touch()  # test_subscription_ledger.py exige que exista
    env = entorno()
    crear_plantilla(env)
    filas, fallidos = [], []
    for script in args or AUTONOMOS + CON_BACKEND:
        paso, seg, salida = correr(script, env)
        filas.append(f"| `{script}` | {'✅ pasó' if paso else '❌ falló'} | {seg:.0f} s |")
        print(f"::group::{'OK   ' if paso else 'FALLA'} {script} ({seg:.0f} s)\n{salida}\n::endgroup::", flush=True)
        if not paso:
            fallidos.append(script)
            print(f"::error title=Falló {script}::Detalle en el grupo de arriba", flush=True)

    resumen = [f"## Pruebas: {len(filas) - len(fallidos)} de {len(filas)} scripts pasaron", "",
               "| Script | Resultado | Duración |", "|---|---|---|", *filas, "",
               "### No automatizados", *(f"- `{s}`: {motivo}" for s, motivo in EXCLUIDOS.items())]
    print("\n".join(resumen))
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write("\n".join(resumen) + "\n")
    sys.exit(1 if fallidos else 0)


if __name__ == "__main__":
    main()
