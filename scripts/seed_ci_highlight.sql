-- Datos SINTÉTICOS para scripts/test_pr11_highlight.py. Lo carga run_ci_tests.py.
-- Ese test asume ids fijos de un clon de producción (club 3, dueño 7, jugador 4
-- como #1 en horas). Aquí se recrea lo mínimo con datos inventados.
INSERT INTO clubs (id, name, email, hashed_password, is_active, setup_completed, subscription_active)
VALUES (3, 'Club CI', 'ci-highlight@rakeflow.local', 'x', true, true, true);
INSERT INTO users (id, club_id, role, is_active, name, email, hashed_password, created_at)
VALUES (7, 3, 'OWNER', true, 'Dueño CI', 'ci-highlight@rakeflow.local', 'x', now());
INSERT INTO players (id, club_id, name) SELECT i, 3, 'Jugador CI ' || i FROM generate_series(1, 10) i;
INSERT INTO sessions (id, club_id, name, status, start_time, end_time)
VALUES (1, 3, 'Mesa CI', 'CLOSED', now() - interval '3 days', now() - interval '3 days' + interval '12 hours');
-- El jugador 4 juega 12 h; los demás, 1 h.
INSERT INTO transactions (player_id, session_id, type, amount, timestamp)
SELECT p.id, 1, 'BUYIN', 100000, s.start_time FROM players p, sessions s;
INSERT INTO transactions (player_id, session_id, type, amount, timestamp)
SELECT p.id, 1, 'CASHOUT', 100000, s.start_time + CASE WHEN p.id = 4 THEN interval '12 hours' ELSE interval '1 hour' END
FROM players p, sessions s;
SELECT setval(pg_get_serial_sequence(t, 'id'), 1000) FROM unnest(ARRAY['clubs', 'users', 'players', 'sessions']) t;
