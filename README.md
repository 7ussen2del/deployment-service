# Deployment Service (v1) #

A Django + Django REST Framework service that takes an **already-built container image** (an *artifact*), renders Kubernetes manifests for it with Jinja2, and **commits them to a GitOps repository hosted on Gitea**. Argo CD (configured outside this service) watches that repository and applies the manifests to the cluster.

This document describes the code as implemented. Where the implementation differs from a more ambitious design, the implementation is what is documented.

---

## 1. Overview

```text
Application / Build Services
           ↓
        Artifact
           ↓
 Deployment Service
           ↓
    GitOps Repository
           ↓
         Gitea
           ↓
        Argo CD
           ↓
      Kubernetes
```

- **Where it sits in DevyOpsy:** between the Build Service (which produces images) and Argo CD (which applies manifests).
- **Problem it solves:** a user picks one of their artifacts and an environment (`dev` / `prod`); the service turns that choice into a Git commit containing the desired Kubernetes state.
- **Where its responsibility ends:** at `git push`. A `202 Accepted` response means the GitOps repository was updated. It does **not** mean Kubernetes is healthy. The service never calls Kubernetes or Argo CD.

In v1 the Application Service and Build Service are not integrated. Artifacts are registered manually through `POST /api/artifacts/`.

### What this service owns

| Owns | Does not own |
|---|---|
| `Artifact`, `Deployment`, `DeploymentRevision` tables | Users (Auth Service) |
| Rendering manifests from templates | Applications (Application Service) |
| Writing/committing/pushing to the GitOps repo | Image builds (Build Service) |
| JWT *verification* | JWT *issuing*, private keys |
| | Applying manifests to Kubernetes (Argo CD) |

`application_id` and `owner_id` are plain integers everywhere. There is no foreign key to any other service's data.

---

## 2. Project Structure

```text
.
├── manage.py
├── requirements.txt
├── .env.example
├── deploy/                      # Django project package
│   ├── settings.py
│   ├── urls.py
│   ├── asgi.py
│   └── wsgi.py
├── app/                         # The only Django app
│   ├── models.py
│   ├── serializers.py
│   ├── views.py
│   ├── urls.py
│   ├── authentication.py
│   ├── permissions.py
│   ├── services.py
│   ├── gitea.py
│   ├── admin.py
│   ├── tests.py
│   └── migrations/0001_initial.py
└── templates/
    └── kubernetes/
        ├── namespace.yaml.j2
        ├── deployment.yaml.j2
        ├── service.yaml.j2
        ├── httproute.yaml.j2
        └── kustomization.yaml.j2
```

| File | Responsibility |
|---|---|
| `deploy/settings.py` | Loads `.env.<ENV>` via `django-environ`, configures PostgreSQL, DRF, CORS, loads the JWT public key, and defines Gitea/gateway/domain settings. |
| `deploy/urls.py` | Mounts `admin/` and includes `app.urls` under `api/`. |
| `app/models.py` | `Artifact`, `Deployment`, `DeploymentRevision`, plus the `Environment` and `DeploymentStatus` choices and the `APPLICATION_TYPES` list. |
| `app/authentication.py` | `JWTAuthentication` (DRF authentication class) and `JWTUser` (the identity object attached to the request). |
| `app/permissions.py` | `IsOwner`, an object-level permission comparing `obj.owner_id` with `request.user.user_id`. |
| `app/serializers.py` | `ArtifactSerializer`, `DeploymentCreateSerializer`, `DeploymentSerializer`, `DeploymentDetailSerializer`, `DeploymentRevisionSerializer`. |
| `app/views.py` | `ArtifactListCreateView`, `ArtifactDetailView`, `DeploymentListCreateView`, `DeploymentDetailView`, `DeploymentRevisionListView`. |
| `app/services.py` | The deployment orchestration: `deploy_artifact()` and its helpers (`build_names`, `gitops_directory`, `build_context`, `render_manifests`, `_finish`). |
| `app/gitea.py` | Git-CLI-based GitOps writer: `commit_manifests()` and private helpers. |
| `app/admin.py` | Registers the three models in Django admin. Not part of the API. |
| `app/tests.py` | API tests with an in-memory RSA key pair and a mocked `commit_manifests`. |

Dependency direction: `views → services → (models, gitea)`; `views → serializers → models`. `services.py` does not import DRF, and `gitea.py` does not import models.

---

## 3. Data Model

```text
Artifact
   │
   │ selected for deployment
   ▼
Deployment                      (one row per application_id + environment)
   │
   ├── DeploymentRevision #1
   ├── DeploymentRevision #2
   └── DeploymentRevision #3
```

| Model | Meaning |
|---|---|
| `Artifact` | An already-built, immutable image. |
| `Deployment` | The *current* deployment of one application in one environment. |
| `DeploymentRevision` | A historical record of one deploy attempt. |

### `Artifact`

| Field | Notes |
|---|---|
| `build_id` | `UUIDField(unique=True)`. Idempotency key: one artifact per build. |
| `application_id` | `BigIntegerField(db_index=True)`. Plain ID, no FK. |
| `owner_id` | `BigIntegerField(db_index=True)`. Set from the JWT, never from the request body. |
| `image_repository`, `image_tag`, `image_digest` | The image reference. Deployments use `repository@digest`. |
| `commit_sha` | `CharField(max_length=40, db_index=True)`. |
| `application_type` | `CharField(max_length=20)`. Constrained to `django/flask/node/react` by the serializer, not by a DB constraint. |
| `port` | `PositiveIntegerField`. Range 1–65535 is enforced by the serializer. |
| `created_at` | `auto_now_add`. |

