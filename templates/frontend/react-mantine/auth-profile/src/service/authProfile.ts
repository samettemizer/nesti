// The backend's sign-in API, recorded by Nesti from its authentication profile.
// Paths are relative to apiPrefix; dot paths name keys of the JSON responses ('' = the response itself).
// Update it when the backend's sign-in routes or responses change.
export type AuthProfile = {
  apiPrefix: string;
  login: {
    path: string;
    identifierField: string;
    passwordField: string;
    tokenPath: string;
    userPath: string | null;
  };
  currentUser: { path: string; userPath: string } | null;
  logout: { path: string; method: string } | null;
  user: { nameField: string | null; emailField: string | null };
};

export const authProfile: AuthProfile = __NESTI_AUTH_PROFILE__;
