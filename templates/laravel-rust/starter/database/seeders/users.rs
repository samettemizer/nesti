use laravel::db::seeder;
use laravel::model::create;

use crate::models::User;

/// Seed the demo accounts; running it again changes nothing.
#[seeder(without_events)]
pub async fn users() -> laravel::Result<()> {
    User::first_or_create(
        User::email.eq("admin@example.com"),
        create!(User::factory() {
            name: "Admin",
            email: "admin@example.com",
        }),
    )
    .await?;

    for number in 1..=24 {
        let email = format!("user{number:02}@example.com");

        User::first_or_create(
            User::email.eq(&email),
            create!(User::factory() { email: email.clone() }),
        )
        .await?;
    }

    Ok(())
}
