#!/usr/bin/env python3
"""Crear un dealer debe enviar TODAS las tarifas escritas. Sin base, sin backend y sin red.

dealerService.create descartaba la tarifa por hora de torneo: el dealer quedaba en $0 y sus
turnos de torneo se pagaban en $0. El backend sí la guarda, así que una prueba de API no lo
ve. El frontend no tiene corredor de pruebas; en vez de instalar uno, esto ejecuta con Node
(sin npm install) el services.js REAL y solo cambia axios por un doble que anota lo enviado.

Requisito: node. Uso: python scripts/test_tarifa_torneo_dealer.py
"""
import json
import pathlib
import subprocess
import sys

SERVICIOS = pathlib.Path(__file__).resolve().parent.parent / "poker-frontend/src/api/services.js"
IMPORT_AXIOS = "import api, { publicApi } from './axios';"

# (caso, lo que pasa la pantalla, lo que debe recibir POST /dealers/)
CASOS = [
    ("Reglas: con tarifa de torneo",
     {"name": "Dealer Prueba", "hourly_rate_cop": 20000, "rake_pct": 10, "tournament_hourly_rate_cop": 25000},
     {"name": "Dealer Prueba", "phone": None, "hourly_rate_cop": 20000, "rake_pct": 10, "tournament_hourly_rate_cop": 25000}),
    ("Reglas: solo dealea torneos",
     {"name": "Dealer Prueba", "hourly_rate_cop": 0, "rake_pct": 0, "tournament_hourly_rate_cop": 25000},
     {"name": "Dealer Prueba", "phone": None, "hourly_rate_cop": 0, "rake_pct": 0, "tournament_hourly_rate_cop": 25000}),
    ("Reglas: campo de torneo vacío",
     {"name": "Dealer Prueba", "hourly_rate_cop": 20000, "rake_pct": 10, "tournament_hourly_rate_cop": 0},
     {"name": "Dealer Prueba", "phone": None, "hourly_rate_cop": 20000, "rake_pct": 10, "tournament_hourly_rate_cop": 0}),
    ("Mesa cash: su formulario no pide tarifa de torneo",
     {"name": "Dealer Prueba", "hourly_rate_cop": 20000, "rake_pct": 10},
     {"name": "Dealer Prueba", "phone": None, "hourly_rate_cop": 20000, "rake_pct": 10, "tournament_hourly_rate_cop": 0}),
]

JS = """
const enviados = [];
globalThis.apiDePrueba = { post: async (url, body) => { enviados.push([url, body]); return { data: {} }; } };
let codigo = '';
for await (const parte of process.stdin) codigo += parte;
const { dealerService } = await import('data:text/javascript,' + encodeURIComponent(codigo));
for (const datos of JSON.parse(process.argv[1])) await dealerService.create(datos);
console.log(JSON.stringify(enviados));
"""

codigo = SERVICIOS.read_text()
if codigo.count(IMPORT_AXIOS) != 1:
    sys.exit(f"services.js ya no importa axios con {IMPORT_AXIOS!r}: ajusta esta prueba")
r = subprocess.run(["node", "--input-type=module", "-e", JS, json.dumps([datos for _, datos, _ in CASOS])],
                   input=codigo.replace(IMPORT_AXIOS, "const api = globalThis.apiDePrueba, publicApi = api;"),
                   capture_output=True, text=True, timeout=60)
if r.returncode != 0:
    sys.exit(r.stderr)

fallas = 0
for (caso, _, esperado), (url, enviado) in zip(CASOS, json.loads(r.stdout), strict=True):
    ok = url == "/dealers/" and enviado == esperado
    fallas += not ok
    print(f"  {'✓' if ok else '✗'} {caso}" + ("" if ok else f"\n      envió    {enviado}\n      esperado {esperado}"))

print(f"\n{f'FALLA: {fallas}' if fallas else 'TODO OK'}")
sys.exit(1 if fallas else 0)
