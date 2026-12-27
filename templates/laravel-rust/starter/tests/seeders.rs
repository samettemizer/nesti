use app::seeders;
use laravel::testing::prelude::*;

#[laravel::test]
async fn the_database_seeder_creates_the_demo_accounts_once(app: Application) {
    app.seed(seeders::database).await;
    app.seed(seeders::database).await;

    app.assert_database_has("users", json!({ "email": "admin@example.com", "name": "Admin" }))
        .await;
    app.assert_database_has("users", json!({ "email": "user24@example.com" }))
        .await;
    app.assert_database_count("users", 25).await;
}
