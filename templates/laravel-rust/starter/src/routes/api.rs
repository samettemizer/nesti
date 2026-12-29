use laravel::auth::Authenticate;
use laravel::http::middleware::Throttle;
use laravel::prelude::*;
use serde_json::json;

use crate::http::handlers::{auth, users};

pub fn routes(route: &mut Router) {
    route.get("/version", async || Json(json!({ "laravel": laravel::VERSION })));

    // Nesti starter kit: sign-in and user list API for the SPA...
    route.post("/login", auth::store).middleware(Throttle::per_minute(6));

    route.middleware(Authenticate).group(|route| {
        route.post("/logout", auth::destroy);
        route.get("/users", users::index);
    });
}