`Meta.ordering = ["-created_at", "-id"]`, so querysets are newest-first by default.

### `Deployment`

| Field | Notes |
|---|---|
| `application_id`, `owner_id` | Plain IDs, both indexed. |
| `environment` | `dev` or `prod` (`Environment` TextChoices). |
| `artifact` | `ForeignKey(Artifact, on_delete=PROTECT, related_name="deployments")`. The artifact **currently deployed**. |
| `namespace`, `resource_name`, `host` | Deterministic names, stored when the row is first created. |
| `status` | `PENDING` (default), `SYNCING`, `HEALTHY`, `FAILED`. |
| `error_message` | Short text, empty unless the last attempt failed. |
| `created_at`, `updated_at` | `auto_now_add` / `auto_now`. |

Constraint: `UniqueConstraint(fields=["application_id", "environment"], name="unique_deployment_per_app_environment")`. At most one deployment per application per environment. Re-deploying updates this row instead of adding another.

### `DeploymentRevision`

| Field | Notes |
|---|---|
| `deployment` | `ForeignKey(Deployment, CASCADE, related_name="revisions")`. |
| `artifact` | `ForeignKey(Artifact, PROTECT, related_name="revisions")`. The artifact this attempt tried to deploy. |
| `commit_sha`, `image_digest` | Copied from the artifact at creation time. |
| `status`, `error_message` | Outcome of this attempt (`PENDING` → `SYNCING` or `FAILED`). |
| `created_at` | `auto_now_add`. |

Because artifacts are `PROTECT`ed, an artifact referenced by a deployment or revision cannot be deleted.

---

## 4. Authentication

Implemented in `app/authentication.py` and registered in `REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]`. `IsAuthenticated` is the default permission class, so every endpoint requires a valid token.

```text
HTTP Authorization header
        ↓
JWTAuthentication.authenticate()
        ↓
get_authorization_header(request).split()
        ↓
jwt.decode(token, settings.JWT_PUBLIC_KEY, algorithms=["RS256"],
           options={"require": ["exp"]})
        ↓
payload[settings.JWT_USER_ID_CLAIM]  →  int(...)
        ↓
JWTUser(user_id)  →  request.user, request.auth = payload
```

**Public key.** `deploy/settings.py` reads `JWT_PUBLIC_KEY_PATH`; if it is set, the file is opened and its contents stored in `settings.JWT_PUBLIC_KEY` **at import time**. An unreadable path makes the service fail to start. If the variable is empty, `JWT_PUBLIC_KEY` is `""` and every authenticated request is rejected (`Token verification is not configured.`). No private key is ever read.

**Verification.** `jwt.decode` (PyJWT) checks the RS256 signature and the `exp` claim; `exp` is mandatory. There is no `iss`/`aud` check.

**User ID claim.** `settings.JWT_USER_ID_CLAIM` (env var `JWT_USER_ID_CLAIM`, default `user_id`). The value is converted with `int()`.

**What is attached to the request.**

- `request.user` → a `JWTUser` instance (`is_authenticated=True`, `user_id`, `id`, `pk`).
- `request.auth` → the decoded payload dict.
- `request.user_id` → also set (via `request._request.user_id`) for convenience.

Views use `request.user.user_id`.

**Failure behaviour** (all raise `AuthenticationFailed`, returned as `401` with `WWW-Authenticate: Bearer`):

| Case | Message |
|---|---|
| No `Authorization` header / not `Bearer` | DRF's default "credentials not provided" (via `IsAuthenticated`) |
| Header has more or fewer than 2 parts | `Invalid Authorization header.` |
| `JWT_PUBLIC_KEY` empty | `Token verification is not configured.` |
| Bad signature, expired, malformed, missing `exp` | `Invalid or expired token.` |
| Claim missing or not an integer | `Token does not contain a valid user id.` |

The Auth Service owns users. This service only verifies tokens and never calls the Auth Service. There is no custom user model and no foreign key to one. (`django.contrib.auth` is still in `INSTALLED_APPS` because Django admin requires it, so its stock tables exist, but the API never reads or writes them.)

---

## 5. API Layer

All routes are defined in `app/urls.py` and mounted under `/api/` by `deploy/urls.py`. All require `Authorization: Bearer <JWT>`. Responses are JSON; list endpoints return plain arrays (no pagination).

| Method | URL | View |
|---|---|---|
| POST | `/api/artifacts/` | `ArtifactListCreateView.create` |
| GET | `/api/artifacts/` | `ArtifactListCreateView.get_queryset` |
| GET | `/api/artifacts/<id>/` | `ArtifactDetailView` |
| POST | `/api/deployments/` | `DeploymentListCreateView.post` |
| GET | `/api/deployments/` | `DeploymentListCreateView.get` |
| GET | `/api/deployments/<id>/` | `DeploymentDetailView` |
| GET | `/api/deployments/<id>/revisions/` | `DeploymentRevisionListView` |

### `POST /api/artifacts/`

```text
ArtifactListCreateView.create()
        ↓
ArtifactSerializer(data=request.data).is_valid(raise_exception=True)
        ↓
Artifact.objects.filter(build_id=...).exists()  → 409 if true
        ↓
serializer.save(owner_id=request.user.user_id)   (inside transaction.atomic())
        ↓
201 Created
```

- **Body:** `build_id, application_id, image_repository, image_tag, image_digest, commit_sha, application_type, port`. `owner_id` may be sent but is ignored.
- **Responses:** `201` with the artifact; `400` validation errors; `409 {"detail": "An artifact with this build_id already exists."}` (both from the pre-check and from a caught `IntegrityError` for races); `401`.

