# mdb-code-gen

## Setup

Install Python 3.10 or newer and [Ollama](https://ollama.com/), then run:

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
ollama pull llama3.2
python demo.py
```

Ollama must be running when generating or refining a spec. Docker and Docker
Compose are required to run the generated app.

The generator uses Ollama, Pydantic 2, and Jinja2. Run `python demo.py` to
generate or refine `spec.json` and compile the app into:

```
dist/
  index.html
  preview.html         # standalone read-only mock
  docker-compose.yml
  .env                 # generated database password (not overwritten)
  .gitignore
  mongo-init/seed.js
  server.py
  app-config.json
  Dockerfile
  requirements.txt
```

Open `dist/preview.html` directly in a browser to see the validated spec and
its sample data without starting Docker, signing in, or making network
requests. It is a read-only mock, not the running app; its layout and data may
differ from an existing database. Compiling a new or refined spec overwrites
the preview; refresh the browser to see it. The preview contains the spec's
sample data, so do not share it if that data is sensitive.

Refinement requests display the proposed patch operations before asking for
confirmation. Enter `y` or `yes` to apply them; any other response leaves the
spec unchanged. Routes, entity names, and field names must start with an ASCII
letter or digit and contain only ASCII letters, digits, underscores, and
hyphens. Explicit routes and field names are lowercased with spaces replaced by
underscores; a missing route is derived from the page title. An incompatible
existing `spec.json` is left untouched for you to correct.

Run `docker compose up -d --build` in `dist/`, then open
http://localhost:8000. The app requires sign-in: authentication is handled by
[m-stash](https://github.com/ranfysvalle02/m-stash) at https://m-stash.com
using the publishable key baked into the generated frontend and compose file
(publishable keys are safe in frontend code; never add a secret key). Users
sign up or log in from the app's login screen; the browser keeps the bearer
token in localStorage and sends it with every API call. The backend verifies
each token server-side against `/v1/auth/verify` and fails closed, so all
`/api` routes return 401 without a valid session.

Every record belongs to the verified m-stash user who created it. On a user's
first sign-in, the backend gives them a private copy of the generated sample
data. If seeding fails, a later request retries it without duplicating rows
already inserted. Users marked as seeded by an older version are not retried;
they can use Reset Demo to restore their sample data. Users can only list,
update, and delete their own records; requests for another user's record return
404. Create and update accept only the fields defined in the spec (plus the
uploaded photo). Reset Demo restores only the current user's data to the sample
data. Uploaded photos are limited to 2 MiB. The API enforces that limit for
base64 data URIs and also limits any encoded asset URI to 2,797,228 bytes,
allowing 1,024 bytes of data-URI overhead.

Override the m-stash deployment at generation time with the `MSTASH_API_URL`
and `MSTASH_APP_KEY` environment variables when running `python demo.py`.

## Database

The stack uses the pinned `mongodb/mongodb-atlas-local:8.3` image, with the
database port bound to localhost. The first compile writes a random
`MONGODB_ROOT_PASSWORD` to `dist/.env`; later compiles keep it, because
changing it would lock the app out of an existing database volume. Compose
refuses to start without it. Connect from the host with
`mongodb://admin:<MONGODB_ROOT_PASSWORD>@localhost:27017/?directConnection=true`.

MongoDB Atlas Local includes Search and Vector Search. The seed script creates
each collection with an index on the record owner, plus a Search index for each
collection with text or select fields. Indexes build asynchronously; Vector
Search indexes require a suitable embedding field and must be configured
separately.

Initialization scripts run only when the database volume is first created.
After regenerating the app, run `docker compose up -d --build` again to rebuild
the running app. This does **not** migrate the existing database: initialization
scripts do not rerun, existing collections and indexes are not updated, and
users who have already signed in keep their existing records. In particular,
new collections or index changes may require a separate migration or a fresh
database volume. The standalone preview always reflects the current spec's
sample data, not the existing database.
To discard all local database data and re-initialize from the current spec, run
`docker compose down -v` in `dist/`, then `docker compose up -d`. This deletes
the Compose project's database, configuration, and search volumes.

## Templates

Generated files come from Jinja templates in [templates/](templates/). The
layout of `templates/app/` mirrors `dist/`: each `*.j2` file renders to the
same relative path without the suffix.

```
templates/
  app/                       # one template per generated file
    index.html.j2            -> dist/index.html
    server.py.j2             -> dist/server.py
    docker-compose.yml.j2    -> dist/docker-compose.yml
    mongo-init/seed.js.j2    -> dist/mongo-init/seed.js
    ...
  partials/                  # shared macros; never emitted on their own
    ui.html.j2               # gallery, table, kanban, and dashboard views
```

To add a generated file, add a template under `templates/app/`; no Python
changes are needed. To add a reusable UI block, add a macro to a partial and
import it, for example `{% import "partials/ui.html.j2" as ui %}`. Every
template receives the context built by `build_render_context()` in `demo.py`;
add new values there.

The renderer enforces a few rules:

- Every file under `templates/app/` must end in `.j2`.
- An undefined or misspelled variable fails the build instead of rendering as
  an empty string.
- `*.html.j2` templates are HTML-escaped, so app names, labels, and other spec
  text are displayed as text. Use `| tojson` for values inside `<script>`, and
  `| tojson | forceescape` for values inside Alpine expression attributes. HTML
  escaping alone does not make a value safe in a JavaScript expression. Use
  `| safe` only for trusted markup such as the generated SVG logo. Other
  templates, such as YAML, Python, and JavaScript, render without escaping.

The standalone preview uses `templates/preview.html.j2`, separately from the
running app's templates. `app-config.json` and `.env` are written by
`compile_app()` rather than templates: the first is serialized data, and the
second is a secret that is created only once.

## Tests

Install test dependencies with `python -m pip install -r requirements-dev.txt`,
then run `python -m unittest test_demo`. Node.js is required for the generated
JavaScript tests; the generated-API test uses `mongomock`. Tests requiring
either dependency are skipped when it is unavailable.
