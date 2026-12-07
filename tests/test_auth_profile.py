"""
Authentication profile: deterministic scan, the two-call sign-in contract budget,
the recorded profile, and the SPA-only starter kit it shapes.

Offline: no network, Redis, Docker or provider; every backend is a temporary
directory and the recorded profile goes to a temporary state folder.

Run:  .venv/bin/python -m unittest tests.test_auth_profile
"""

import json
import logging
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

for _name, _value in (("GITLAB_URL", "https://gitlab.test"), ("GITLAB_PROJECT_PATH", "acme/estate"),
                      ("REDIS_URL", "redis://127.0.0.1:1/0")):
    os.environ.setdefault(_name, _value)
for _name in ("NESTI_FRONTEND", "NESTI_FORGE", "NESTI_APP_MODE"):
    os.environ.pop(_name, None)

import auth_profile  # noqa: E402
import forge  # noqa: E402
import graph.nodes as nodes  # noqa: E402
import graph.tools as tools  # noqa: E402
import project_layout  # noqa: E402
from docker_runner import DockerRunner  # noqa: E402

USER = """<?php

namespace App\\Domains\\Authentication\\Models;

use Illuminate\\Foundation\\Auth\\User as Authenticatable;
use Laravel\\Sanctum\\HasApiTokens;

class User extends Authenticatable
{
    use HasApiTokens;

    protected $table = 'Users';
    protected $primaryKey = 'Id';
    protected $keyType = 'string';
    public $incrementing = false;
    public $timestamps = false;
    protected $guarded = [];
    protected $hidden = ['PasswordHash', 'SecurityStamp'];
}
"""
CONTROLLER = """<?php

namespace App\\Domains\\Authentication\\Http\\Controllers;

use App\\Domains\\Authentication\\Http\\Requests\\LoginRequest;
use App\\Domains\\Authentication\\Http\\Resources\\LoginResource;
use Illuminate\\Http\\Request;

final class AuthenticationController
{
    public function login(LoginRequest $request): LoginResource
    {
        return new LoginResource([]);
    }

    public function refreshToken(Request $request): array { return []; }

    public function logout(Request $request): array { return []; }

    public function getCurrentUser(Request $request): array { return []; }
}
"""
SAMPLE = {
    "artisan": "",
    "composer.json": json.dumps({"require": {"laravel/framework": "^13.0", "laravel/sanctum": "^4.0"},
                                 "autoload": {"psr-4": {"App\\": "app/"}}}),
    "config/auth.php": (
        "<?php\n\nuse App\\Domains\\Authentication\\Models\\User;\n\nreturn [\n"
        "    'guards' => ['web' => ['driver' => 'session', 'provider' => 'users']],\n"
        "    'providers' => [\n"
        "        'users' => ['driver' => 'eloquent', 'model' => env('AUTH_MODEL', User::class)],\n"
        "        // 'users' => ['driver' => 'database', 'model' => App\\Models\\User::class],\n"
        "    ],\n];\n"),
    "bootstrap/app.php": ("<?php\n\nreturn Application::configure(basePath: dirname(__DIR__))\n"
                          "    ->withRouting(api: __DIR__.'/../routes/api.php', apiPrefix: '')->create();\n"),
    "app/Domains/Authentication/Models/User.php": USER,
    "app/Domains/Authentication/Http/Controllers/AuthenticationController.php": CONTROLLER,
    "app/Domains/Authentication/Http/Requests/LoginRequest.php": (
        "<?php\n\nnamespace App\\Domains\\Authentication\\Http\\Requests;\n\n"
        "final class LoginRequest extends ApiRequest\n{\n    public function rules(): array\n    {\n"
        "        return ['email' => ['required', 'email'], 'password' => ['required', 'string']];\n    }\n}\n"),
    "app/Domains/Authentication/Http/Resources/LoginResource.php": (
        "<?php\n\nnamespace App\\Domains\\Authentication\\Http\\Resources;\n\n"
        "final class LoginResource extends JsonResource\n{\n    public function toArray($request): array\n    {\n"
        "        return ['accessToken' => $this->resource['accessToken'], 'fullName' => $this->resource['fullName'],"
        " 'email' => $this->resource['email']];\n    }\n}\n"),
    "app/Domains/PanelUsers/Http/Controllers/PanelUsersController.php": (
        "<?php\n\nnamespace App\\Domains\\PanelUsers\\Http\\Controllers;\n\nfinal class PanelUsersController {}\n"),
    "app/Providers/AppServiceProvider.php": (
        "<?php\n\nnamespace App\\Providers;\n\nclass AppServiceProvider\n{\n    public function boot(): void\n"
        "    {\n        JsonResource::withoutWrapping();\n    }\n}\n"),
    "routes/api.php": ("<?php\n\nforeach (['Authentication', 'PanelUsers'] as $domain) {\n"
                       "    require __DIR__.'/domains/'.$domain.'.php';\n}\n"),
    "routes/domains/Authentication.php": (
        "<?php\n\nuse App\\Domains\\Authentication\\Http\\Controllers\\AuthenticationController;\n"
        "use Illuminate\\Support\\Facades\\Route;\n\n"
        "Route::post('/auth/login', [AuthenticationController::class, 'login']);\n"
        "Route::post('/auth/refresh-token', [AuthenticationController::class, 'refreshToken']);\n"
        "Route::middleware('bearer')->group(function () {\n"
        "    Route::post('/auth/logout', [AuthenticationController::class, 'logout']);\n"
        "    Route::get('/auth/me', [AuthenticationController::class, 'getCurrentUser']);\n});\n"),
    "routes/domains/PanelUsers.php": (
        "<?php\n\nuse App\\Domains\\PanelUsers\\Http\\Controllers\\PanelUsersController;\n"
        "use Illuminate\\Support\\Facades\\Route;\n\n"
        "Route::get('/panel-users', [PanelUsersController::class, 'listUsers']);\n"
        "Route::get('/roles', [PanelUsersController::class, 'listRoles']);\n"),
}
L13_USER = """<?php

namespace App\\Models;

use Illuminate\\Database\\Eloquent\\Attributes\\Hidden;
use Illuminate\\Foundation\\Auth\\User as Authenticatable;

#[Hidden(['password', 'remember_token'])]
class User extends Authenticatable
{
    protected function casts(): array
    {
        return ['password' => 'hashed'];
    }
}
"""
L13_CONFIG = ("<?php\n\nreturn [\n    'providers' => [\n"
              "        'users' => ['driver' => 'eloquent', 'model' => env('AUTH_MODEL', App\\Models\\User::class)],\n"
              "    ],\n];\n")
