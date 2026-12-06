import { api, ApiError } from '@/service/api';
import { authProfile } from '@/service/authProfile';
import router from '@/router';
import { computed, ref } from 'vue';

const user = ref(JSON.parse(localStorage.getItem('auth_user') ?? 'null'));
const token = ref(localStorage.getItem('auth_token'));

// api.js clears storage on a 401; keep the reactive copies in step.
window.addEventListener('auth:expired', () => {
    user.value = null;
    token.value = null;
});

// The value at a dot path of a response; '' is the response itself.
function pick(data, path) {
    if (path === '') return data;
    return path.split('.').reduce((value, key) => (value == null ? undefined : value[key]), data);
}

// The backend's user with the name and email the layout shows.
function signedInUser(raw, identifier) {
    const source = raw && typeof raw === 'object' ? raw : {};
    const { nameField, emailField } = authProfile.user;
    const email = (emailField && pick(source, emailField)) ?? identifier;
    const name = (nameField && pick(source, nameField)) ?? email;
    return { ...source, name, email };
}

function forget() {
    localStorage.removeItem('auth_token');
    localStorage.removeItem('auth_user');
    token.value = null;
    user.value = null;
}

export function useAuth() {
    const isAuthenticated = computed(() => Boolean(token.value));

    async function login(identifier, password) {
        const { path, identifierField, passwordField, tokenPath, userPath } = authProfile.login;
        const data = await api.post(path, { [identifierField]: identifier, [passwordField]: password });
        const accessToken = pick(data, tokenPath);
        if (typeof accessToken !== 'string' || !accessToken) {
            throw new ApiError(500, 'The sign-in response carries no access token.');
        }
        localStorage.setItem('auth_token', accessToken);
        token.value = accessToken;
        try {
            let raw = userPath === null ? undefined : pick(data, userPath);
            if (raw === undefined && authProfile.currentUser) {
                raw = pick(await api.get(authProfile.currentUser.path), authProfile.currentUser.userPath);
            }
            user.value = signedInUser(raw, identifier);
            localStorage.setItem('auth_user', JSON.stringify(user.value));
        } catch (exc) {
            forget();
            throw exc;
        }
    }

    async function logout() {
        if (authProfile.logout) {
            try {
                await api.send(authProfile.logout.method, authProfile.logout.path);
            } catch {
                // The token is discarded locally either way.
            }
        }
        forget();
        await router.push({ name: 'login' });
    }

    return { user, isAuthenticated, login, logout };
}
