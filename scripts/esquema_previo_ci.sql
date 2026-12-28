-- Piezas del esquema que ninguna migración crea: en producción aparecieron con
-- metadata.create_all o a mano. run_ci_tests.py las aplica después de la
-- migración 6d5341ac6e47 para poder correr las demás desde una base vacía.
-- NO usar contra producción.
CREATE TABLE tournaments (
    id SERIAL PRIMARY KEY, club_id INTEGER REFERENCES clubs(id), name VARCHAR NOT NULL,
    start_time TIMESTAMP, end_time TIMESTAMP, buyin_amount INTEGER, rebuy_price INTEGER,
    double_rebuy_price INTEGER, double_addon_price INTEGER, bounty_amount INTEGER,
    total_prize_pool INTEGER, fee_amount INTEGER, status VARCHAR, payout_structure JSON
);
CREATE TABLE tournament_players (
    id SERIAL PRIMARY KEY, tournament_id INTEGER REFERENCES tournaments(id), player_id INTEGER REFERENCES players(id),
    status VARCHAR, rebuys_count INTEGER, addons_count INTEGER, double_rebuys_count INTEGER,
    double_addons_count INTEGER, rank INTEGER, prize_collected INTEGER
);
ALTER TABLE clubs ADD COLUMN email VARCHAR NOT NULL UNIQUE, ADD COLUMN hashed_password VARCHAR NOT NULL;
ALTER TYPE transactiontype ADD VALUE 'BONUS';
ALTER TYPE transactiontype ADD VALUE 'TOURNAMENT_ENTRY';
ALTER TYPE transactiontype ADD VALUE 'TOURNAMENT_TIP';
ALTER TYPE transactiontype ADD VALUE 'TOURNAMENT_REBUY';
ALTER TYPE transactiontype ADD VALUE 'TOURNAMENT_ADDON';
ALTER TABLE clubs ADD COLUMN email_verification_token VARCHAR;
ALTER TABLE sessions ADD COLUMN debt_payment DOUBLE PRECISION, ADD COLUMN partner_profit DOUBLE PRECISION;
ALTER TABLE transactions ALTER COLUMN player_id DROP NOT NULL;