### `GET /api/artifacts/`

`get_queryset()` starts from `Artifact.objects.filter(owner_id=request.user.user_id)` and, if `?application_id=` is present, adds `.filter(application_id=...)`. The parameter is parsed by `_positive_int_param()`; a non-integer or `< 1` value returns `400 {"application_id": "Must be a positive integer."}`. Results are newest first (model ordering). This is the list a frontend shows as *commit / tag / created at* choices.

### `GET /api/artifacts/<id>/`

`ArtifactDetailView` (`RetrieveAPIView`) with `permission_classes = [IsAuthenticated, IsOwner]`. `get_object()` loads the artifact by pk (`404` if missing) and then `IsOwner.has_object_permission` runs, returning `403` if `artifact.owner_id != request.user.user_id`.

### `POST /api/deployments/`

```text
DeploymentListCreateView.post()
        ↓
DeploymentCreateSerializer      (application_id, environment, artifact_id)
        ↓
services.deploy_artifact(...)
        ↓
gitea.commit_manifests(...)
        ↓
DeploymentSerializer(deployment).data
```

- **Body:** `{"application_id": 42, "environment": "dev", "artifact_id": 5}`.
- **Responses:**

| Status | When |
|---|---|
| `202` | Git push (or no-op commit) succeeded; body has `status: "SYNCING"`. |
| `400` | Serializer error, artifact does not exist, or `artifact.application_id` ≠ `application_id`. |
| `403` | Artifact (or an existing deployment for this app/env) is owned by someone else. |
| `502` | Rendering or Git failed; body has `status: "FAILED"` and `error_message`. |
| `401` | Authentication failure. |

### `GET /api/deployments/`

`DeploymentListCreateView.get()` filters `Deployment.objects.select_related("artifact")` by `owner_id=request.user.user_id`, plus optional `?application_id=` (same parser as above) and `?environment=` (must be in `Environment.values`, otherwise `400`). Serialized with `DeploymentSerializer`.

### `GET /api/deployments/<id>/`

`DeploymentDetailView` with `IsOwner`; uses `DeploymentDetailSerializer`, which adds a nested `artifact` object (full `ArtifactSerializer` output).

### `GET /api/deployments/<id>/revisions/`

`DeploymentRevisionListView.get()` loads the deployment with `get_object_or_404`, calls `self.check_object_permissions()` (`IsOwner` → `403`), then returns `deployment.revisions.select_related("artifact").order_by("-created_at", "-id")` through `DeploymentRevisionSerializer` (fields: `id, artifact_id, commit_sha, image_tag, image_digest, status, error_message, created_at`).

---

## 6. Serializer Behavior

### `ArtifactSerializer`

Every input field is declared explicitly so validation is under our control:

| Field | Rule |
|---|---|
| `build_id` | `UUIDField()`. Declared explicitly, so DRF's automatic unique validator is **not** attached; duplicates are handled in the view and return `409`, not `400`. |
| `application_id` | `IntegerField(min_value=1)` |
| `image_repository` | `RegexField(^[A-Za-z0-9][A-Za-z0-9._:/-]*$)`, max 255 |
| `image_tag` | `RegexField(^[A-Za-z0-9_][A-Za-z0-9_.-]*$)`, max 100 |
| `image_digest` | `RegexField(^sha256:[0-9a-f]{64}$)`, max 100. Lowercase hex, exactly 64 characters. |
| `commit_sha` | `RegexField(^[0-9a-fA-F]{7,40}$)`, max 40 |
| `application_type` | `ChoiceField(APPLICATION_TYPES)` → `django, flask, node, react` |
| `port` | `IntegerField(1..65535)` |

The regexes also act as input sanitizing: these values are interpolated into YAML templates, and the patterns do not allow whitespace, quotes, or newlines.

`owner_id` is in `read_only_fields`, so any client-supplied value is silently **ignored** (not rejected). `views.py` passes `owner_id=request.user.user_id` to `serializer.save()`.

### `DeploymentCreateSerializer`

Plain `Serializer` with `application_id` (`min_value=1`), `environment` (`ChoiceField(Environment.choices)` → only `dev`/`prod`), `artifact_id` (`min_value=1`). It validates **shape only**; it does not look up the artifact.

### Output serializers

`DeploymentSerializer` exposes `id, application_id, environment, artifact_id, commit_sha, image_digest, namespace, resource_name, host, status, error_message, created_at, updated_at` (`commit_sha` and `image_digest` come from `artifact`). `DeploymentDetailSerializer` adds nested `artifact`. `DeploymentRevisionSerializer` is described above.

### Where validation happens

| Layer | Checks |
|---|---|
| Serializer | Field formats, ranges, choices (incl. `environment`) |
| View | `build_id` uniqueness (`409`), query-param parsing, mapping service exceptions to HTTP codes |
| `services.deploy_artifact` | Artifact exists, artifact owned by caller, artifact/application match, existing deployment owned by caller |
| `IsOwner` | Ownership for single-object GETs |

---

## 7. Artifact Flow

```text
POST /api/artifacts/
        ↓
JWTAuthentication  → request.user.user_id = 17
        ↓
ArtifactSerializer validates build_id / image / digest / commit / type / port
        ↓
owner_id from body is ignored (read-only)
        ↓
Artifact.objects.filter(build_id=...).exists()  → 409 if duplicate
        ↓
serializer.save(owner_id=17)   → INSERT inside transaction.atomic()
        ↓
201 Created
```

If two requests race with the same `build_id`, the loser hits the DB unique constraint; the `IntegrityError` is caught in the view and also answered with `409`.