CONTRACT = {
    "identifier_field": "email", "password_field": "password", "token_path": "accessToken",
    "user_path": "", "current_user_path": "", "user_name_field": "fullName", "user_email_field": "email",
    "refresh_token_path": "refreshToken", "refresh_field": "refreshToken", "reason": "LoginResource keys",
}


def put(root: Path, files: dict) -> Path:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


def tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class Planner:
    """A fake planner answering from *replies* (an Exception is raised); counts its calls."""

    last_planner_label = "Fake planner"

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.calls: list[list | None] = []

    def generate_plan(self, system: str, user: str, messages: list | None = None) -> str:
        self.calls.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class AuthProfileCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="nesti-auth-"))
        self.state = patch.object(project_layout, "STATE_DIR", self.tmp / "state")
        self.state.start()
        self.repo = self.tmp / "repo"
        self.backend = put(self.repo / "backend", SAMPLE)

    def tearDown(self) -> None:
        self.state.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def resolve(self, llm=None) -> dict:
        return auth_profile.resolve(self.backend, "backend", llm)

    def record(self) -> dict:
        return json.loads((self.tmp / "state" / "auth_profile.json").read_text(encoding="utf-8"))


class ScanTests(AuthProfileCase):
    def test_domain_user_with_its_own_schema_and_sign_in(self) -> None:
        profile = auth_profile.scan(self.backend)
        self.assertFalse(profile["standard"])
        self.assertEqual(profile["model"], {
            "class": "App\\Domains\\Authentication\\Models\\User",
            "path": "app/Domains/Authentication/Models/User.php", "table": "Users", "primary_key": "Id",
            "key_type": "string", "incrementing": False, "timestamps": False, "password_column": "PasswordHash",
            "identifier": "Id", "token_trait": "Laravel\\Sanctum\\HasApiTokens",
        })
        self.assertEqual((profile["driver"], profile["api_prefix"], profile["resource_wrapping"]),
                         ("sanctum", "", False))
        routes = {kind: (r["method"], r["path"], r["action"]) for kind, r in profile["routes"].items()}
        self.assertEqual(routes, {"login": ("POST", "/auth/login", "login"),
                                  "current_user": ("GET", "/auth/me", "getCurrentUser"),
                                  "logout": ("POST", "/auth/logout", "logout"),
                                  "refresh": ("POST", "/auth/refresh-token", "refreshToken")})
        self.assertEqual(profile["login_fields"], {"identifier_field": "email", "password_field": "password"})
        self.assertIn("app/Domains/Authentication/Http/Resources/LoginResource.php", profile["sources"])

    def test_standard_backends(self) -> None:
        cases = {
            "skeleton": {"composer.json": "{}", "config/auth.php": L13_CONFIG, "app/Models/User.php": L13_USER},
            "no config": {"composer.json": "{}", "app/Models/User.php": L13_USER},
            "domain scaffold": {
                "composer.json": "{}",
                "config/auth.php": L13_CONFIG.replace("App\\Models\\User", "App\\Domains\\User\\Models\\User"),
                "app/Domains/User/Models/User.php": L13_USER.replace(
                    "namespace App\\Models;", "namespace App\\Domains\\User\\Models;")},
            "nesti starter": {
                "composer.json": json.dumps({"require": {"laravel/sanctum": "^4.0"}}),
                "config/auth.php": L13_CONFIG, "app/Models/User.php": L13_USER,
                "routes/api.php": (REPO / "templates/starter/backend/plain/routes.stub").read_text()},
        }
        for name, files in cases.items():
            with self.subTest(name):
                profile = auth_profile.scan(put(self.tmp / name.replace(" ", "-"), files))
                self.assertTrue(profile["standard"], profile["reason"])
                self.assertEqual(auth_profile.prompt_block(profile), "")

    def test_own_sign_in_route_beside_a_default_user_is_custom(self) -> None:
        root = put(self.tmp / "own", {"composer.json": "{}", "config/auth.php": L13_CONFIG,
                                      "app/Models/User.php": L13_USER, "routes/api.php": (
                                          "<?php\nRoute::post('/login', [\\App\\Http\\Controllers\\"
                                          "SessionController::class, 'store']);\n")})
        profile = auth_profile.scan(root)
        self.assertFalse(profile["standard"])
        self.assertEqual(profile["reason"], "own sign-in route POST /api/login")


