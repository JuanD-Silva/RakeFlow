# Backups de la base de datos

Las copias de la base de producción se hacen con los backups de volumen de
Railway (servicio de Postgres, pestaña **Backups**). GitHub Actions ya no genera
ni guarda copias.

Referencia: https://docs.railway.com/volumes/backups

## Configuración esperada

| Programación | Frecuencia | Retención |
|---|---|---|
| Daily | cada 24 horas | 6 días |
| Weekly | cada 7 días | 27 días |
| Monthly | cada 30 días | 89 días |

Las tres deben estar activas. Conviene revisar una vez al mes que la copia más
reciente tenga menos de 24 horas: Railway no reemplaza esa revisión.

## Antes de un cambio delicado

Crear un backup manual en la misma pestaña antes de una migración destructiva o
de una corrección masiva de datos.

## Probar que una copia sirve (sin tocar producción)

1. En la fila del backup, abrir el menú (⋮) y elegir **Restore into new service**.
2. Revisar el cambio preparado y pulsar **Deploy**. Se crea un Postgres aparte;
   el original, su volumen y sus backups no cambian.
3. Comparar los conteos con producción (la copia no trae lo creado después del backup):

   ```sql
   select 'clubs' as tabla, count(*) from clubs
   union all select 'players', count(*) from players
   union all select 'sessions', count(*) from sessions
   union all select 'transactions', count(*) from transactions
   union all select 'tournaments', count(*) from tournaments;
   select max(created_at) as ultimo_registro from audit_logs;
   ```

4. Borrar el servicio de prueba, porque Railway lo cobra mientras exista.

## Restaurar producción

**Restore** (sin "into new service") reemplaza el volumen de producción: se
pierde lo registrado después del backup. Railway deja el cambio preparado hasta
pulsar **Deploy** y conserva el volumen anterior desmontado.

## Límites

- Un backup solo se puede restaurar en el mismo proyecto y entorno de Railway.
- Borrar el contenido del volumen (wipe) borra también sus backups.
- No hay copia fuera de Railway: perder el acceso a esa cuenta es perder también
  las copias.
- No subir volcados de producción a GitHub, ni como artifact ni en el repositorio.
