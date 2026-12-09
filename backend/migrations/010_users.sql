CREATE TABLE users (
    id bigserial PRIMARY KEY,
    email text NOT NULL,
    password_hash text NOT NULL,
    is_admin boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT users_email_lower CHECK (email = lower(email))
);
CREATE UNIQUE INDEX users_email_key ON users (email);
-- Password-only sessions have no owner: everyone signs in again with an account.
DELETE FROM sessions;
ALTER TABLE sessions ADD COLUMN user_id bigint NOT NULL REFERENCES users(id) ON DELETE CASCADE;