class ResolveTests(AuthProfileCase):
    def test_one_valid_reply_resolves_and_is_recorded(self) -> None:
        planner = Planner(json.dumps(CONTRACT))
        profile = self.resolve(planner)
        self.assertEqual((profile["status"], len(planner.calls)), ("llm", 1))
        self.assertEqual(profile["spa"]["token_path"], "accessToken")
        record = self.record()
        self.assertEqual((record["status"], record["resolved_by"], record["backend"], record["project"]),
                         ("llm", "Fake planner", "backend", forge.identity()))

    def test_resolved_record_is_reused_without_a_call_until_a_source_changes(self) -> None:
        self.resolve(Planner(json.dumps(CONTRACT)))
        again = Planner()
        self.assertEqual((self.resolve(again)["status"], again.calls), ("cached", []))
        cached = self.resolve()
        self.assertEqual((cached["status"], cached["spa"]["user_name_field"]), ("cached", "fullName"))
        self.assertIn("access token at accessToken", auth_profile.prompt_block(cached))
        resource = self.backend / "app/Domains/Authentication/Http/Resources/LoginResource.php"
        resource.write_text(resource.read_text().replace("accessToken", "token"), encoding="utf-8")
        changed = Planner(json.dumps({**CONTRACT, "token_path": "token"}))
        self.assertEqual((self.resolve(changed)["status"], len(changed.calls)), ("llm", 1))

    def test_invalid_reply_is_retried_once(self) -> None:
        planner = Planner('{"token_path": "data token"}', json.dumps(CONTRACT))
        profile = self.resolve(planner)
        self.assertEqual((profile["status"], len(planner.calls)), ("llm", 2))
        self.assertTrue(planner.calls[1][-1]["content"].startswith("Invalid: token_path"))

    def test_two_invalid_replies_leave_it_unresolved_and_recorded(self) -> None:
        planner = Planner("no idea", '{"token_path": null}')
        profile = self.resolve(planner)
        self.assertEqual((profile["status"], len(planner.calls), profile["spa"]), ("unresolved", 2, None))
        self.assertIn("invalid sign-in contract", profile["unresolved"])
        self.assertEqual(self.record()["status"], "unresolved")
        retry = Planner(json.dumps(CONTRACT))
        self.assertEqual((self.resolve(retry)["status"], len(retry.calls)), ("llm", 1))

    def test_provider_failure_costs_one_call(self) -> None:
        planner = Planner(RuntimeError("All planning providers exhausted."))
        profile = self.resolve(planner)
        self.assertEqual((profile["status"], len(planner.calls)), ("unresolved", 1))

    def test_without_a_client_the_facts_are_recorded_without_a_call(self) -> None:
        profile = self.resolve()
        self.assertEqual((profile["status"], profile["spa"]), ("deterministic", None))
        self.assertEqual(self.record()["profile"]["model"]["password_column"], "PasswordHash")

    def test_no_sign_in_route_is_unresolved_without_a_call(self) -> None:
        (self.backend / "routes/domains/Authentication.php").unlink()
        planner = Planner()
        profile = self.resolve(planner)
        self.assertEqual((profile["status"], planner.calls), ("unresolved", []))


