# Deployment Service

A Django + Django REST Framework service that turns an **already-built container image** (an *artifact*) into a **GitOps-managed Kubernetes deployment**. It renders Kubernetes manifests with Jinja2 and **commits them to a GitOps repository hosted on Gitea**. Argo CD (configured outside this service) watches that repository and applies the manifests to the cluster.

This document has two kinds of content, and it keeps them apart:

- **What the code does today** (the `v1.0.0` implementation), verified against the source.
- **What the agreed MVP architecture will add** (runtime configuration, secrets, ConfigMap/ExternalSecret manifests), taken from `SYSTEM_ARCHITECTURE.md`. None of it exists in the code yet.

> **Reading guide.** Every behavior is tagged:
>
> | Tag | Meaning |
> |---|---|
> | **[Implemented]** | Exists in the current source code and works as described. |
> | **[MVP Target]** | Part of the agreed new architecture, **not implemented yet**. |
> | **[Future]** | Explicitly deferred beyond the MVP. |
> | **[Open Decision]** | Not finalized by the team. |
>
> If a section carries no tag, it is a **[Implemented]** description. Anything labelled MVP Target is a design, not a promise that the code behaves that way.

## Table of Contents

1. [Overview](#1-overview)
2. [Position in the DevyOpsy Architecture](#2-position-in-the-devyopsy-architecture)
3. [Responsibilities and Ownership Boundaries](#3-responsibilities-and-ownership-boundaries)
4. [Current Implementation vs Target Architecture](#4-current-implementation-vs-target-architecture)
5. [Project Structure](#5-project-structure)
6. [Authentication and Authorization](#6-authentication-and-authorization)
7. [Data Models](#7-data-models)
8. [API Reference](#8-api-reference)
9. [Artifact Lifecycle and Build Service Contract](#9-artifact-lifecycle-and-build-service-contract)
10. [Deployment Lifecycle](#10-deployment-lifecycle)
11. [Runtime Configuration Integration](#11-runtime-configuration-integration)
12. [Secrets Management](#12-secrets-management)
13. [Kubernetes Manifest Generation](#13-kubernetes-manifest-generation)
14. [GitOps and Gitea Integration](#14-gitops-and-gitea-integration)
15. [Deployment Revisions and Statuses](#15-deployment-revisions-and-statuses)
16. [Security Considerations](#16-security-considerations)
17. [Configuration and Environment Variables](#17-configuration-and-environment-variables)
18. [Database and Migrations](#18-database-and-migrations)
19. [Error Handling](#19-error-handling)
20. [End-to-End Flows](#20-end-to-end-flows)
21. [Current Limitations](#21-current-limitations)
22. [MVP Target Changes](#22-mvp-target-changes)
23. [Future Improvements](#23-future-improvements)
24. [Open Decisions](#24-open-decisions)
25. [Running and Testing the Service](#25-running-and-testing-the-service)

---

## 1. Overview

```text
Build Service  ──(artifact)──▶  Deployment Service  ──(git push)──▶  Gitea  ──▶  Argo CD  ──▶  Kubernetes
```

- **Problem it solves:** a user picks one of their artifacts and an environment (`dev` / `prod`); the service turns that choice into a Git commit containing the desired Kubernetes state.
- **Where its responsibility ends:** at `git push`. A `202 Accepted` response means the GitOps repository was updated (or already held the same state). It does **not** mean Argo CD synced, that pods are running, or that the application is healthy. The service never calls Kubernetes or Argo CD.
- **Technology:** Python 3.11, Django 5.2, Django REST Framework, PostgreSQL, Jinja2, PyJWT (RS256), the `git` command line.

**[Implemented]** Artifacts are registered manually through `POST /api/artifacts/`. There is no integration with the Application Service or the Build Service.

**[MVP Target]** The new architecture adds a *runtime configuration snapshot* (environment variables per application and environment) to every deployment. Non-sensitive variables become a ConfigMap; sensitive variables are written to an external secret provider and referenced from Git through an `ExternalSecret`. See [§11](#11-runtime-configuration-integration) and [§12](#12-secrets-management).

---

## 2. Position in the DevyOpsy Architecture

DevyOpsy has four services. This README documents only the fourth, and only the contracts it has with the others.

| Service | Technology | Core responsibility |
|---|---|---|
| Auth Service | unchanged | Identity and JWT issuance |
| Application Service | Node.js | Application metadata, ownership, **runtime configuration** (source of truth) |
| Build Service | Django + DRF | Source repository → container image → registry |
| **Deployment Service** (this repo) | Django + DRF | Container image + configuration → Kubernetes manifests in Git |

```mermaid
flowchart LR
    User["User / Frontend"] -->|"JWT"| Dep["Deployment Service"]
    Build["Build Service"] -. "artifact reference<br/>(integration undecided)" .-> Dep
    App["Application Service"] -. "runtime configuration snapshot<br/>(MVP Target, transport undecided)" .-> Dep
    Dep -->|"commit manifests"| Gitea[("Gitea GitOps repository")]
    Dep -. "write sensitive values<br/>(MVP Target)" .-> Prov[("External secret provider")]
    Gitea -->|"watched by"| Argo["Argo CD"]
    Argo -->|"reconciles"| K8s["Kubernetes"]
    ESO["External Secrets Operator<br/>(cluster infrastructure)"] -. "reads values" .-> Prov
    ESO -. "creates Secret" .-> K8s
```

Solid arrows exist in the current code or in the current runtime path (Gitea → Argo CD → Kubernetes is configured outside this repository). Dotted arrows are MVP Target handoffs or not-yet-integrated links. How the dotted service-to-service handoffs are carried (transport, triggering, delivery) is an [open decision](#24-open-decisions) and is deliberately not defined here.

---

## 3. Responsibilities and Ownership Boundaries

### What this service owns

| Owns | Status |
|---|---|
| `Artifact` records: local **reference** records for built images | **[Implemented]** |
| `Deployment` records (one per application + environment) and `DeploymentRevision` records (one per attempt) | **[Implemented]** |
| Validating that the caller owns the artifact/deployment and that the artifact belongs to the requested application | **[Implemented]** |
| Rendering Kubernetes manifests from Jinja2 templates | **[Implemented]** (5 manifests) |
| Committing and pushing manifests to the GitOps repository on Gitea | **[Implemented]** |
| JWT **verification** (public key only) | **[Implemented]** |
| Receiving the runtime configuration snapshot for a deployment | **[MVP Target]** |
| Separating non-sensitive from sensitive configuration and rendering ConfigMap / ExternalSecret | **[MVP Target]** |
| Writing sensitive values to the external secret provider | **[MVP Target]** |
| Computing and storing `config_hash` | **[MVP Target]** |

### What it does **not** own

| Does not own | Owner |
|---|---|
| User identity, JWT issuance, private keys | Auth Service |
| Application metadata and application ownership (source of truth) | Application Service |
| Runtime environment variables (source of truth) | Application Service |
| Source checkout and Docker image builds | Build Service |
| Container registry management | Build Service / registry |
| Kubernetes resource reconciliation, applying manifests | Argo CD |
| Retrieving external secret values and materializing Kubernetes `Secret`s | External Secrets Operator (ESO) |
| Installing ESO or the `ClusterSecretStore` | Platform / cluster infrastructure |
| Argo CD synchronization status and runtime health monitoring | Nobody in this service. Out of scope unless a future integration adds it. |

### Boundary rules

- **No shared database access and no cross-service foreign keys.** `application_id`, `owner_id` and `build_id` are plain identifiers. The only foreign keys in this service's database are `Deployment → Artifact` and `DeploymentRevision → Deployment/Artifact`, all inside its own database. **[Implemented]**
- `owner_id` always comes from the JWT, never from the request body. **[Implemented]**
- The Application Service is the sole source of truth for runtime variables. The Deployment Service must never become a second one: it receives a snapshot per deployment and does not store the values. **[MVP Target]**
- The Deployment Service never calls the Kubernetes API or the Argo CD API. GitOps is the only deployment mechanism. **[Implemented]** and an explicit rule of the target architecture.

---

## 4. Current Implementation vs Target Architecture

### 4.1 Feature classification

| Capability | Status | Where / source |
|---|---|---|
| RS256 JWT verification, `owner_id` from token | **[Implemented]** | `app/authentication.py` |
| `Artifact` / `Deployment` / `DeploymentRevision` models and the 7 API routes | **[Implemented]** | `app/models.py`, `app/urls.py` |
| Manual artifact registration by an authenticated user | **[Implemented]** (flagged as a security concern, see [§9.3](#93-trust-in-registered-artifacts)) | `ArtifactListCreateView` |
| Rendering 5 manifests; push to Gitea over the git CLI | **[Implemented]** | `app/services.py`, `app/gitea.py` |
| Image reference as `image_repository@image_digest` | **[Implemented]** | `deployment.yaml.j2` |
| Statuses `PENDING`, `SYNCING`, `FAILED` set by code | **[Implemented]** | `app/services.py` |
| Status `HEALTHY` defined in the enum | **[Implemented]** as a value only. **Nothing ever sets it.** | `app/models.py` |
| Automatic Build Service → Deployment Service artifact handoff | **[Open Decision]**. No receiver exists in this repo. | [§9.2](#92-how-artifacts-arrive) |
| Runtime configuration snapshot as deployment input | **[MVP Target]** | [§11](#11-runtime-configuration-integration) |
| Transport of the snapshot (and how its origin is guaranteed) | **[Open Decision]** (O1) | [§24](#24-open-decisions) |
| Snapshot validation, `config_hash`, `config_hash` columns | **[MVP Target]** | [§22](#22-mvp-target-changes) |
| Secret-provider write; ConfigMap + ExternalSecret manifests; `env` references | **[MVP Target]** | [§12](#12-secrets-management), [§13](#13-kubernetes-manifest-generation) |
| Git writer that deletes files no longer rendered | **[MVP Target]** | [§14](#14-gitops-and-gitea-integration) |
| Plaintext-secret guard before commit | **[MVP Target]** | [§12](#12-secrets-management) |
| Secrets Manager vs SSM Parameter Store | **[Open Decision]** (O5) | [§24](#24-open-decisions) |
| Automatic redeploy on configuration change | **[Future]** (MVP: user redeploys) | [§23](#23-future-improvements) |
| Health synchronization (`HEALTHY`), probes, resource limits | **[Future]** / out of scope | [§15](#15-deployment-revisions-and-statuses) |
| Rollback endpoint, configuration history | **[Future]** | [§23](#23-future-improvements) |

### 4.2 Current vs target at a glance

| Aspect | Current **[Implemented]** | Target **[MVP Target]** |
|---|---|---|
| `POST /api/deployments/` body | `application_id`, `environment`, `artifact_id` | Same inputs **plus** a runtime configuration snapshot for that application and environment. The delivery contract is an open decision. |
| Manifests per deployment | 5 | up to 7 (`+ configmap.yaml`, `+ externalsecret.yaml`, each only when non-empty) |
| Container `env` | none | per-key `configMapKeyRef` / `secretKeyRef` |
| Resource names | `app-<application_id>` | unchanged, plus hash-suffixed `app-<id>-config-<hash>` / `app-<id>-secret-<hash>` |
| Secret provider | none | write sensitive values before the Git commit |
| `DeploymentRevision` identity | artifact | artifact **+ configuration** (`config_hash`) |
| Git writer | adds/overwrites files | synchronizes the directory (also deletes stale files) |
| Statuses set | `PENDING`, `SYNCING`, `FAILED` | unchanged |

### 4.3 Discrepancies found during this review

These are documented here because they are architecturally relevant. Nothing was changed in the code to resolve them.

| # | Finding | Evidence |
|---|---|---|
| R1 | The previous README said `app/migrations/0001_initial.py` exists. **It does not.** `app/migrations/` contains only `__init__.py`. `build.sh` runs `makemigrations` at container start, so schema files are generated inside the container, not versioned. | repository tree, `build.sh` |
| R2 | `Dockerfile` is based on `python:3.11.15-alpine3.22` and installs only Python requirements. The service shells out to `git` (`app/gitea.py`), and nothing in the Dockerfile installs it. Unless the base image or runtime provides `git`, every deployment attempt in a container fails with `git executable not found.` and ends `FAILED`. | `Dockerfile`, `app/gitea.py` |
| R3 | The repository contains no Argo CD `Application`/`ApplicationSet` manifests. Argo CD watching `apps/` is an **external prerequisite** that is neither generated nor versioned here. | repository tree |
| R4 | `SYSTEM_ARCHITECTURE.md` (I4) notes the Build Service contains outbound-notification code toward the Deployment Service. This service has **no** receiving endpoint: its only inbound routes are the 7 user-JWT routes in [§8](#8-api-reference). | `app/urls.py` |
| R5 | `gitea/gw.yaml` has an empty `kind:` field (an invalid Gateway manifest as committed), and `gitea/values.yaml` contains a plaintext PostgreSQL password for the bundled Gitea database. These are infra helper files, not part of the service runtime. | `gitea/` |
| R6 | `compose.yaml` builds a `frontend` service from `front-test/` and reads `.env.dev`; both are git-ignored and absent from the repository, so `docker compose up` does not work from a clean clone. | `compose.yaml`, `.gitignore` |

---

## 5. Project Structure

```text
.
├── manage.py
├── requirements.txt
├── .env.example
├── Dockerfile
├── build.sh                     # makemigrations, migrate, gunicorn (see §18, §25)
├── compose.yaml                 # local compose (needs git-ignored .env.dev and front-test/)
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
│   └── migrations/              # only __init__.py is committed (see §18)
├── templates/
│   └── kubernetes/
│       ├── namespace.yaml.j2
│       ├── deployment.yaml.j2
│       ├── service.yaml.j2
│       ├── httproute.yaml.j2
│       └── kustomization.yaml.j2
└── gitea/                       # Helm values and Gateway manifest for a Gitea install (infra helpers)
    ├── values.yaml
    └── gw.yaml
```

| File | Responsibility |
|---|---|
| `deploy/settings.py` | Loads `.env.<ENV>` via `django-environ`, configures PostgreSQL, DRF, CORS, loads the JWT public key, defines Gitea/gateway/domain settings. |
| `deploy/urls.py` | Mounts `admin/` and includes `app.urls` under `api/`. |
| `app/models.py` | `Artifact`, `Deployment`, `DeploymentRevision`, the `Environment` and `DeploymentStatus` choices, and the `APPLICATION_TYPES` list. |
| `app/authentication.py` | `JWTAuthentication` (DRF authentication class) and `JWTUser` (identity object attached to the request). |
| `app/permissions.py` | `IsOwner`, an object-level permission comparing `obj.owner_id` with `request.user.user_id`. |
| `app/serializers.py` | `ArtifactSerializer`, `DeploymentCreateSerializer`, `DeploymentSerializer`, `DeploymentDetailSerializer`, `DeploymentRevisionSerializer`. |
| `app/views.py` | `ArtifactListCreateView`, `ArtifactDetailView`, `DeploymentListCreateView`, `DeploymentDetailView`, `DeploymentRevisionListView`. |
| `app/services.py` | Deployment orchestration: `deploy_artifact()` and helpers (`build_names`, `gitops_directory`, `build_context`, `render_manifests`, `_finish`). |
| `app/gitea.py` | Git-CLI-based GitOps writer: `commit_manifests()` and private helpers. |
| `app/admin.py` | Registers the three models in Django admin. Not part of the API. |
| `app/tests.py` | API tests with an in-memory RSA key pair and a mocked `commit_manifests`. |

Dependency direction: `views → services → (models, gitea)`; `views → serializers → models`. `services.py` does not import DRF, and `gitea.py` does not import models.

---

## 6. Authentication and Authorization

Implemented in `app/authentication.py` and registered in `REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]`. `IsAuthenticated` is the default permission class, so every API endpoint requires a valid token.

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

**Public key.** `deploy/settings.py` reads `JWT_PUBLIC_KEY_PATH`; if set, the file is opened and its contents stored in `settings.JWT_PUBLIC_KEY` **at import time**. An unreadable path makes the service fail to start. If the variable is empty, `JWT_PUBLIC_KEY` is `""` and every authenticated request is rejected (`Token verification is not configured.`). No private key is ever read; there is no private-key setting.

**Verification.** `jwt.decode` (PyJWT) checks the RS256 signature and the `exp` claim; `exp` is mandatory. The algorithm is fixed to `RS256` in settings. There is **no `iss` or `aud` check**.

**User ID claim.** `settings.JWT_USER_ID_CLAIM` (env var `JWT_USER_ID_CLAIM`, default `user_id`), converted with `int()`.

**What is attached to the request.**

- `request.user` → a `JWTUser` (`is_authenticated=True`, `user_id`, `id`, `pk`).
- `request.auth` → the decoded payload dict.
- `request.user_id` → also set (via `request._request.user_id`).

Views use `request.user.user_id`.

**Failure behavior** (all raise `AuthenticationFailed`, returned as `401` with `WWW-Authenticate: Bearer`):

| Case | Message |
|---|---|
| No `Authorization` header / not `Bearer` | DRF's default "credentials not provided" (via `IsAuthenticated`) |
| Header has more or fewer than 2 parts | `Invalid Authorization header.` |
| `JWT_PUBLIC_KEY` empty | `Token verification is not configured.` |
| Bad signature, expired, malformed, missing `exp` | `Invalid or expired token.` |
| Claim missing or not an integer | `Token does not contain a valid user id.` |

The Auth Service owns users. This service only verifies tokens and never calls the Auth Service. There is no custom user model and no foreign key to one. (`django.contrib.auth` is in `INSTALLED_APPS` because the Django admin requires it; its stock tables exist but the API never uses them.)

### Ownership rules

```text
JWT user_id  (JWTUser.user_id)
     ↓ compared with
Artifact.owner_id          ← set from JWT at creation
     ↓ compared with
Deployment.owner_id        ← set from JWT at creation
```

| Case | Where | Result |
|---|---|---|
| List artifacts / deployments | `get_queryset()` / `get()` filter on `owner_id` | Only own rows returned |
| Read someone else's artifact, deployment, or its revisions | `IsOwner.has_object_permission` | `403` |
| Deploy an artifact the user owns | `services.deploy_artifact` | allowed |
| Deploy someone else's artifact | `deploy_artifact` raises `NotOwner` | `403` |
| Artifact's `application_id` ≠ request `application_id` | `deploy_artifact` raises `ApplicationMismatch` | `400` on `artifact_id` |
| Existing deployment for that app/env owned by another user | `deploy_artifact` raises `NotOwner` (inside the transaction, nothing written) | `403` |
| Artifact id does not exist | `deploy_artifact` raises `ArtifactNotFound` | `400` on `artifact_id` |

No cross-service call is made for any check. This service **does not verify that the application exists or belongs to the user in the Application Service**; "ownership" is whatever `owner_id` the artifact was registered with. A nonexistent artifact returns `400` while another user's returns `403`, so artifact IDs can be probed for existence (the architecture document records the 403-vs-404 convention as open decision O7).

**[MVP Target]** Additional ownership rule: the snapshot's `owner_id` and `application_id` must match the artifact's.

---

## 7. Data Models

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
| `Artifact` | **Local reference record** of an already-built, immutable image. The Build Service remains the owner of the build and the image. |
| `Deployment` | The *current* deployment of one application in one environment. |
| `DeploymentRevision` | A historical record of one deploy attempt. |

### `Artifact` **[Implemented]**

| Field | Notes |
|---|---|
| `build_id` | `UUIDField(unique=True)`. The **Build Service's** build identifier. Idempotency key: one artifact per build. |
| `application_id` | `BigIntegerField(db_index=True)`. Plain ID, no FK. |
| `owner_id` | `BigIntegerField(db_index=True)`. Set from the JWT, never from the request body. |
| `image_repository`, `image_tag`, `image_digest` | The image reference. Deployments use `repository@digest`. |
| `commit_sha` | `CharField(max_length=40, db_index=True)`. |
| `application_type` | `CharField(max_length=20)`. Constrained to `django`/`flask`/`node`/`react` by the serializer, not by a DB constraint. |
| `port` | `PositiveIntegerField`. Range 1–65535 enforced by the serializer. |
| `created_at` | `auto_now_add`. |

`Meta.ordering = ["-created_at", "-id"]` (newest first). The row's primary key `id` is the **`artifact_id`**, the Deployment Service's local identifier. It is distinct from `build_id` (see [§9.1](#91-identifiers)).

### `Deployment` **[Implemented]**

| Field | Notes |
|---|---|
| `application_id`, `owner_id` | Plain IDs, both indexed. |
| `environment` | `dev` or `prod` (`Environment` TextChoices). |
| `artifact` | `ForeignKey(Artifact, on_delete=PROTECT, related_name="deployments")`. The artifact **currently deployed**. A newly created row is attached to the requested artifact immediately, even if the push then fails. |
| `namespace`, `resource_name`, `host` | Deterministic names, stored when the row is first created. |
| `status` | `PENDING` (default), `SYNCING`, `HEALTHY`, `FAILED`. See [§15](#15-deployment-revisions-and-statuses). |
| `error_message` | Short text, empty unless the last attempt failed. |
| `created_at`, `updated_at` | `auto_now_add` / `auto_now`. |

Constraint: `UniqueConstraint(fields=["application_id", "environment"], name="unique_deployment_per_app_environment")`. At most one deployment per application per environment; redeploying updates this row.

### `DeploymentRevision` **[Implemented]**

| Field | Notes |
|---|---|
| `deployment` | `ForeignKey(Deployment, CASCADE, related_name="revisions")`. |
| `artifact` | `ForeignKey(Artifact, PROTECT, related_name="revisions")`. The artifact this attempt tried to deploy. |
| `commit_sha`, `image_digest` | Copied from the artifact at creation time. |
| `status`, `error_message` | Outcome of this attempt (`PENDING` → `SYNCING` or `FAILED`). |
| `created_at` | `auto_now_add`. |

Because artifacts are `PROTECT`ed, an artifact referenced by a deployment or revision cannot be deleted.

### Target model changes **[MVP Target]**

| Model | Change | Why (per architecture) |
|---|---|---|
| `Deployment` | add `config_hash` (char, 12, blank allowed) | Shows which configuration is deployed without storing it. |
| `DeploymentRevision` | add `config_hash` (char, 12, blank allowed) | A revision becomes *artifact + configuration*. |
| `Artifact` | none | |

**Configuration values are not stored in this service's database**, neither non-sensitive nor sensitive. Non-sensitive values end up in Git (inside the ConfigMap). Sensitive values are held in memory during the request and then live only in the external secret provider. A revision records *which* configuration (by hash) was deployed but cannot reconstruct it, so configuration rollback is **[Future]**.

None of these fields exist in `app/models.py` today.

---

## 8. API Reference

**[Implemented]** All routes are defined in `app/urls.py` and mounted under `/api/` by `deploy/urls.py`. All require `Authorization: Bearer <JWT>`. Responses are JSON (the only renderer is `JSONRenderer`); list endpoints return plain arrays (no pagination). The Django admin is separately mounted at `/admin/`.

| Method | URL | View |
|---|---|---|
| POST | `/api/artifacts/` | `ArtifactListCreateView.create` |
| GET | `/api/artifacts/` | `ArtifactListCreateView.get_queryset` |
| GET | `/api/artifacts/<id>/` | `ArtifactDetailView` |
| POST | `/api/deployments/` | `DeploymentListCreateView.post` |
| GET | `/api/deployments/` | `DeploymentListCreateView.get` |
| GET | `/api/deployments/<id>/` | `DeploymentDetailView` |
| GET | `/api/deployments/<id>/revisions/` | `DeploymentRevisionListView` |

There is no endpoint that receives a runtime configuration snapshot, no endpoint that receives artifacts from the Build Service, and no endpoint to update or delete artifacts or deployments.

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

`get_queryset()` starts from `Artifact.objects.filter(owner_id=request.user.user_id)` and, if `?application_id=` is present, adds `.filter(application_id=...)`. The parameter is parsed by `_positive_int_param()`; a non-integer or `< 1` value returns `400 {"application_id": "Must be a positive integer."}`. Results are newest first. This is the list a frontend shows as *commit / tag / created at* choices.

### `GET /api/artifacts/<id>/`

`ArtifactDetailView` (`RetrieveAPIView`) with `permission_classes = [IsAuthenticated, IsOwner]`. `404` if missing, `403` if `artifact.owner_id != request.user.user_id`.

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

**Current contract [Implemented]**

- **Body:** `{"application_id": 42, "environment": "dev", "artifact_id": 5}`. These are the only fields read. The runtime configuration is **not** part of this request today.
- **Responses:**

| Status | Body | When |
|---|---|---|
| `202` | deployment, `status: "SYNCING"` | Git push (or no-op commit) succeeded. |
| `400` | `{"artifact_id": ["<message>"]}` or serializer field errors | Serializer error; artifact does not exist (`Artifact not found.`); or `artifact.application_id` ≠ `application_id`. |
| `403` | `{"detail": "<message>"}` | Artifact (or an existing deployment for this app/env) is owned by someone else. |
| `502` | deployment, `status: "FAILED"`, `error_message` | Rendering or Git failed. |
| `401` | `{"detail": "..."}` | Authentication failure. |

**Target contract [MVP Target / Open Decision]**

The architecture requires a deployment to be created from `application_id`, `artifact_id`, `environment` **plus** the runtime configuration snapshot for that application and environment (an empty snapshot is valid and yields today's behavior). *How* the snapshot reaches this service, and how the service can be sure it truly came from the Application Service, is **not decided** (O1). In particular, the architecture states that **a user-supplied snapshot must not be accepted**. This README therefore does not define a new request field or endpoint. The logical shape of the snapshot is in [§11](#11-runtime-configuration-integration).

### `GET /api/deployments/`

`DeploymentListCreateView.get()` filters `Deployment.objects.select_related("artifact")` by `owner_id=request.user.user_id`, plus optional `?application_id=` (same parser as above) and `?environment=` (must be in `Environment.values`, otherwise `400 {"environment": "Must be 'dev' or 'prod'."}`). Serialized with `DeploymentSerializer`.

### `GET /api/deployments/<id>/`

`DeploymentDetailView` with `IsOwner`; uses `DeploymentDetailSerializer`, which adds a nested `artifact` object (full `ArtifactSerializer` output).

### `GET /api/deployments/<id>/revisions/`

`DeploymentRevisionListView.get()` loads the deployment with `get_object_or_404`, calls `check_object_permissions()` (`IsOwner` → `403`), then returns `deployment.revisions.select_related("artifact").order_by("-created_at", "-id")` through `DeploymentRevisionSerializer`.

### Serializer behavior

**`ArtifactSerializer`**: every input field is declared explicitly so validation is under our control.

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

The regexes double as input sanitizing: these values are interpolated **raw** into YAML templates, and the patterns do not allow whitespace, quotes, or newlines. That is only acceptable because the fields are tightly constrained (see [§13](#13-kubernetes-manifest-generation) for why this does not extend to configuration values).

`owner_id` is in `read_only_fields`, so a client-supplied value is silently **ignored** (not rejected).

**`DeploymentCreateSerializer`**: plain `Serializer` with `application_id` (`min_value=1`), `environment` (`ChoiceField(Environment.choices)`, so only `dev`/`prod`), `artifact_id` (`min_value=1`). Shape only; it does not look up the artifact.

**Output serializers.** `DeploymentSerializer` exposes `id, application_id, environment, artifact_id, commit_sha, image_digest, namespace, resource_name, host, status, error_message, created_at, updated_at` (`commit_sha` and `image_digest` come from `artifact`). `DeploymentDetailSerializer` adds nested `artifact`. `DeploymentRevisionSerializer` exposes `id, artifact_id, commit_sha, image_tag, image_digest, status, error_message, created_at`.

**[MVP Target]** `config_hash` is expected to be reported alongside deployments and revisions ("shows which configuration is deployed"). Which serializers expose it is not specified in the architecture. No output ever contains configuration values.

### Where validation happens

| Layer | Checks |
|---|---|
| Serializer | Field formats, ranges, choices (incl. `environment`) |
| View | `build_id` uniqueness (`409`), query-param parsing, mapping service exceptions to HTTP codes |
| `services.deploy_artifact` | Artifact exists, artifact owned by caller, artifact/application match, existing deployment owned by caller |
| `IsOwner` | Ownership for single-object GETs |

---

## 9. Artifact Lifecycle and Build Service Contract

The Build Service produces the image and its metadata. The Deployment Service **consumes an artifact reference**. It does not rebuild, inspect, or verify the image, and it does not own the build process, the registry, or the image.

### 9.1 Identifiers

| Identifier | Owner | Meaning |
|---|---|---|
| `build_id` | Build Service | The Build Service's build identifier. Stored on `Artifact` as a unique UUID. |
| `artifact_id` | Deployment Service | The primary key (`Artifact.id`) of the **local** artifact record. This is what `POST /api/deployments/` takes. |

The artifact metadata used for deployment is: `build_id`, `application_id`, `owner_id`, `image_repository`, `image_tag`, `image_digest`, `commit_sha`, `application_type`, `port` (exactly the fields of the current `Artifact` model).

**[Open Decision] (O2)** Which identifier crosses service boundaries is not final. Today the Deployment Service uses its *local* `artifact_id`, which the Application Service would have to learn; `build_id` is already shared and unique. This must be decided before integration.

### 9.2 How artifacts arrive

- **[Implemented]** Manual registration. A user calls `POST /api/artifacts/` with a user JWT, supplying the full metadata. `owner_id` is taken from the JWT.
- **[Open Decision]** The architecture expects the artifact to originate from the Build Service ("an artifact is available", not a deployment trigger; building an image makes it *eligible* to deploy but does not deploy it). The mechanism, and whether it replaces the manual endpoint, is part of the postponed integration phase. **No automatic Build → Deployment integration exists in this repository.**

```text
Today:     user ──POST /api/artifacts/──▶ Artifact row (owner_id from JWT)
Intended:  Build Service ── image reference ──▶ Artifact row        (mechanism undecided)
```

### 9.3 Trust in registered artifacts

**[Implemented], and flagged by the architecture as a security concern (O3).** Any authenticated user can register an artifact and then deploy it. The service:

- does **not** verify that the image or digest exists in any registry;
- does **not** verify that the artifact was produced by the Build Service;
- does **not** verify that the `application_id` exists or belongs to the caller in the Application Service;
- accepts any registry host in `image_repository` (the pattern allows `host:port/path` forms).

Combined with deployment, a user can cause the cluster to pull an arbitrary image they name (within the digest-pinned format). The architecture's position is that artifact registration should be restricted to the Build Service's output in the integration phase. This is documented here, **not changed**.

### 9.4 Environment-agnostic images

The image must stay environment-agnostic: the same built image can be deployed to `dev` or `prod`. Nothing in `Artifact` carries an environment, and the image is referenced as:

```text
image_repository@image_digest
```

for example `3omar0/mates-front@sha256:<64 hex chars>`. `image_tag` is stored for display; it is **not** used in the manifest. Environment-specific runtime configuration is injected at deployment time ([§11](#11-runtime-configuration-integration)), never baked into the image and never part of the build.

---

## 10. Deployment Lifecycle

### 10.1 Current flow **[Implemented]**

`POST /api/deployments/`, in execution order:

| # | Stage | File / function |
|---|---|---|
| 1 | Authenticate JWT → `request.user.user_id` | `authentication.JWTAuthentication.authenticate` |
| 2 | Validate body (`application_id`, `environment`, `artifact_id`) | `serializers.DeploymentCreateSerializer` |
| 3 | Call the service | `views.DeploymentListCreateView.post` → `services.deploy_artifact` |
| 4 | Fetch artifact by pk (`ArtifactNotFound` → 400) | `services.deploy_artifact` |
| 5 | Ownership check `artifact.owner_id == user_id` (`NotOwner` → 403) | `services.deploy_artifact` |
| 6 | Application check `artifact.application_id == application_id` (`ApplicationMismatch` → 400) | `services.deploy_artifact` |
| 7 | Compute names | `services.build_names` |
| 8 | `transaction.atomic()`: `select_for_update().get_or_create(application_id, environment)`; if the deployment already exists, check its `owner_id` and reset it to `PENDING` with an empty `error_message` | `services.deploy_artifact` |
| 9 | Create `DeploymentRevision` (`PENDING`), then commit the transaction | `services.deploy_artifact` |
| 10 | Build template context | `services.build_context` |
| 11 | Render 5 manifests | `services.render_manifests` |
| 12 | Clone, write files, add, commit, push | `gitea.commit_manifests` → `_commit_once` |
| 13 | Success: set `deployment.artifact = artifact`; deployment and revision → `SYNCING` | `services._finish` |
| 13′ | Failure (`GitOperationError` / `TemplateError`): deployment and revision → `FAILED` with `str(exc)[:500]` | `services._finish` |
| 14 | Re-fetch deployment with `select_related("artifact")` and serialize | `views.DeploymentListCreateView.post` |
| 15 | `202` if `SYNCING`, else `502` | `views.DeploymentListCreateView.post` |

Steps 10–13 run **outside** the DB transaction on purpose, so a slow `git push` does not hold row locks. The consequence is that the `PENDING` deployment/revision rows are committed before Git is touched.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant API as Deployment Service API
    participant DB as Deployment DB
    participant Git as Gitea
    participant Argo as Argo CD (external)

    U->>API: POST /api/deployments/ (JWT, application_id, environment, artifact_id)
    API->>API: verify JWT, validate body
    API->>DB: load Artifact, check owner and application
    API->>DB: get_or_create Deployment (PENDING), create Revision (PENDING)
    API->>API: render 5 manifests (Jinja2)
    API->>Git: clone, write files, commit, push
    alt push succeeded or nothing changed
        API->>DB: Deployment + Revision = SYNCING
        API-->>U: 202 Accepted
        Note over API,Argo: The service stops here.<br/>Argo CD sync and pod health are never observed.
    else render or git failure
        API->>DB: Deployment + Revision = FAILED (error_message)
        API-->>U: 502 Bad Gateway
    end
```

### 10.2 Service logic (`app/services.py`) **[Implemented]**

**Exceptions.** `DeploymentError` (base) → `ArtifactNotFound`, `NotOwner`, `ApplicationMismatch`. They carry no HTTP semantics; `views.py` maps them.

**`build_names(application_id, environment) -> dict`** returns `{"namespace": "app-<id>-<env>", "resource_name": "app-<id>", "host": "app-<id>-<env>.<GITOPS_BASE_DOMAIN>"}`. This is the only place naming happens.

**`gitops_directory(owner_id, application_id, environment) -> str`** returns `apps/<owner_id>/<application_id>/<environment>`.

**`build_context(artifact, environment, names) -> dict`** builds the explicit Jinja2 context ([§13](#13-kubernetes-manifest-generation)). No model instance is passed to Jinja.

**`render_manifests(context) -> dict`** creates a `jinja2.Environment` with `FileSystemLoader(settings.MANIFEST_TEMPLATES_DIR)`, `StrictUndefined`, `keep_trailing_newline=True`, `autoescape=False`, renders each entry in `MANIFEST_TEMPLATES` and returns `{filename: yaml_text}`. A missing template or an undefined variable raises a `jinja2.TemplateError` subclass.

**`_finish(deployment, revision, status, error="")`** writes `status`/`error_message` on the revision, then on the deployment (`update_fields=["artifact", "status", "error_message", "updated_at"]`).

**`deploy_artifact(*, user_id, application_id, environment, artifact_id) -> Deployment`**

- **Raises:** `ArtifactNotFound`, `NotOwner`, `ApplicationMismatch`. Database errors propagate.
- **Returns:** the `Deployment` with `status` either `SYNCING` or `FAILED`.
- A **new** deployment row is created with the requested artifact already attached.
- For an **existing** deployment, `artifact` is *not* changed until Git succeeds. If the push fails, the row keeps pointing at the previously deployed artifact and only `status`/`error_message` change.
- Names are recomputed on every call and used for rendering. The `namespace`/`resource_name`/`host` columns are written only when the row is created, so changing `GITOPS_BASE_DOMAIN` later changes the rendered files but not the stored `host` column.
- Commit message: `deploy: app <application_id> to <environment> (<first 12 chars of commit_sha>)`.

### 10.3 Target flow **[MVP Target]**

The intended logical flow, per `SYSTEM_ARCHITECTURE.md`:

1. The user selects an application, an artifact and an environment.
2. The request is authenticated with the user's JWT.
3. The service validates the artifact reference and ownership (as today).
4. The service obtains or receives the **runtime configuration snapshot** from the Application Service according to the agreed logical contract.
5. It re-validates the snapshot and separates non-sensitive from sensitive configuration, and computes `config_hash`.
6. Sensitive values are written to the configured external secret provider.
7. Manifests are rendered with Jinja2.
8. The manifests reference the ConfigMap and ExternalSecret resources as appropriate.
9. The service commits the manifests to Gitea.
10. Argo CD detects the Git change and reconciles.
11. ESO retrieves the external secrets and creates Kubernetes Secrets.
12. Kubernetes starts or updates the workload with the image and runtime configuration.

Steps 1–9 are this service; steps 10–12 are not. This is the intended *logical* architecture only: it does not define a service-to-service transport. It does not assume Celery, Redis, callbacks, queues or any particular orchestration, and the Deployment Service still does not call Kubernetes or Argo CD.

```mermaid
sequenceDiagram
    autonumber
    actor U as User
    participant App as Application Service
    participant Dep as Deployment Service
    participant Prov as External Secret Provider
    participant Git as Gitea
    participant Argo as Argo CD
    participant ESO as External Secrets Operator
    participant K8s as Kubernetes

    U->>Dep: Request deployment (application, artifact, environment) with JWT
    App-->>Dep: Runtime configuration snapshot for that environment (mechanism undecided)
    Dep->>Dep: Validate ownership, validate snapshot, compute config_hash
    Dep->>Prov: Write sensitive values
    Dep->>Dep: Render ConfigMap, ExternalSecret, Deployment
    Dep->>Dep: Plaintext guard on rendered files
    Dep->>Git: Synchronize directory and commit (no secret values)
    Dep->>Dep: Record revision with config_hash, status SYNCING
    Argo->>Git: Detect change
    Argo->>K8s: Apply ConfigMap, ExternalSecret, Deployment
    ESO->>Prov: Read sensitive values
    ESO->>K8s: Create Secret
    K8s->>K8s: Rolling update, pods start with env references
```

**Processing order inside the service [MVP Target].** (1) authenticate; validate request and snapshot; (2) existing ownership checks; (3) compute `config_hash`; (4) **write sensitive values to the provider first**, so that by the time Git references a secret it exists; (5) render and run the plaintext guard; (6) synchronize the GitOps directory and commit; (7) record the revision with `config_hash`, status `SYNCING` on success and `FAILED` otherwise. If step 6 fails after step 4, nothing in the cluster has changed and the stored provider value is simply unused.

---

## 11. Runtime Configuration Integration

**[MVP Target]** Everything in this section is a target design. The current code has no notion of runtime configuration: no model field, no request field, no template reference.

### 11.1 The Application Service is the source of truth

The Application Service owns the application's runtime environment variables, separated by environment (`dev` and `prod`). The Deployment Service must not become another source of truth for them.

When a deployment is requested, the Deployment Service receives the **complete** runtime configuration snapshot for the selected application and environment. The snapshot contains both non-sensitive and sensitive variables. It is a **full replacement set**, not a diff, so deletions propagate.

Logical shape of the snapshot (from the architecture document; this is a contract description, **not** an implemented request body or endpoint):

```json
{
  "application_id": 42,
  "owner_id": 17,
  "environment": "prod",
  "variables": [
    { "key": "DEBUG",        "value": "false",           "is_sensitive": false },
    { "key": "DATABASE_URL", "value": "<sensitive value>", "is_sensitive": true }
  ]
}
```

This payload carries decrypted sensitive values. It must travel only over an authenticated, encrypted internal channel and must never be reachable with a user JWT. The Deployment Service never writes the values to its own database, logs, API responses or error messages.

### 11.2 Validation the Deployment Service performs on the snapshot

The Deployment Service does not trust the upstream service's validation. It must independently check: key format (`^[A-Za-z_][A-Za-z0-9_]*$`, ≤ 255 chars), reserved prefixes (`KUBERNETES_`, `DEVYOPSY_`), size limits (value ≤ 4 KB, no NUL bytes, ≤ 100 variables per application per environment), no duplicate keys, and that the snapshot's `owner_id` and `application_id` are consistent with the artifact. These limits are the architecture's proposed values; none are enforced by the current code.

### 11.3 Build input snapshot vs runtime configuration snapshot

| | Build input snapshot | Runtime configuration snapshot |
|---|---|---|
| Consumer | Build Service | Deployment Service (this service) |
| Contents | repository, branch, application type, source directory, requirements file, port, run command | environment variables for one application + environment |
| Contains runtime variables or secrets | **Never** | Yes, both kinds |
| Affects the image | Yes | **No** |
| Change requires | A rebuild | A new deployment only |

Runtime variables are **not** build inputs. Changing them must not require rebuilding the Docker image. The Deployment Service never sees the build input snapshot and the Build Service never sees runtime configuration.

### 11.4 Rollout behavior **[MVP Target]**

| Event | Result |
|---|---|
| User changes variables in the Application Service | **Nothing deploys automatically.** Variables are stored; the running application is unchanged. |
| User requests a deployment of the *same artifact* for that environment | New snapshot → new `config_hash` → new manifests → Git commit → Argo CD syncs → rolling update. **No image build.** |
| User deploys a *new artifact* with unchanged configuration | Same hash; only the image digest changes. |
| Nothing changed | Identical files → no commit (as today) → success. |

The current MVP design requires the user to initiate a new deployment after changing runtime configuration. Automatic redeployment is **[Future]** and is deliberately not part of this design.

### 11.5 `config_hash`

A deterministic, keyed hash of the canonical snapshot: HMAC-SHA-256, key private to this service, truncated to 12 hex characters. It is keyed because the hash appears in Git, and plain hashes of short secrets can be guessed offline. It is stored on `Deployment` and `DeploymentRevision`, used to suffix the ConfigMap, ExternalSecret and Secret names, and used to build the provider key. Where the HMAC key is provisioned and what setting carries it are not yet specified.

---

## 12. Secrets Management

**[MVP Target]** Nothing in this section is implemented. The current service handles no runtime values and writes no secret to Git, because it handles no runtime configuration at all.

### 12.1 Responsibilities

| Component | Role |
|---|---|
| Application Service | Holds sensitive values (encrypted at rest) as the source of truth. Knows nothing about the secret provider. |
| **Deployment Service** | Writes sensitive values to the provider (write-only) and commits `ExternalSecret` **references** to Git. Never reads values back. |
| External secret provider | Stores the values. First target: AWS. **Which AWS service is an [Open Decision] (O5).** |
| External Secrets Operator (ESO) | Reads values from the provider and creates/updates the Kubernetes `Secret`. |
| Platform | Installs ESO and a `ClusterSecretStore` once. The Deployment Service only references the store's *name* (a configuration setting that does not exist yet) and does not install or manage ESO. |

### 12.2 Handling rules

Sensitive variables:

- must **never** be written as plaintext into Git;
- must **never** be embedded in generated Kubernetes manifests;
- are written to the configured external secret provider by the Deployment Service, **before** the Git commit;
- are represented in Git through `ExternalSecret` resources that contain references (key names and a provider key) only;
- are retrieved by ESO, which creates the Kubernetes `Secret`;
- are referenced by the application Deployment through the resulting Secret.

| Concern | Decision (per architecture) |
|---|---|
| Provider module | A small single-purpose module parallel to `app/gitea.py`; AWS first; no plug-in framework. Its name is not defined yet. |
| Provider key | `devyopsy/<owner_id>/<application_id>/<environment>/<config_hash>`, built **only** from those four values, never from user-supplied strings. |
| Credentials | Deployment Service: **write-only**, limited to the `devyopsy/` prefix. ESO: **read-only** on the same prefix. Neither is stored in Git. |
| `ExternalSecret` | `refreshInterval: 0` (synchronized once; the Secret does not change under running pods) and `creationPolicy: Owner` (Secret deleted with its `ExternalSecret`). |
| Plaintext guard | Before committing, assert that no sensitive value appears in any rendered file. A last-line check, not the primary control. |
| Provider independence | Only the new provider module and the `ClusterSecretStore` are provider-specific. The general deployment workflow is not. |

### 12.3 Why names and provider keys include the hash

Both make configuration **immutable per hash** instead of updated in place.

| Problem with in-place update | How hash-suffixed names avoid it |
|---|---|
| **Rollout trigger.** Changing only a ConfigMap or Secret does not restart pods. | A new hash changes names in the Deployment's pod template, so Kubernetes performs a normal rolling update. No restart annotations needed. |
| **Secret race.** If the Deployment rolled out before ESO refreshed an updated Secret, new pods would start with stale values. | New pods reference a *new* Secret name and cannot start until ESO has created it; old pods keep serving meanwhile. |
| **Concurrent deploys** of the same app/environment overwriting each other's secret data. | Each hash has its own provider entry; the last Git writer wins, consistently. |

Trade-off: superseded provider entries and Kubernetes objects accumulate. Argo CD pruning is **assumed** enabled and removes superseded ConfigMaps/ExternalSecrets; cleanup of old provider entries is **[Future]**.

---

## 13. Kubernetes Manifest Generation

### 13.1 Current generation **[Implemented]**

```text
Artifact + (application_id, environment from request)
        ↓
build_names()        → namespace, resource_name, host
        ↓
build_context()      → explicit dict
        ↓
render_manifests()   → Jinja2 renders 5 templates
        ↓
{filename: YAML text}  → gitea.commit_manifests(files=...)
```

Context keys and their sources:

| Key | Source |
|---|---|
| `owner_id` | `artifact.owner_id` |
| `application_id` | `artifact.application_id` |
| `environment` | the validated request value |
| `namespace`, `resource_name`, `host` | `build_names()` |
| `image_repository`, `image_tag`, `image_digest`, `commit_sha`, `port` | the `Artifact` row |
| `gateway_name` | `settings.GATEWAY_NAME` |
| `gateway_namespace` | `settings.GATEWAY_NAMESPACE` |

Not every key is used by the current templates: `owner_id`, `application_id`, `environment`, `image_tag`, and `commit_sha` are in the context but no template references them. `StrictUndefined` only complains about variables a template *uses* but the context lacks.

**Resource names.** Namespace `app-<application_id>-<environment>`; workload, Service and container name `app-<application_id>`; HTTPRoute `app-<application_id>-route`; host `app-<application_id>-<environment>.<GITOPS_BASE_DOMAIN>`. Names are deterministic and contain no user-supplied strings.

**Templates (`templates/kubernetes/`)**

| Template → output | Resource | Variables used |
|---|---|---|
| `namespace.yaml.j2` → `namespace.yaml` | `Namespace` | `namespace` |
| `deployment.yaml.j2` → `deployment.yaml` | `apps/v1 Deployment`, `replicas: 1`, label `app: <resource_name>`, one container, `imagePullPolicy: IfNotPresent`, one `containerPort` | `resource_name`, `namespace`, `image_repository`, `image_digest`, `port` |
| `service.yaml.j2` → `service.yaml` | `Service`, `type: ClusterIP`, port `80` → `targetPort: <port>` | `resource_name`, `namespace`, `port` |
| `httproute.yaml.j2` → `httproute.yaml` | Gateway API `HTTPRoute` named `<resource_name>-route`, one hostname, `PathPrefix /` → backend `<resource_name>:80` | `resource_name`, `namespace`, `host`, `gateway_name`, `gateway_namespace` |
| `kustomization.yaml.j2` → `kustomization.yaml` | `Kustomization` listing the four files above as `resources` | none |

**Why `image: repository@digest`.** The Deployment template renders `image: {{ image_repository }}@{{ image_digest }}`. A tag can be re-pushed to point at different content; a digest identifies exact image bytes. Pinning to the digest means the manifest in Git always describes precisely what was built, so a commit in the GitOps repository is a reproducible record.

The HTTPRoute attaches to an **existing** Gateway (`parentRefs`); this service never generates a Gateway. The current templates contain **no `env`/`envFrom`, probes, resource limits, volumes, or secrets**, and the Deployment has `replicas: 1`. Argo CD's `Application`/`ApplicationSet` pointing at the repo is **not generated** by this service and must exist separately. Templates interpolate values **raw** (no quoting), which relies on the strict serializer regexes.

### 13.2 Target manifest changes **[MVP Target]**

The following templates and changes **do not exist in the repository today**.

| Artifact | Change |
|---|---|
| `build_context()` | Add `config_name`, `secret_name`, `config_data` (non-sensitive map), `config_keys`, `secret_keys`, `secret_store_name`, `secret_remote_key`. **Sensitive values never enter the render context**; only their key names do. |
| `MANIFEST_TEMPLATES` | Add `configmap.yaml` and `externalsecret.yaml`; each rendered only when non-empty. |
| `configmap.yaml.j2` (new) | Emits `data:` entries with JSON-quoted values (never raw interpolation). |
| `externalsecret.yaml.j2` (new) | References the cluster-level secret store and the provider key; `refreshInterval: 0`; lists key names. Contains no values. |
| `deployment.yaml.j2` | Adds an `env` block with per-key references. |
| `kustomization.yaml.j2` | Lists `configmap.yaml` / `externalsecret.yaml` when present. |
| `namespace`, `service`, `httproute` templates | Unchanged. |

**Mapping**

| Configuration | Resource | Contents in Git |
|---|---|---|
| Non-sensitive variables | `ConfigMap` `app-<id>-config-<hash>` | Keys and values |
| Sensitive variables | `ExternalSecret` `app-<id>-secret-<hash>` → target `Secret` `app-<id>-secret-<hash>` | **Key names and a provider reference only. No values.** |

`<hash>` is `config_hash`. Resources are generated only when there is something to put in them.

**Illustrative `Deployment` fragment** (the architecture chose explicit per-key references over `envFrom`, because the resulting environment is predictable and `envFrom` silently skips names Kubernetes considers invalid):

```yaml
containers:
  - name: app-42
    image: 3omar0/mates-front@sha256:<64 hex chars>
    env:
      - name: DEBUG
        valueFrom:
          configMapKeyRef: { name: app-42-config-3f9a1c7e02b4, key: DEBUG }
      - name: DATABASE_URL
        valueFrom:
          secretKeyRef:    { name: app-42-secret-3f9a1c7e02b4, key: DATABASE_URL }
```

**Illustrative `ExternalSecret` (references only, schematic).** The `apiVersion` must match the installed ESO version, and the exact `remoteRef` layout depends on the provider chosen in O5, so both are left as placeholders. Note there is no value anywhere in it.

```yaml
apiVersion: external-secrets.io/<version installed in the cluster>
kind: ExternalSecret
metadata:
  name: app-42-secret-3f9a1c7e02b4
  namespace: app-42-prod
spec:
  refreshInterval: "0"
  secretStoreRef:
    kind: ClusterSecretStore
    name: <configured ClusterSecretStore name>
  target:
    name: app-42-secret-3f9a1c7e02b4
    creationPolicy: Owner
  data:
    - secretKey: DATABASE_URL
      remoteRef:
        key: devyopsy/17/42/prod/3f9a1c7e02b4   # provider reference, not a value
        # property / layout: provider-dependent (O5)
```

**Safe rendering.** Variable values are emitted as JSON-quoted scalars, never raw. Raw interpolation remains acceptable only for the already regex-validated artifact fields. Keys are restricted to environment-variable syntax.

---

## 14. GitOps and Gitea Integration

### 14.1 Repository layout **[Implemented]**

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

Example: `apps/17/42/dev/`. All commits go to the single branch in `GITOPS_BRANCH`; there are no per-deployment branches. The directory path is **unchanged** by the target architecture.

**Re-deploying the same application/environment:**

```text
first deployment   →  mkdir apps/17/42/dev, write 5 files, commit + push   (commit 1)
second deployment  →  same directory, files overwritten, commit + push     (commit 2: diff shows the new digest/port)
```

If the rendered files are byte-identical to what is already in Git (for example, redeploying the same artifact), `git status --porcelain` is empty, no commit or push happens, and the call is still treated as success (`SYNCING`). Git history holds the manifests over time; the database history is `DeploymentRevision`, one row per attempt.

### 14.2 Gitea access (`app/gitea.py`) **[Implemented]**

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

1. `tempfile.TemporaryDirectory(prefix="gitops-")` creates the workspace; it is deleted automatically on success or exception.
2. `git clone --depth 1 --branch <GITOPS_BRANCH> -- <url> <tmp>/repo`. The branch must already exist.
3. `Path(repo)/directory` is created with `mkdir(parents=True, exist_ok=True)`; each rendered file is written with `write_text(..., encoding="utf-8")`, overwriting existing files.
4. `git add --all -- <directory>`.
5. `git status --porcelain`; if empty, return `False`.
6. `git -c user.name=<GIT_AUTHOR_NAME> -c user.email=<GIT_AUTHOR_EMAIL> commit -m <message>`.
7. `git push origin HEAD:<GITOPS_BRANCH>`.

Each attempt re-clones, so a rejected push (someone else pushed in between) is retried against fresh state. The retry loop retries on **any** `GitOperationError`, including permanent ones like bad credentials.

**Keeping the token out of logs and the database.** The token exists only in the environment of the git child process: not in the command-line arguments, not in the remote URL, not in `.git/config` of the temp clone. It is not rendered into templates and no model has a field for it. Git error text is passed through `_redact()` before becoming an exception message, which is what gets logged (`logger.warning`) and stored in `error_message`. Redaction is exact-string replacement of the token only. Because `error_message` is stored and returned by the API, a truncated, redacted piece of git's stderr can be visible to the API caller.

### 14.3 Target Git-writer changes **[MVP Target]**

- **Directory synchronization.** Today the writer adds and overwrites files but **never deletes** files that are no longer rendered (for example a `configmap.yaml` left over after all non-sensitive variables were removed). The target makes the commit step synchronize the directory so stale files are deleted. Not implemented.
- **Up to seven files** in the directory: the original five plus `configmap.yaml` and `externalsecret.yaml`, each present only when non-empty.
- **Plaintext guard** runs before the commit ([§12](#12-secrets-management)).
- Plaintext secret values must never appear in rendered files, commit messages, logs or Git history.
- Argo CD continues to watch `apps/`, apply the manifests and (assumed) prune superseded hash-named objects. That configuration is external to this repository and has not been inspected. The Deployment Service still never calls Argo CD or Kubernetes.

---

## 15. Deployment Revisions and Statuses

### 15.1 Revisions **[Implemented]**

A `DeploymentRevision` is created in `deploy_artifact()` for **every** call that passes the artifact/ownership checks, inside the same transaction as the get-or-create of the `Deployment`, with `status=PENDING`. It copies `commit_sha` and `image_digest` from the artifact and records the `artifact` FK. `_finish()` later sets it to `SYNCING` or `FAILED` (plus `error_message`). Failed attempts are kept.

```text
Application 42 / dev

Revision 1   commit = aaa111   digest = sha256:AAA…   SYNCING
Revision 2   commit = bbb222   digest = sha256:BBB…   SYNCING
Revision 3   commit = ccc333   digest = sha256:CCC…   FAILED   (push failed)

Deployment.artifact → artifact of revision 2   (last successfully pushed)
```

The "current" artifact is `Deployment.artifact`; history is the revisions ordered by `-created_at, -id`. Since each revision stores the artifact and digest, a future rollback could re-run `deploy_artifact` with an older revision's `artifact_id`. **A rollback endpoint is not implemented**; no code reads revisions to re-deploy.

**[MVP Target]** A revision is defined by *artifact + configuration*, so it also records `config_hash`. Because configuration values are not stored, a revision cannot reconstruct the configuration it deployed; configuration rollback is **[Future]**.

### 15.2 Statuses **[Implemented]**

| Status | Set by | Meaning in this code |
|---|---|---|
| `PENDING` | Row-creation default; reset by `deploy_artifact` at the start of a redeploy | Attempt recorded, Git not yet updated |
| `SYNCING` | `_finish()` after `commit_manifests` returns without error | The GitOps repository now (or already) holds the desired state |
| `FAILED` | `_finish()` after `GitOperationError` / `TemplateError` | Rendering or Git failed; reason in `error_message` |
| `HEALTHY` | **Nothing.** | Defined in `DeploymentStatus`, but no code sets it |

```mermaid
stateDiagram-v2
    [*] --> PENDING: deployment row created
    PENDING --> SYNCING: git push OK or nothing to commit
    PENDING --> FAILED: render or git error
    SYNCING --> PENDING: next deploy request
    FAILED --> PENDING: next deploy request
    note right of SYNCING
        HEALTHY exists in the enum
        but no code ever sets it
    end note
```

### 15.3 What each stage means (responsibility boundary)

A deployment request being accepted, a Git commit being pushed, Argo CD syncing, Kubernetes running the workload and the application being healthy are **five different facts**. This service can only attest to the first two.

| Stage | Who knows it | Observed by this service? |
|---|---|---|
| Request accepted, attempt recorded | Deployment Service | Yes (`PENDING`) |
| GitOps commit pushed (or already up to date) | Deployment Service | Yes (`SYNCING`) |
| Argo CD synchronized the manifests | Argo CD | **No** |
| Kubernetes started/updated the workload (and, target, ESO created the Secret) | Cluster | **No** |
| Application is healthy | Cluster / the application | **No** |

**A successful Git push does not mean the application is healthy.** The name `SYNCING` is accurate only in the sense that Git now holds the desired state and reconciliation is expected to follow. A deployment stays `SYNCING` indefinitely until another request changes it. The service has no Argo CD or Kubernetes integration and does not monitor pods or application health. Health synchronization is out of scope for the MVP ([§23](#23-future-improvements)).

---

## 16. Security Considerations

Each line is labelled with what the code enforces **today** and what remains a requirement of the **MVP target**. Where a protection is not listed as enforced, it should be assumed absent.

### 16.1 Enforced by the current code **[Implemented]**

| Area | Behavior |
|---|---|
| JWT verification | RS256, public key only, `exp` required (`app/authentication.py`). Algorithm fixed in settings. |
| No private key | No setting or code path reads a JWT private key. Tests generate one in memory. |
| Ownership | `owner_id` taken only from the JWT; list endpoints filter by it; object endpoints enforce `IsOwner`; deploy checks artifact owner, application match and existing deployment owner. |
| No cross-service DB access | No other service's tables or foreign keys. |
| Gitea credentials | `GITEA_TOKEN` comes from environment configuration only; passed to git through the child-process environment (`http.extraHeader`), not in argv, the remote URL or `.git/config`; exact-string redaction in git error text before it is logged or stored. |
| Injection into YAML | Artifact fields that are interpolated raw are constrained by strict regexes (no whitespace, quotes or newlines). Resource names are derived from integers and the closed `dev`/`prod` set. |
| Immutable image reference | Deployments use `image_repository@image_digest`; the digest must match `^sha256:[0-9a-f]{64}$`. |
| No secrets in current manifests | The templates carry no environment variables or secrets at all. |

### 16.2 Known weaknesses of the current code

| Area | Weakness |
|---|---|
| Artifact trust | Any authenticated user can register any image reference (including any registry host) and deploy it; nothing verifies the image exists or came from the Build Service ([§9.3](#93-trust-in-registered-artifacts)). |
| Application ownership | The service never asks the Application Service whether the application exists or belongs to the caller. |
| JWT claims | No `iss`/`aud` validation. |
| ID probing | Nonexistent artifact → `400`, someone else's → `403`. |
| Error text | `error_message` stores and returns up to 500 characters of redacted git stderr to the API caller. |
| Retry on permanent errors | The Git retry loop also retries credential failures. |
| Defaults | `DEBUG` defaults to `True` (which also sets `CORS_ALLOW_ALL_ORIGINS`), `SECRET_KEY` has an insecure development default, `ALLOWED_HOSTS` defaults to localhost. Production values must be supplied through the environment. |
| Admin site | `/admin/` is mounted and exposes the three models to Django staff users. |
| Helper files | `gitea/values.yaml` contains a plaintext database password for the bundled Gitea PostgreSQL; it should be moved to a Kubernetes Secret / `existingSecret` like the admin credentials. |

### 16.3 Requirements for the target architecture **[MVP Target]**

None of these are enforced by code yet.

| Requirement | Notes |
|---|---|
| Sensitive runtime values never appear in Git | Not in manifests, commit messages, logs or history. Plaintext guard before every commit. |
| Sensitive values never returned by API or written to logs | Includes error messages stored on `Deployment`/`DeploymentRevision`. Snapshot contents are never logged. |
| Generated `ExternalSecret` manifests contain references, not values | Sensitive values never enter the Jinja2 render context; only key names do. |
| Provider credentials and access boundaries | Deployment Service: **write-only**, limited to the `devyopsy/` prefix. ESO: read-only on the same prefix. Neither credential in Git. These are *requirements*; no IAM configuration is implemented or inspected here. |
| Secret redaction extended to provider errors | Extends the existing Gitea token redaction approach. |
| Sensitive values not persisted | Held in memory only for the duration of the request. |
| Snapshot trust | The snapshot must originate from the Application Service; a user-supplied snapshot must not be accepted. The mechanism is undecided (O1). The channel carrying decrypted secrets must be authenticated and encrypted. |
| Independent snapshot validation | Do not trust upstream validation ([§11.2](#112-validation-the-deployment-service-performs-on-the-snapshot)). |
| Keyed `config_hash` | HMAC-SHA-256 with a key private to this service, because the hash appears in Git. |
| Provider key construction | Only from `owner_id`, `application_id`, `environment`, `config_hash`. Never from user-supplied strings. |
| Tenant isolation | One `ClusterSecretStore` means isolation relies on the provider key being generated only by this service and manifests entering Git only through this service. Accepted for the MVP; stronger isolation is **[Future]**. |
| Least privilege | The service should receive only the data and permissions required for its responsibilities. |

---

## 17. Configuration and Environment Variables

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

`.env.example` does not list `GIT_AUTHOR_*`, `GIT_TIMEOUT_SECONDS`, `JWT_USER_ID_CLAIM`, or `CORS_ALLOWED_ORIGINS`; they are optional overrides. `.env.example` sets `ENV=local`, but since `ENV` is read from the OS environment before any file is loaded, that line has no effect inside the file itself.

There is no `JWT_PRIVATE_KEY*` variable. `MANIFEST_TEMPLATES_DIR` is a fixed setting (`BASE_DIR/templates/kubernetes`), not an env var.

**[MVP Target]** The target needs new configuration that **does not exist yet and is not named by the architecture**: secret-provider selection and credentials, the `ClusterSecretStore` name, the provider key prefix, and the HMAC key for `config_hash`. This README does not invent names for them.

---

## 18. Database and Migrations

PostgreSQL via `django.db.backends.postgresql` (psycopg 3).

**Models and constraints:**

- `app_artifact`: unique `build_id`; indexes on `application_id`, `owner_id`, `commit_sha`.
- `app_deployment`: indexes on `application_id`, `owner_id`; unique constraint `unique_deployment_per_app_environment`; FK to artifact (`PROTECT`).
- `app_deploymentrevision`: FK to deployment (`CASCADE`) and artifact (`PROTECT`).

`python manage.py migrate` also creates Django's built-in `auth`, `admin`, `sessions` and `contenttypes` tables (needed by the admin site; unused by the API).

**Migration files are not committed.** `app/migrations/` contains only `__init__.py` (the previous README described a `0001_initial.py` that is not in the repository). `build.sh` runs `python manage.py makemigrations` and then `migrate` at container start, which generates the migration inside each container. That works for a single fresh database, but it means the schema history is not version-controlled and different container instances can generate different migration files. Committing the generated migrations is the usual remedy; it is not done here.

**[MVP Target]** Adding `config_hash` to `Deployment` and `DeploymentRevision` will require a schema change. No such migration exists.

---

## 19. Error Handling

### 19.1 Current behavior **[Implemented]**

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
| Other unexpected exception during render/git (e.g. `OSError` writing files) | not caught | `500` | deployment/revision remain `PENDING` |

Not handled: if the process dies, or the DB write in `_finish()` fails *after* a successful push, Git is updated while the rows stay `PENDING`.

### 19.2 Target error handling **[MVP Target]**

The architecture states that a deployment ends `SYNCING` on success and `FAILED` otherwise, and that stored errors must not contain configuration values. It does not specify the HTTP status codes or `error_message` text for the new failure modes (invalid snapshot, secret-provider write failure, plaintext guard trip). Those are listed as gaps in [§24](#24-open-decisions).

---

## 20. End-to-End Flows

### 20.1 Current flow **[Implemented]**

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

→ `commit_manifests(directory="apps/17/42/dev", ...)` clones, writes the files, commits `deploy: app 42 to dev (a82f91c)`, pushes to `main` → `_finish(..., SYNCING)`.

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

**3. After the push (outside this service).** Gitea now has `apps/17/42/dev/*`. Argo CD, configured separately to watch that path, detects the commit, applies the Namespace/Deployment/Service/HTTPRoute, and Kubernetes pulls the image by digest. Traefik routes `app-42-dev.devyopsy.local` through the HTTPRoute. The Deployment Service observes none of this.

**4. Deploy another artifact** (`artifact_id = 6`, commit `b71dd21`). Same `Deployment` row (id 12); a second `DeploymentRevision`; the five files in `apps/17/42/dev/` are overwritten; a new commit `deploy: app 42 to dev (b71dd21)` is pushed; `deployment.artifact` becomes artifact 6. `GET /api/deployments/12/revisions/` returns `b71dd21` first, then `a82f91c`.

### 20.2 Target flow: change configuration and redeploy **[MVP Target]**

```mermaid
flowchart TD
    A["User edits variables in the Application Service"] --> B["Nothing deploys automatically"]
    B --> C["User requests deployment of the same artifact for the environment"]
    C --> D["Deployment Service receives the runtime configuration snapshot"]
    D --> E["Validate snapshot, compute new config_hash"]
    E --> F["Write sensitive values to the provider under the new hash"]
    F --> G["Render ConfigMap, ExternalSecret and Deployment with hash-suffixed names"]
    G --> H["Commit to Gitea. Argo CD syncs."]
    H --> I["ESO creates the new Secret. Rolling update starts new pods."]
    I --> J["No image rebuild at any point"]
```

Same inputs as above, but the environment is `prod`, the snapshot has one non-sensitive variable (`DEBUG`) and one sensitive variable (`DATABASE_URL`), and the computed hash is `3f9a1c7e02b4`. The directory `apps/17/42/prod/` then contains `configmap.yaml` (holding `DEBUG`), `externalsecret.yaml` (holding only the key name `DATABASE_URL` and a provider reference `devyopsy/17/42/prod/3f9a1c7e02b4`), and a `deployment.yaml` whose `env` entries reference `app-42-config-3f9a1c7e02b4` and `app-42-secret-3f9a1c7e02b4`. The value of `DATABASE_URL` appears in none of those files. Deploying a *new artifact* with unchanged configuration produces the same hash and changes only the image digest. Deploying with nothing changed produces identical files, no commit, and `SYNCING`.

---

## 21. Current Limitations

**Not implemented in v1.0.0:**

- Celery, Redis, or any background worker; everything runs synchronously inside the request
- Application Service and Build Service integration (artifacts are registered manually; no inbound service-to-service endpoint)
- Any runtime configuration, ConfigMap, ExternalSecret, secret-provider access, or `config_hash`
- Argo CD API integration, and generation of Argo CD `Application` objects
- Kubernetes API access
- Health synchronization: `HEALTHY` is never set
- Automatic deployment on artifact creation
- Rollback API (only the revision history exists)
- Canary / blue-green / autoscaling / probes / resource limits (`replicas` is fixed at 1)
- Undeploy/delete (nothing removes files from the GitOps repo) and artifact update/delete endpoints
- Deletion of stale files in an application's GitOps directory
- Pagination on list endpoints
- Verification that the image or digest exists in a registry
- Verification that the application exists in the Application Service

**Known behaviors of v1:**

- Two simultaneous deploys to the same application/environment are not serialized around the Git step; the Git retry avoids push rejection but the last writer wins.
- A failed deployment is not retried automatically; call `POST /api/deployments/` again.
- Unexpected exceptions outside `GitOperationError`/`TemplateError` leave the revision `PENDING` and return `500`.
- Container image does not install `git` (see [§4.3](#43-discrepancies-found-during-this-review), R2); migrations are generated at container start (R1).

---

## 22. MVP Target Changes

Changes the architecture requires of this service. **All are [MVP Target]: none exist in the code.** IDs match `SYSTEM_ARCHITECTURE.md` §7.2.

| # | Area | Change |
|---|---|---|
| D1 | Input | A deployment needs `application_id`, `artifact_id`, `environment` (existing) plus the runtime configuration snapshot. An empty snapshot is valid and yields today's behavior. |
| D2 | Validation | Re-validate the snapshot independently (key format, reserved prefixes, size limits, no duplicates, `owner_id`/`application_id` consistent with the artifact). |
| D3 | Config hash | HMAC-SHA-256 (key private to this service) over the canonical snapshot, truncated to 12 hex characters. |
| D4 | Secret delivery | Write sensitive values to the external secret provider **before** committing to Git. |
| D5 | Manifests | Render a `ConfigMap` (non-sensitive) and an `ExternalSecret` (sensitive references) and wire both into the Deployment. |
| D6 | Git writer | Synchronize the directory, deleting files no longer rendered. |
| D7 | Plaintext guard | Before committing, assert that no sensitive value appears in any rendered file. |
| D8 | Data model | Add `config_hash` to `Deployment` and `DeploymentRevision`. |
| D9 | Rollout | Hash-suffixed resource names so a configuration change alters the Deployment spec and triggers a normal rolling update, with no rebuild. |
| D10 | Safe rendering | Emit variable values as quoted scalars (JSON-style quoting), never raw interpolation. |

Not needed by the target: new GitOps directories, changes to `Artifact`, changes to ownership rules, direct Kubernetes API access.

**Dependencies outside this service:** the Application Service producing the snapshot; ESO and a `ClusterSecretStore` provisioned once in the cluster; Argo CD managing `ConfigMap` and `ExternalSecret` objects with pruning enabled (assumed, not inspected); AWS as the single initial provider.

---

## 23. Future Improvements

**[Future]**: explicitly deferred beyond the MVP.

| Improvement | Why postponed |
|---|---|
| Automatic redeploy when variables change | Requires service-to-service triggering, which belongs to the integration phase. |
| Configuration history, diff and rollback | Needs value history or versioning; not required for a first deployment. |
| Cleanup of superseded provider entries | Cost/tidiness only. |
| Additional secret providers | One provider is enough; the boundary isolates provider code. |
| Per-tenant secret stores / stronger tenant isolation | Single store acceptable while manifests only enter Git through this service. |
| Undeploy / application deletion cleanup (GitOps files, provider entries) | Absent today. |
| Pending-changes indicator ("config differs from deployed") | Needs the Application Service to learn the deployed `config_hash`. |
| Health sync (`HEALTHY`), probes, resource limits, replicas | Unrelated to configuration. |
| Advanced deployment strategies (canary, blue-green) | Explicitly avoided. |
| Rollback endpoint for artifacts | Revision history exists but no code uses it. |

Items from the architecture that belong to other services (build-time arguments, key rotation, `.env` import/export) are not this service's responsibility.

---

## 24. Open Decisions

**[Open Decision]** items from `SYSTEM_ARCHITECTURE.md` that affect this service:

| # | Decision | Context |
|---|---|---|
| O1 | How the snapshot and artifact references reach this service, and how this service can be sure a snapshot truly comes from the Application Service. | Deliberately postponed. The channel carrying decrypted secrets must be authenticated and encrypted. No transport (queue, callback, HTTP, worker) is assumed. |
| O2 | Which artifact identifier crosses service boundaries (`artifact_id` vs `build_id`). | See [§9.1](#91-identifiers). Decide before integration. |
| O3 | Who is allowed to register artifacts. | Today any authenticated user. Intended: restricted to the Build Service's output. See [§9.3](#93-trust-in-registered-artifacts). |
| O5 | Secrets Manager vs SSM Parameter Store as the first AWS target. | Hash-suffixed entries accumulate; SSM avoids per-entry cost. Do not assume either (or both) is implemented. |
| O6 | Do configuration edits ever auto-deploy? | MVP: no, the user redeploys. |
| O7 | `403` vs `404` for unowned resources. | This service answers `403` and lets IDs be probed. |

Assumptions the target relies on (not inspected): Argo CD watches `apps/`, manages `ConfigMap`/`ExternalSecret` objects and has pruning enabled (A3); ESO and a `ClusterSecretStore` can be installed once in the cluster (A4); a deployment requests configuration for exactly one environment and `dev`/`prod` never share a snapshot (A5).

**Gaps found in this review**: not decided by the architecture; they need an owner before implementation:

| # | Gap |
|---|---|
| G1 | HTTP status and `error_message` convention for new failure modes (invalid snapshot, provider write failure, plaintext guard trip). |
| G2 | Names and provisioning of the new settings: provider credentials, `ClusterSecretStore` name, key prefix, HMAC key. |
| G3 | ESO `apiVersion` to pin, and the `remoteRef` layout (depends on O5). |
| G4 | Which output serializers expose `config_hash`. |
| G5 | Orphaned provider entries when the Git step fails after a successful provider write (the architecture accepts them as unused; cleanup is Future). |
| G6 | Whether the existing manual artifact endpoint is kept alongside the Build Service path or removed (part of O3). |
| G7 | Where Argo CD's `Application` for `apps/` is defined and versioned (currently nowhere in this repo). |

---

## 25. Running and Testing the Service

**Requirements:** Python, PostgreSQL, and the `git` executable on the machine running the service.

1. Create `.env.local` (or `.env.docker`) next to `manage.py` from `.env.example`. `ENV` is taken from the OS environment and selects the file (`ENV=local` → `.env.local`; default is `docker`).
2. Make PostgreSQL reachable at `DB_HOST:DB_PORT` with the configured credentials.
3. Place the Auth Service's **public** key where `JWT_PUBLIC_KEY_PATH` points (mount it read-only in containers).
4. Prepare Gitea: an existing repository with the `GITOPS_BRANCH` branch already created, and a token that can push to it; set `GITEA_URL`, `GITEA_TOKEN`, `GITEA_OWNER`, `GITEA_REPOSITORY`.
5. Set `GATEWAY_NAME` / `GATEWAY_NAMESPACE` to the existing Traefik Gateway, and `GITOPS_BASE_DOMAIN`.
6. Configure Argo CD separately to watch `apps/` in that repo.

```bash
pip install -r requirements.txt
python manage.py makemigrations   # generates app/migrations/0001_initial.py (not committed)
python manage.py migrate
ENV=local python manage.py runserver

# tests (need a PostgreSQL role that can create a test database)
ENV=local python manage.py test app
```

### Container

`Dockerfile` (`python:3.11.15-alpine3.22`) installs `requirements.txt`, copies the code, and runs `build.sh`, which executes `makemigrations`, `migrate`, then `gunicorn deploy.wsgi:application -w 4 -b 0.0.0.0:8000`. As noted in [§4.3](#43-discrepancies-found-during-this-review) (R2), the image does not install `git`, which the service requires at runtime.

`compose.yaml` defines `deploy-back` (`3omar0/deploy-back:v1.0.0`, port 8000), a `pos-deploy` PostgreSQL 15 container, and a `frontend` service built from `front-test/`. `.env.dev` and `front-test/` are git-ignored and not in the repository (R6).

### Tests

`app/tests.py` generates an in-memory RSA key pair, overrides `settings.JWT_PUBLIC_KEY`, and patches `app.services.gitea.commit_manifests`. It covers: artifact creation (owner from JWT), duplicate `build_id`, invalid digest, ownership on retrieve/list/filter, deploying owned artifacts (including the rendered `image:` digest reference, the five file names and the `apps/17/42/dev` directory), redeploying with revisions, rejection for foreign artifact / application mismatch / invalid environment / unknown artifact, Git failure → `502` + `FAILED`, and deployment/revision scoping per user. It does not run real `git` commands.

There are **no tests** for anything in [§22](#22-mvp-target-changes): runtime configuration, secret-provider writes, ConfigMap/ExternalSecret rendering or `config_hash`.
