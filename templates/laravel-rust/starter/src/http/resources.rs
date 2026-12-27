use laravel::time::Timestamp;
use serde::Serialize;

use crate::models::User;

/// The user fields the API exposes.
#[derive(Serialize)]
pub struct UserResource {
    id: u64,
    name: String,
    email: String,
    created_at: Timestamp,
}

impl From<User> for UserResource {
    fn from(user: User) -> Self {
        Self {
            id: user.id,
            name: user.name,
            email: user.email,
            created_at: user.created_at,
        }
    }
}
