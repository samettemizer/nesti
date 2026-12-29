use app::models::User;
use laravel::model::create;
use laravel::testing::prelude::*;

#[laravel::test]
async fn signing_in_returns_a_token_and_the_user(app: Application) {
    let user = create!(User::factory() { email: "ada@example.com" }).await.unwrap();

    app.post("/api/login")
        .json(json!({ "email": "Ada@Example.com", "password": "password" }))
        .await
        .assert_ok()
        .assert_json_path("user.id", user.id)
        .assert_json_path("user.email", "ada@example.com")
        .assert_json_missing_path("user.password")
        .assert_json_path_where("token", |token: String| !token.is_empty());
}

#[laravel::test]
async fn a_wrong_password_is_rejected(app: Application) {
    create!(User::factory() { email: "ada@example.com" }).await.unwrap();

    app.post("/api/login")
        .json(json!({ "email": "ada@example.com", "password": "wrong" }))
        .await
        .assert_unprocessable()
        .assert_invalid(&["email"]);
    app.assert_database_empty("personal_access_tokens").await;
}

#[laravel::test]
async fn signing_in_needs_an_email_and_a_password(app: Application) {
    app.post("/api/login")
        .json(json!({}))
        .await
        .assert_unprocessable()
        .assert_invalid(&["email", "password"]);
}

#[laravel::test]
async fn signing_out_revokes_the_token(app: Application) {
    create!(User::factory() { email: "ada@example.com" }).await.unwrap();
    let signed_in = app
        .post("/api/login")
        .json(json!({ "email": "ada@example.com", "password": "password" }))
        .await;
    let token = signed_in.json()["token"].as_str().unwrap().to_owned();

    app.post("/api/logout").token(&token).await.assert_no_content();
    app.assert_database_empty("personal_access_tokens").await;
    app.get("/api/users").token(&token).await.assert_unauthorized();
}
