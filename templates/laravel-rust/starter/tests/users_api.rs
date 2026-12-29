use app::models::User;
use laravel::testing::prelude::*;

#[laravel::test]
async fn guests_cannot_list_users(app: Application) {
    app.get("/api/users").json(json!({})).await.assert_unauthorized();
}

#[laravel::test]
async fn users_are_listed_in_pages(app: Application) {
    let user = User::factory().create().await.unwrap();

    app.get("/api/users")
        .acting_as(&user)
        .await
        .assert_ok()
        .assert_json_path("data.0.email", &user.email)
        .assert_json_missing_path("data.0.password")
        .assert_json_path("meta.total", 1)
        .assert_json_path("meta.last_page", 1)
        .assert_json_path("meta.per_page", 10);
}

#[laravel::test]
async fn an_out_of_range_page_size_falls_back_to_ten(app: Application) {
    let user = User::factory().create().await.unwrap();

    app.get("/api/users?per_page=101")
        .acting_as(&user)
        .await
        .assert_ok()
        .assert_json_path("meta.per_page", 10);
}