**How the frontend gets selectable versions:** `GET /api/artifacts/?application_id=42` returns only the caller's artifacts for that application, newest first. Each item carries `id`, `commit_sha`, `image_tag`, `created_at`, which are the *Commit / Tag / Created At* rows. The user's choice becomes the `artifact_id` of the deployment request.

---

## 8. Deployment Flow

`POST /api/deployments/`, in actual execution order:

| # | Stage | File / function |
|---|---|---|
| 1 | Authenticate JWT → `request.user.user_id` | `authentication.JWTAuthentication.authenticate` |
| 2 | Validate body (`application_id`, `environment`, `artifact_id`) | `serializers.DeploymentCreateSerializer` |
| 3 | Call the service | `views.DeploymentListCreateView.post` → `services.deploy_artifact` |
| 4 | Fetch artifact by pk (`ArtifactNotFound` → 400) | `services.deploy_artifact` |
| 5 | Ownership check `artifact.owner_id == user_id` (`NotOwner` → 403) | `services.deploy_artifact` |
| 6 | Application check `artifact.application_id == application_id` (`ApplicationMismatch` → 400) | `services.deploy_artifact` |
| 7 | Compute names | `services.build_names` |
| 8 | `transaction.atomic()`: `select_for_update().get_or_create(application_id, environment)`; if the deployment already exists, check its `owner_id` and reset it to `PENDING` | `services.deploy_artifact` |
| 9 | Create `DeploymentRevision` (`PENDING`), then commit the transaction | `services.deploy_artifact` |
| 10 | Build template context | `services.build_context` |
| 11 | Render 5 manifests | `services.render_manifests` |
| 12 | Clone, write files, add, commit, push | `gitea.commit_manifests` → `_commit_once` |
| 13 | Success: set `deployment.artifact = artifact`; deployment and revision → `SYNCING` | `services._finish` |
| 13′ | Failure (`GitOperationError`/`TemplateError`): deployment and revision → `FAILED` with `str(exc)[:500]` | `services._finish` |
| 14 | Re-fetch deployment with `select_related("artifact")` and serialize | `views.DeploymentListCreateView.post` |
| 15 | `202` if `SYNCING`, else `502` | `views.DeploymentListCreateView.post` |

Steps 10–13 run **outside** the DB transaction on purpose, so a slow `git push` does not hold row locks. The consequence is that the `PENDING` deployment/revision rows are committed before Git is touched.

---

## 9. Deployment Service Logic (`app/services.py`)

### Exceptions

`DeploymentError` (base) → `ArtifactNotFound`, `NotOwner`, `ApplicationMismatch`. They carry no HTTP semantics; `views.py` maps them.

### `build_names(application_id, environment) -> dict`

Returns `{"namespace": "app-<id>-<env>", "resource_name": "app-<id>", "host": "app-<id>-<env>.<GITOPS_BASE_DOMAIN>"}`. This is the only place naming happens. Pure function, no failures.

### `gitops_directory(owner_id, application_id, environment) -> str`

Returns `apps/<owner_id>/<application_id>/<environment>`.

### `build_context(artifact, environment, names) -> dict`

Builds the explicit Jinja2 context (see §10). No model instance is passed to Jinja.

### `render_manifests(context) -> dict`

Creates a `jinja2.Environment` with `FileSystemLoader(settings.MANIFEST_TEMPLATES_DIR)`, `StrictUndefined`, `keep_trailing_newline=True`, `autoescape=False`, then renders each entry in `MANIFEST_TEMPLATES` and returns `{filename: yaml_text}`. A missing template or an undefined variable raises a `jinja2.TemplateError` subclass.

### `_finish(deployment, revision, status, error="")`

Writes `status`/`error_message` on the revision, then on the deployment (`update_fields=["artifact", "status", "error_message", "updated_at"]`).

### `deploy_artifact(*, user_id, application_id, environment, artifact_id) -> Deployment`

- **Raises:** `ArtifactNotFound`, `NotOwner`, `ApplicationMismatch`. Also lets database errors propagate.
- **Returns:** the `Deployment`, with `status` either `SYNCING` or `FAILED`.
- **Calls:** `build_names`, `build_context`, `render_manifests`, `gitea.commit_manifests`, `_finish`.
- **Sequence:** exactly stages 4–13 in §8. Details worth knowing:
  - A **new** deployment row is created with the requested artifact already attached.
  - For an **existing** deployment, `artifact` is *not* changed until Git succeeds. If the push fails, the row keeps pointing at the previously deployed artifact and only `status`/`error_message` change.
  - Names are recomputed on every call and used for rendering. The `namespace`/`resource_name`/`host` columns are written only when the row is created, so changing `GITOPS_BASE_DOMAIN` later changes the rendered files but not the stored `host` column.
  - Commit message: `deploy: app <application_id> to <environment> (<first 12 chars of commit_sha>)`.

---

## 10. Kubernetes Manifest Generation

```text
Artifact + (application_id, environment from request)
        ↓
build_names()        → namespace, resource_name, host
        ↓
build_context()      → explicit dict
        ↓
render_manifests()   → Jinja2 renders 5 templates
        ↓
{filename: YAML text}  → passed to gitea.commit_manifests(files=...)
```

The context dictionary and where each value comes from:

