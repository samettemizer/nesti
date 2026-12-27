use laravel::auth::{Auth, PersonalAccessToken};
use laravel::hash::Password;
use laravel::http::NoContent;
use laravel::prelude::*;
use laravel::validation::invalid;
use serde::Serialize;

use crate::http::resources::UserResource;
use crate::models::User;

#[laravel::input]
#[validate(anyone)]
pub struct Login {
    #[transform(lowercase)]
    #[validate(required, email)]
    email: String,
    #[validate(required)]
    password: Password,
}

#[derive(Serialize)]
pub struct SignedIn {
    token: String,
    user: UserResource,
}

pub async fn store(auth: Auth<User>, form: Valid<Login>) -> laravel::Result<Json<SignedIn>> {
    let Some(user) = auth.validate(&form.email, &form.password).await? else {
        invalid!(email => "These credentials do not match our records.");
    };
    let token = PersonalAccessToken::create(&user, "spa").await?;

    Ok(Json(SignedIn {
        token: token.plain_text().to_owned(),
        user: user.into(),
    }))
}

pub async fn destroy(auth: Auth<User>) -> laravel::Result<NoContent> {
    let token = auth.token().await?.or_abort(401)?;
    token.revoke().await?;

    Ok(NoContent)
}
