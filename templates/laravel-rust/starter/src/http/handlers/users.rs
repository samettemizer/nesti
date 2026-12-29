use laravel::prelude::*;
use serde_json::{Value, json};

use crate::http::resources::UserResource;
use crate::models::User;

#[laravel::query]
pub struct UserFilters {
    #[default = 10]
    #[validate(min_value(1), max_value(100))]
    per_page: u64,
}

/// List the users, paginated by id.
pub async fn index(Query(filters): Query<UserFilters>) -> laravel::Result<Json<Value>> {
    let users = User::query()
        .order_by(User::id)
        .paginate(filters.per_page)
        .await?
        .map(UserResource::from)
        .with_query_string();

    Ok(Json(json!({
        "data": users.items(),
        "links": {
            "prev": users.previous_page_url(),
            "next": users.next_page_url(),
        },
        "meta": {
            "current_page": users.current_page(),
            "last_page": users.last_page(),
            "per_page": users.per_page(),
            "total": users.total(),
        },
    })))
}