| Key | Source |
|---|---|
| `owner_id` | `artifact.owner_id` |
| `application_id` | `artifact.application_id` |
| `environment` | the validated request value |
| `namespace`, `resource_name`, `host` | `build_names()` |
| `image_repository`, `image_tag`, `image_digest`, `commit_sha`, `port` | the `Artifact` row |
| `gateway_name` | `settings.GATEWAY_NAME` (env `GATEWAY_NAME`) |
| `gateway_namespace` | `settings.GATEWAY_NAMESPACE` (env `GATEWAY_NAMESPACE`) |

Not every key is used by the current templates: `owner_id`, `application_id`, `environment`, `image_tag`, and `commit_sha` are in the context but no template references them yet. `StrictUndefined` only complains about variables a template *uses* but the context lacks.

---

## 11. Jinja2 Templates (`templates/kubernetes/`)

| Template → output | Resource | Variables used |
|---|---|---|
| `namespace.yaml.j2` → `namespace.yaml` | `Namespace` | `namespace` |
| `deployment.yaml.j2` → `deployment.yaml` | `apps/v1 Deployment`, `replicas: 1`, label `app: <resource_name>`, one container | `resource_name`, `namespace`, `image_repository`, `image_digest`, `port` |
| `service.yaml.j2` → `service.yaml` | `Service`, `type: ClusterIP`, port `80` → `targetPort: <port>` | `resource_name`, `namespace`, `port` |
| `httproute.yaml.j2` → `httproute.yaml` | Gateway API `HTTPRoute` named `<resource_name>-route`, one hostname, `PathPrefix /` → backend `<resource_name>:80` | `resource_name`, `namespace`, `host`, `gateway_name`, `gateway_namespace` |
| `kustomization.yaml.j2` → `kustomization.yaml` | `Kustomization` listing the four files above as `resources` | none |

**Why `image: repository@digest`.** The Deployment template renders `image: {{ image_repository }}@{{ image_digest }}`. A tag such as `a82f91c` can be re-pushed to point at different content; a digest identifies exact image bytes. Pinning to the digest means the manifest in Git always describes precisely what was built, so a commit in the GitOps repo is a reproducible record. `image_tag` is stored for display but not used in the manifest.

The HTTPRoute attaches to an **existing** Gateway (`parentRefs`); this service never generates a Gateway. The templates contain no probes, resource limits, volumes, or secrets. Argo CD's `Application`/`ApplicationSet` pointing at the repo is **not generated** by this service and must exist separately.

---

## 12. GitOps Repository Structure

Built in `services.gitops_directory()` and written by `gitea._commit_once()`:

```text
apps/
└── <owner_id>/
    └── <application_id>/
        └── <environment>/
            ├── namespace.yaml
            ├── deployment.yaml
            ├── service.yaml
            ├── httproute.yaml
            └── kustomization.yaml
```

Example: `apps/17/42/dev/`. All commits go to the single branch in `GITOPS_BRANCH`; no per-deployment branches.

**Re-deploying the same application/environment:**

```text
first deployment
      ↓
mkdir apps/17/42/dev, write 5 files
      ↓
git commit + push           (commit 1)

second deployment (another artifact)
      ↓
same directory, files overwritten
      ↓
git commit + push           (commit 2: diff shows the new digest/port)
```

If the rendered files are byte-identical to what is already in Git (for example, redeploying the same artifact), `git status --porcelain` is empty, no commit or push happens, and the call is still treated as success (`SYNCING`).

Git history holds the manifests over time. The database history is `DeploymentRevision`, one row per attempt, so both views of "what was deployed" exist.

---

## 13. Gitea Integration (`app/gitea.py`)

The implementation uses the **git command line** through `subprocess.run`, **not the Gitea REST API**. There is no Gitea SDK.

| Function | What it does |
|---|---|
| `_repo_url()` | Builds `<GITEA_URL>/<GITEA_OWNER>/<GITEA_REPOSITORY>.git`. Raises `GitOperationError("Gitea is not configured.")` if any of the four settings is empty. |
| `_git_env()` | Copies `os.environ` and adds `GIT_TERMINAL_PROMPT=0`, and `GIT_CONFIG_COUNT/KEY_0/VALUE_0` which set `http.extraHeader` to `Authorization: token <GITEA_TOKEN>`. |
| `_redact(text)` | Replaces occurrences of the token with `***` and truncates to 500 characters. |
| `_run(args, cwd)` | Runs `["git", *args]` (argument list, no shell) with `capture_output=True` and `timeout=GIT_TIMEOUT_SECONDS`. `TimeoutExpired`, a missing `git` binary, or a non-zero exit becomes `GitOperationError` (`git <subcommand> failed: <redacted stderr>`). |
| `_commit_once(directory, files, message)` | One full attempt (below). Returns `True` if a commit was pushed, `False` if nothing changed. |
| `commit_manifests(*, directory, files, message)` | Public entry point called by `services.deploy_artifact`. Calls `_commit_once` up to `PUSH_ATTEMPTS = 3` times and re-raises the last `GitOperationError`. |

`_commit_once`, step by step:

1. `tempfile.TemporaryDirectory(prefix="gitops-")` creates the workspace. It is deleted automatically when the `with` block exits, on success or exception.
2. `git clone --depth 1 --branch <GITOPS_BRANCH> -- <url> <tmp>/repo`.
3. `Path(repo)/directory` is created with `mkdir(parents=True, exist_ok=True)`; each rendered file is written with `write_text(..., encoding="utf-8")`, overwriting existing files.
4. `git add --all -- <directory>`.
5. `git status --porcelain`; if empty, return `False`.
6. `git -c user.name=<GIT_AUTHOR_NAME> -c user.email=<GIT_AUTHOR_EMAIL> commit -m <message>`.
7. `git push origin HEAD:<GITOPS_BRANCH>`.

