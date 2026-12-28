#!/usr/bin/env python3
"""Corregir el primer dígito de un precio al crear un torneo no puede dejar $3. Sin base, sin backend y sin red.

El formulario quitaba los ceros de la izquierda en cada tecla: al borrar el 2 de 200000 quedaba
"0", y al escribir 3 el torneo se creaba con precio $3, sin aviso. El frontend no tiene corredor
de pruebas; en vez de instalar uno, esto ejecuta con Node (sin npm install) la MISMA función que
limpia lo escrito en CreateTournamentForm.jsx, y revisa que los campos la usen.

Requisito: node. Uso: python scripts/test_precios_crear_torneo.py
"""
import json
import pathlib
import re
import subprocess
import sys

FORM = pathlib.Path(__file__).resolve().parent.parent / "poker-frontend/src/components/CreateTournamentForm.jsx"

# Lo que había, el dígito que reemplaza al primero -> lo que se guarda.
PRIMER_DIGITO = [("200000", "3", 300000), ("1000000", "3", 3000000), ("105000", "2", 205000),
                 ("20000", "3", 30000), ("50", "4", 40)]
# Lo que se escribe o se pega -> lo que se guarda.
ESCRITO = {"200000": 200000, "0200000": 200000, "abc200.000": 200000, "$ 1.500.000": 1500000, "": 0, "0": 0}

PRECIOS = ["buyin", "tip", "rebuy", "doubleRebuy", "addon", "doubleAddon"]
FICHAS = ["tipChips", "rebuyChips", "doubleRebuyChips", "addonChips", "doubleAddonChips"]

JS = """
const [primero, escrito] = JSON.parse(process.argv[1]);
const tecla = (texto) => [...texto].reduce((campo, c) => digitsOnly(campo + c), '');
console.log(JSON.stringify({
  primero: primero.map(([antes, d]) => Number(digitsOnly(d + digitsOnly(antes.slice(1))))),
  pegado: escrito.map((t) => Number(digitsOnly(t))),
  tecleado: escrito.map((t) => Number(tecla(t))),
}));
"""

fallas = []


def check(ok, texto):
    print(f"  {'✓' if ok else '✗'} {texto}")
    if not ok:
        fallas.append(texto)


codigo = FORM.read_text()
funcion = re.findall(r"^const digitsOnly = .*;$", codigo, re.M)
if len(funcion) != 1:
    sys.exit("CreateTournamentForm.jsx ya no define digitsOnly en una línea: ajusta esta prueba")
r = subprocess.run(["node", "--input-type=module", "-e", funcion[0] + JS, json.dumps([PRIMER_DIGITO, list(ESCRITO)])],
                   capture_output=True, text=True, timeout=60)
if r.returncode != 0:
    sys.exit(r.stderr)
dio = json.loads(r.stdout)
for (antes, digito, esperado), quedo in zip(PRIMER_DIGITO, dio["primero"], strict=True):
    check(quedo == esperado, f"{antes}: borrar el primer dígito y escribir {digito} -> {quedo}; esperado {esperado}")
for (texto, esperado), pegado, tecleado in zip(ESCRITO.items(), dio["pegado"], dio["tecleado"], strict=True):
    check(pegado == tecleado == esperado, f"{texto!r} -> {pegado} (pegado), {tecleado} (tecla por tecla); esperado {esperado}")

# Los 12 campos pasan por esa función y arrancan vacíos: con un 0 puesto se vería "0200000".
check(re.findall(r"<MoneyInput value=\{costs\.(\w+)\} onChange=\{setCost\('(\w+)'\)\}", codigo) == [(c, c) for c in PRECIOS],
      f"precios en MoneyInput: {PRECIOS}")
check(re.findall(r"<ChipsInput value=\{costs\.(\w+)\} onChange=\{setCost\('(\w+)'\)\}", codigo) == [(c, c) for c in FICHAS]
      and codigo.count("<ChipsInput value={startingStack}") == 1, f"fichas en ChipsInput: stack inicial y {FICHAS}")
check(codigo.count("onChange={(e) => onChange(cleanEvt(e))}") == 2, "MoneyInput y ChipsInput limpian con digitsOnly")
inicial = re.search(r"\[costs, setCosts\] = useState\(\{(.*?)\}\)", codigo, re.S)[1]
check(re.findall(r"(\w+): ''", inicial) == PRECIOS + FICHAS and "[startingStack, setStartingStack] = useState('')" in codigo,
      "los 12 campos arrancan vacíos")
check("setStartingStack(tpl.starting_stack || '')" in codigo, "una plantilla con stack 0 deja el campo vacío")

print(f"\n{'FALLA: ' + str(len(fallas)) if fallas else 'TODO OK'}")
sys.exit(1 if fallas else 0)