class StarterKitTests(AuthProfileCase):
    def starter(self, preset: str, profile: dict | None) -> tuple[dict, dict]:
        before = tree(self.backend)
        with patch.dict(os.environ, {"NESTI_FRONTEND": preset}), \
                patch.object(DockerRunner, "run_starter_install", side_effect=AssertionError("no sandbox")):
            result = tools.tool_starter_kit(str(self.repo), "backend", "frontend", profile)
        self.assertTrue(result["success"], result)
        self.assertEqual(tree(self.backend), before, "no backend file is written")
        spa = {rel: body.decode(errors="replace") for rel, body in tree(self.repo / "frontend").items()}
        return result["result"], spa

    def test_resolved_profile_wires_both_presets(self) -> None:
        resolved = self.resolve(Planner(json.dumps(CONTRACT)))
        for preset, config, admin in (("primevue", "src/service/authProfile.js", "src/views/pages/Users.vue"),
                                      ("react-mantine", "src/service/authProfile.ts", "src/pages/Users.tsx")):
            with self.subTest(preset):
                shutil.rmtree(self.repo / "frontend", ignore_errors=True)
                result, spa = self.starter(preset, resolved)
                self.assertEqual((result["backend"], result["variant"]), (False, "none"))
                self.assertIn("SPA only, wired to the backend's sign-in", result["reason"])
                text = spa[config]
                self.assertNotIn("__NESTI_AUTH_PROFILE__", text)
                wired = json.loads(text[text.rindex("= {") + 2:text.rindex(";")])
                self.assertEqual(wired, {
                    "apiPrefix": "",
                    "login": {"path": "/auth/login", "identifierField": "email", "passwordField": "password",
                              "tokenPath": "accessToken", "userPath": ""},
                    "currentUser": {"path": "/auth/me", "userPath": ""},
                    "logout": {"path": "/auth/logout", "method": "POST"},
                    "user": {"nameField": "fullName", "emailField": "email"},
                })
                self.assertNotIn(admin, spa)
                self.assertFalse([rel for rel, body in spa.items() if "/users" in body and "e2e/" not in rel],
                                 "no page or route calls the missing /users endpoint")
                self.assertEqual(sorted(f"frontend/{rel}" for rel in spa), sorted(result["files"]))

    def test_unresolved_profile_keeps_the_default_wiring(self) -> None:
        unresolved = self.resolve(Planner(RuntimeError("down")))
        _, spa = self.starter("primevue", unresolved)
        text = spa["src/service/authProfile.js"]
        self.assertEqual(json.loads(text[text.rindex("= {") + 2:text.rindex(";")]), auth_profile.DEFAULT_SPA)

    def test_profile_is_scanned_when_none_is_passed(self) -> None:
        result, spa = self.starter("react-mantine", None)
        self.assertFalse(result["backend"])
        self.assertIn("src/service/authProfile.ts", spa)


class BootstrapNodeTests(AuthProfileCase):
    def bootstrap(self, planner: Planner) -> tuple[dict, list[str]]:
        state = {"issue_id": 7, "subject": "Show the apartments", "issue": {"description": "Add a page."},
                 "layout": {"backend": "backend", "frontend": None}, "repo_path": str(self.repo), "workspace": ""}
        existing = {"success": True, "result": {"created": False, "mode": "top-up", "reason": "existing app",
                                                "output": ""}}
        with self.assertLogs("graph.nodes", logging.INFO) as logs, \
                patch.object(nodes, "_llm", planner), \
                patch.object(nodes, "tool_laravel_bootstrap", return_value=existing), \
                patch.object(nodes, "_commit_bootstrap", return_value=["frontend/package.json"]), \
                patch.object(DockerRunner, "run_starter_install", side_effect=AssertionError("no sandbox")):
            result = nodes.node_bootstrap(state)
        return result, [r.getMessage() for r in logs.records if r.getMessage().split(":")[0] in ("AUTH", "STARTER")]

    def test_unresolved_profile_notes_the_separate_issue(self) -> None:
        result, lines = self.bootstrap(Planner("?", "?"))
        self.assertTrue(lines[0].startswith("AUTH: unresolved · GitLab issue #7 · custom App\\Domains\\"))
        self.assertEqual(lines[1], "STARTER: added frontend/ (SPA only) · GitLab issue #7 · spa mode, no SPA folder")
        self.assertIn("connecting its login to that authentication is a separate issue", result["frontend_note"])
        self.assertEqual(result["auth_profile"]["status"], "unresolved")

    def test_resolved_profile_reaches_the_prompts(self) -> None:
        result, lines = self.bootstrap(Planner(json.dumps(CONTRACT)))
        self.assertTrue(lines[0].startswith("AUTH: llm · GitLab issue #7 · custom "))
        self.assertEqual(result["frontend_note"], "")
        block = auth_profile.prompt_block(result["auth_profile"])
        self.assertIn("table Users, primary key Id (string, not incrementing), password column PasswordHash", block)
        self.assertIn("login POST /auth/login", block)


if __name__ == "__main__":
    unittest.main()