Each attempt re-clones, so a rejected push (someone else pushed in between) is retried against fresh state. The retry loop retries on **any** `GitOperationError`, including permanent ones like bad credentials.

**Keeping the token out of logs and the database.** The token exists only in the environment variables of the git child process: it is not in the command-line arguments, not in the remote URL, and not in `.git/config` of the temp clone. It is not rendered into templates and no model has a field for it. Any git error text is passed through `_redact()` before becoming an exception message, and that message is what gets logged (`logger.warning`) and stored in `error_message`. Redaction is exact-string replacement of the token only.

Because `error_message` is stored and returned by the API, a truncated, redacted piece of git's stderr can be visible to the API caller.

---

## 14. Deployment Revisions

A `DeploymentRevision` is created in `deploy_artifact()` for **every** call that passes the artifact/ownership checks, inside the same transaction as the get-or-create of the `Deployment`, with `status=PENDING`. It copies `commit_sha` and `image_digest` from the artifact and records the `artifact` FK. `_finish()` later sets it to `SYNCING` or `FAILED` (plus `error_message`). Failed attempts are kept.

```text
Application 42 / dev

Revision 1   commit = aaa111   digest = sha256:AAA…   SYNCING
Revision 2   commit = bbb222   digest = sha256:BBB…   SYNCING
Revision 3   commit = ccc333   digest = sha256:CCC…   FAILED   (push failed)

Deployment.artifact → artifact of revision 2   (last successfully pushed)
```

The "current" artifact is `Deployment.artifact`; history is the set of revisions ordered by `-created_at, -id`. Since each revision stores the artifact and digest, a future rollback could re-run `deploy_artifact` with an older revision's `artifact_id`. **A rollback endpoint is not implemented.** There is no code that reads revisions to re-deploy.

---

## 15. Ownership and Authorization

```text
JWT user_id  (JWTUser.user_id)
     ↓ compared with
Artifact.owner_id          ← set from JWT at creation
     ↓ compared with
Deployment.owner_id        ← set from JWT at creation
```

| Case | Where | Result |
|---|---|---|
| List artifacts / deployments | `get_queryset()` / `get()` filter on `owner_id` | Only own rows are returned |
| Read someone else's artifact, deployment, or its revisions | `IsOwner.has_object_permission` | `403` |
| Deploy an artifact the user owns | `services.deploy_artifact` | allowed |
| Deploy someone else's artifact | `deploy_artifact` raises `NotOwner` | `403` |
| Artifact's `application_id` ≠ request `application_id` | `deploy_artifact` raises `ApplicationMismatch` | `400` on `artifact_id` |
| Existing deployment for that app/env owned by another user | `deploy_artifact` raises `NotOwner` (inside the transaction, so nothing is written) | `403` |
| Artifact id does not exist | `deploy_artifact` raises `ArtifactNotFound` | `400` on `artifact_id` |

No cross-service call is made for any check. Note that a nonexistent artifact returns `400` while another user's returns `403`, so artifact IDs can be probed for existence.

---

## 16. Status Handling

| Status | Set by | Meaning in this code |
|---|---|---|
| `PENDING` | Row creation default; reset by `deploy_artifact` at the start of a redeploy | Attempt recorded, Git not yet updated |
| `SYNCING` | `_finish()` after `commit_manifests` returns without error | The GitOps repo now (or already) holds the desired state |
| `FAILED` | `_finish()` after `GitOperationError`/`TemplateError` | Rendering or Git failed; reason in `error_message` |
| `HEALTHY` | **Nothing.** | Exists in `DeploymentStatus`, but no code sets it |

**`HEALTHY` is not implemented.** The service has no Argo CD or Kubernetes integration, so it cannot observe whether Argo CD synced the change or whether pods are running. `SYNCING` is set purely because `git push` succeeded (or there was nothing to commit). A deployment will stay `SYNCING` indefinitely until another request changes it.

---

## 17. Validation and Error Handling

| Failure | Where it happens | Response | DB state |
|---|---|---|---|
| Missing/invalid/expired JWT | `JWTAuthentication` | `401` | none |
| Invalid artifact payload | `ArtifactSerializer` | `400` field errors | none |
| Invalid deployment payload / `environment` not `dev`/`prod` | `DeploymentCreateSerializer` | `400` | none |
| Bad `?application_id=` / `?environment=` | `_positive_int_param` / `DeploymentListCreateView.get` | `400` | none |
| Duplicate `build_id` | pre-check or `IntegrityError` in `ArtifactListCreateView.create` | `409` | none |
| Unknown artifact | `services.deploy_artifact` | `400` | none |
| Artifact/application mismatch | `services.deploy_artifact` | `400` | none |
| Artifact (or existing deployment) owned by another user | `services.deploy_artifact` / `IsOwner` | `403` | none |
| Template missing/undefined variable | `render_manifests` → `TemplateError` | `502` | Deployment + revision `FAILED` |
| Gitea not configured | `_repo_url` → `GitOperationError` | `502` | `FAILED` |
| Clone failure (bad URL, bad token, missing branch) | `_run` | `502` | `FAILED`; `error_message` = redacted stderr |
| Commit failure | `_run` | `502` | `FAILED` |
| Push failure | `_run` (after 3 attempts) | `502` | `FAILED`. Existing deployments keep their previous `artifact`. |
| Git timeout / `git` not installed | `_run` | `502` | `FAILED` |
| Database error | not caught anywhere | `500` (Django default) | depends on where it occurred |
| Other unexpected exception during render/git (for example, an `OSError` writing files) | not caught | `500` | deployment/revision remain `PENDING` |

