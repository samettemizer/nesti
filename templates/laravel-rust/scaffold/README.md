# Webservice

This Laravel for Rust application serves only the API. It renders no user interface:
the UI lives in a separate single-page application that talks to this API.

## Setup

Needs Rust 1.99 or newer and a PostgreSQL server. Set `DATABASE_URL` in `.env` to your database.

```bash
cp .env.example .env
cargo run -- key:generate
cargo run -- migrate
cargo run -- db:seed
cargo run
```

## Seeded accounts

`database/seeders/` creates the demo accounts; each one signs in with the password `password`.

## Tests

The tests create numbered copies of the database in `DATABASE_URL`, so its role needs `CREATEDB`.

```bash
cargo test
```
