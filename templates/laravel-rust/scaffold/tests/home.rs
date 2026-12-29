use laravel::testing::prelude::*;

#[laravel::test]
async fn the_home_route_answers_with_json(app: Application) {
    app.get("/").await.assert_ok().assert_json(json!({ "status": "ok" }));
}