Edge cases that are **not** handled: if the process dies, or the DB write in `_finish()` fails *after* a successful push, Git is updated while the rows stay `PENDING`.

---

## 18. Configuration

Read in `deploy/settings.py` through `django-environ`, after loading `.env.<ENV>` if it exists (`ENV` defaults to `docker`).

| Variable | Default | Controls | Used in | Secret? |
|---|---|---|---|---|
| `ENV` | `docker` | Which file `.env.<ENV>` is loaded. Read from the **OS environment**, not from the file. | `settings.py` | no |
| `DEBUG` | `True` | Django debug; also `CORS_ALLOW_ALL_ORIGINS` | `settings.py` | no |
| `SECRET_KEY` | insecure dev value | Django secret key | `settings.py` | **yes** |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Allowed hosts (comma-separated) | `settings.py` | no |
| `CORS_ALLOWED_ORIGINS` | empty | CORS origins when `DEBUG` is off | `settings.py` | no |
| `POSTGRES_DB` / `POSTGRES_USER` / `POSTGRES_PASSWORD` | `deploy` / `postgres` / `postgres` | DB credentials | `settings.DATABASES` | password: **yes** |
| `DB_HOST` / `DB_PORT` | `localhost` / `5432` | DB location | `settings.DATABASES` | no |
| `JWT_PUBLIC_KEY_PATH` | empty | File containing the RS256 public key; read at startup into `JWT_PUBLIC_KEY` | `settings.py`, `authentication.py` | no (public) |
| `JWT_USER_ID_CLAIM` | `user_id` | Claim holding the user id | `authentication.py` | no |
| `GITEA_URL` | empty | Gitea base URL | `gitea._repo_url` | no |
| `GITEA_TOKEN` | empty | Access token with write access to the repo | `gitea._git_env`, `_redact` | **yes** |
| `GITEA_OWNER` / `GITEA_REPOSITORY` | empty | Repo path `<owner>/<repo>.git` | `gitea._repo_url` | no |
| `GITOPS_BRANCH` | `main` | Branch cloned and pushed to | `gitea._commit_once` | no |
| `GIT_AUTHOR_NAME` / `GIT_AUTHOR_EMAIL` | `Deployment Service` / `deployment-service@devyopsy.local` | Commit identity | `gitea._commit_once` | no |
| `GIT_TIMEOUT_SECONDS` | `60` | Timeout per git command | `gitea._run` | no |
| `GITOPS_BASE_DOMAIN` | `devyopsy.local` | Suffix of generated hosts | `services.build_names` | no |
| `GATEWAY_NAME` / `GATEWAY_NAMESPACE` | `traefik-gateway` / `traefik` | `parentRefs` of the HTTPRoute | `services.build_context` | no |

`.env.example` does not list `GIT_AUTHOR_*`, `GIT_TIMEOUT_SECONDS`, `JWT_USER_ID_CLAIM`, or `CORS_ALLOWED_ORIGINS`; they are optional overrides.

There is no `JWT_PRIVATE_KEY*` variable. `MANIFEST_TEMPLATES_DIR` is a fixed setting (`BASE_DIR/templates/kubernetes`), not an env var.

---

## 19. Database and Migrations

PostgreSQL via `django.db.backends.postgresql` (psycopg 3). `app/migrations/0001_initial.py` creates:

- `app_artifact`: unique `build_id`; indexes on `application_id`, `owner_id`, `commit_sha`.
- `app_deployment`: indexes on `application_id`, `owner_id`; unique constraint `unique_deployment_per_app_environment`; FK to artifact (`PROTECT`).
- `app_deploymentrevision`: FK to deployment (`CASCADE`) and artifact (`PROTECT`).

`python manage.py migrate` also creates Django's built-in `auth`, `admin`, `sessions`, and `contenttypes` tables (needed by the admin site; unused by the API).

---

## 20. End-to-End Example

Inputs: `user_id = 17`, `application_id = 42`, `artifact_id = 5`, `commit_sha = a82f91c`, `image_repository = 3omar0/mates-front`, `environment = dev`, `image_digest = sha256:<64 hex chars>` (shown below as `sha256:aaaa…`; the serializer rejects short placeholders such as `sha256:AAA`).

**1. List choices**

```http
GET /api/artifacts/?application_id=42
Authorization: Bearer <JWT with user_id=17>
```

`JWTAuthentication` verifies the token → `ArtifactListCreateView.get_queryset` filters `owner_id=17, application_id=42` → newest-first array including `{"id": 5, "commit_sha": "a82f91c", "image_tag": "a82f91c", ...}`.

**2. Deploy**

```http
POST /api/deployments/
{"application_id": 42, "environment": "dev", "artifact_id": 5}
```

`DeploymentCreateSerializer` passes → `deploy_artifact(user_id=17, ...)` loads artifact 5, owner `17 == 17`, application `42 == 42` → `build_names(42, "dev")` gives `app-42-dev`, `app-42`, `app-42-dev.devyopsy.local` → `get_or_create` creates `Deployment(application_id=42, environment="dev", status=PENDING)` and a `DeploymentRevision` (`PENDING`) → context built, 5 files rendered; `deployment.yaml` contains:

```yaml
image: 3omar0/mates-front@sha256:aaaa…
ports:
  - containerPort: 3000
```

→ `commit_manifests(directory="apps/17/42/dev", ...)` clones, writes the files, commits `deploy: app 42 to dev (a82f91c)`, and pushes to `main` → `_finish(..., SYNCING)`.

