---
name: crear-migracion
description: Crea una migración Alembic para RakeFlow siguiendo el patrón de SQL manual idempotente. Úsalo cuando haya que cambiar el schema de la DB (agregar columna/tabla/índice). Solo invocable por el usuario porque la migración se aplica sola en prod en el siguiente deploy.
disable-model-invocation: true
---

# Crear migración Alembic (RakeFlow)

⚠️ **Dev y prod son DBs distintas, pero prod migra sola.**
- **Local:** Postgres en Docker (`docker compose up -d`, puerto 5433). `./venv/bin/alembic upgrade head` solo toca esa DB. Prueba con filas inventadas, nunca con datos reales de clubes o jugadores.
- **Prod:** el `Procfile` corre `alembic upgrade head && uvicorn ...` en cada deploy de Railway (auto-deploy desde `main`). Mergear el PR = aplicar la migración sobre clubes reales en vivo. Si la migración falla, el `&&` corta y el backend no arranca.

Por eso:
- **Toda migración es ROJA:** la fusión la decide Juan David, aunque sea aditiva.
- **Aditivo (ADD COLUMN/TABLE/INDEX) = riesgo bajo.** Puedes preparar el PR.
- **Destructivo (DROP/RENAME/ALTER TYPE) = confirmar antes de escribirla.** Detente y pregúntale a Juan David.

## Pasos

1. **Busca el head actual**:
   ```bash
   ./venv/bin/alembic heads
   ```
   No generes el archivo con `alembic revision`: el hook `protect-paths.py` bloquea editar migraciones que ya existen, y la plantilla quedaría vacía sin poder completarla. Tampoco uses `--autogenerate` (SQL no idempotente).

2. **Crea `alembic/versions/<revision>_descripcion_corta.py` completo, de una sola vez**, con un `revision` nuevo de 12 caracteres, `down_revision` igual al head del paso 1, y `upgrade()` y `downgrade()` con SQL manual idempotente usando `op.execute(...)`. El patrón de todas las migraciones del repo (ver [i9d0e1f2g3h4_subscription_price.py](alembic/versions/i9d0e1f2g3h4_subscription_price.py)):

   ```python
   def upgrade() -> None:
       op.execute("ALTER TABLE clubs ADD COLUMN IF NOT EXISTS nueva_col INTEGER")

   def downgrade() -> None:
       op.execute("ALTER TABLE clubs DROP COLUMN IF EXISTS nueva_col")
   ```

   Reglas:
   - Siempre `IF NOT EXISTS` / `IF EXISTS` (idempotente: la migración puede correr sobre una DB donde alguien ya aplicó el cambio a mano).
   - Columnas nuevas: `nullable` o con `DEFAULT`, nunca `NOT NULL` sin default sobre tabla con datos (rompería las filas existentes).
   - Para enums nuevos/valores: `ALTER TYPE ... ADD VALUE IF NOT EXISTS`.

3. **Si agregaste/cambiaste un modelo**, refleja el cambio en [app/models.py](app/models.py) (las tablas se auto-crean en startup vía `metadata.create_all`, así que el modelo y la migración deben coincidir).

4. **Aplica local** (solo la DB de Docker; prod se migra al deploy):
   ```bash
   ./venv/bin/alembic upgrade head
   ./venv/bin/alembic heads   # debe salir UNA sola línea
   ```
   Si hay otro PR abierto con migración, el segundo en mergear re-apunta su `down_revision` al primero. Dos heads hacen que `alembic upgrade head` falle en el deploy y el backend no arranque.

5. **Verifica** que el backend importa y arranca:
   ```bash
   ./venv/bin/python -c "from app.main import app; print('OK', len(app.routes), 'routes')"
   ```

## Checklist final
- [ ] `down_revision` apunta al head anterior y `alembic heads` da uno solo (no rompiste la cadena).
- [ ] SQL idempotente (`IF [NOT] EXISTS`).
- [ ] Columnas nuevas no rompen filas existentes en producción.
- [ ] `models.py` coincide con la migración.
- [ ] La probaste sobre tablas con filas inventadas: el check `pruebas` migra una base vacía.
- [ ] Juan David aprobó la fusión y, si es destructiva, también el cambio.