```json
{
  "id": 12, "application_id": 42, "environment": "dev",
  "artifact_id": 5, "commit_sha": "a82f91c", "image_digest": "sha256:aaaa…",
  "namespace": "app-42-dev", "resource_name": "app-42",
  "host": "app-42-dev.devyopsy.local",
  "status": "SYNCING", "error_message": "", "created_at": "…", "updated_at": "…"
}
```

HTTP status `202`.

**3. After the push (outside this service)**

Gitea now has `apps/17/42/dev/*`. Argo CD, configured separately to watch that path, detects the commit, applies the Namespace/Deployment/Service/HTTPRoute, and Kubernetes pulls `3omar0/mates-front@sha256:aaaa…`. Traefik routes `app-42-dev.devyopsy.local` through the HTTPRoute. The Deployment Service observes none of this.

**4. Deploy another artifact** (`artifact_id = 6`, commit `b71dd21`)

Same `Deployment` row (id 12); a second `DeploymentRevision`; the five files in `apps/17/42/dev/` are overwritten; a new commit `deploy: app 42 to dev (b71dd21)` is pushed; `deployment.artifact` becomes artifact 6. `GET /api/deployments/12/revisions/` returns `b71dd21` first, then `a82f91c`.

---

## 21. System-Level Architecture

```text
                    ┌─────────────────────┐
                    │ Application / Build │
                    │ Services            │
                    └──────────┬──────────┘
                               │ (manual POST in v1)
                            Artifact
                               ▼
                    ┌─────────────────────┐
                    │ Deployment Service  │
                    │ JWT auth · DRF API  │
                    │ Models · services   │
                    │ Jinja2 · git CLI    │
                    └──────────┬──────────┘
                          git push
                               ▼
                           ┌───────┐
                           │ Gitea │
                           └───┬───┘
                               │ reconciliation (Argo CD config is external)
                               ▼
                          ┌──────────┐
                          │ Argo CD  │
                          └────┬─────┘
                               ▼
                         Kubernetes
                               ▼
                       Traefik / Gateway
```

---

## 22. Architectural Rules (as enforced by the code)

1. User identity is owned by the Auth Service; this service only verifies RS256 tokens with a public key and keeps no user model or user FK.
2. Cross-service references (`application_id`, `owner_id`) are plain integers.
3. `owner_id` always comes from the JWT; a client-supplied value is ignored.
4. A deployment is always created from an existing `Artifact` that the caller owns and that matches the requested `application_id`.
5. Kubernetes manifests are generated from templates with an explicit context and live in the Git repository.
6. The service never applies resources to Kubernetes and has no Kubernetes or Argo CD client.
7. The deployed image reference is `image_repository@image_digest`.
8. Every deploy attempt creates a `DeploymentRevision`.
9. Gitea credentials come from environment configuration only and are passed to git via the process environment.
10. A deployment is never reported `SYNCING` unless the Git step completed without error.

---

## 23. Current Limitations / Out of Scope

Not implemented:

- Celery, Redis, or any background worker; everything runs synchronously inside the request
- Application Service and Build Service integration
- Argo CD API integration, and generation of Argo CD `Application` objects
- Kubernetes API access
- Health synchronization: `HEALTHY` is never set
- Automatic deployment on artifact creation
- Rollback API (only the revision history exists)
- Canary / blue-green / autoscaling / probes / resource limits / secrets
- Private-repository support beyond a token with access to the configured Gitea repo
- Undeploy/delete (nothing removes files from the GitOps repo) and artifact update/delete endpoints
- Pagination on list endpoints
- Verification that the image or digest actually exists in a registry

Known behaviors of v1:

- Two simultaneous deploys to the same application/environment are not serialized around the Git step; the Git retry avoids push rejection but the last writer wins.
- A failed deployment is not retried automatically; call `POST /api/deployments/` again.
- Unexpected exceptions outside `GitOperationError`/`TemplateError` leave the revision `PENDING` and return `500`.

---

## 24. Running the Service

Requirements: Python, PostgreSQL, and the `git` executable on the machine running the service.

1. Create `.env.local` (or `.env.docker`) next to `manage.py` from `.env.example`. `ENV` is taken from the OS environment and selects the file (`ENV=local` → `.env.local`; default is `docker`).
2. Make PostgreSQL reachable at `DB_HOST:DB_PORT` with the configured credentials.
3. Place the Auth Service's **public** key where `JWT_PUBLIC_KEY_PATH` points (mount it read-only in containers).
4. Prepare Gitea: an existing repository with the `GITOPS_BRANCH` branch already created, and a token that can push to it; set `GITEA_URL`, `GITEA_TOKEN`, `GITEA_OWNER`, `GITEA_REPOSITORY`.
5. Set `GATEWAY_NAME` / `GATEWAY_NAMESPACE` to the existing Traefik Gateway, and `GITOPS_BASE_DOMAIN`.
6. Configure Argo CD separately to watch `apps/` in that repo.

```bash
pip install -r requirements.txt
python manage.py makemigrations   # "No changes detected" (0001_initial is included)
python manage.py migrate
ENV=local python manage.py runserver

# tests (need a PostgreSQL role that can create a test database)
ENV=local python manage.py test app
```

`app/tests.py` generates an in-memory RSA key pair, overrides `settings.JWT_PUBLIC_KEY`, and patches `app.services.gitea.commit_manifests`. It covers artifact creation (owner from JWT), duplicate `build_id`, invalid digest, ownership on retrieve/list/filter, deploying owned artifacts, redeploying with revisions, rejection for foreign artifact / application mismatch / invalid environment / unknown artifact, Git failure → `502` + `FAILED`, and deployment/revision scoping per user. It does not run real `git` commands.
