import base64
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from demo import AppSpec, PatchPlan, apply_patches, build_render_context, compile_app, main, render_app, TEMPLATE_DIR


class ElementCollector(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.elements = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


class CompileAppTests(unittest.TestCase):
    def test_patch_routes_use_page_normalization(self):
        spec = AppSpec.model_validate({
            "app_name": "Test", "pages": [{
                "route": "Menu Items", "title": "Menu", "fields": [{"name": "name", "label": "Name"}],
                "sample_data": [{"name": "Pizza"}],
            }],
        })
        plan = PatchPlan.model_validate({"operations": [
            {"op": "set_page_view", "route": " /MENU Items ", "view": "table"},
            {"op": "add_field", "route": "/Menu Items", "field": {"name": "price", "label": "Price"}},
            {"op": "add_sample_item", "route": "Menu Items", "item": {"name": "Salad"}},
        ]})
        updated = apply_patches(spec, plan)
        self.assertEqual(updated.pages[0].view, "table")
        self.assertEqual([row["name"] for row in updated.pages[0].sample_data], ["Pizza", "Salad"])
        self.assertEqual([field.name for field in updated.pages[0].fields], ["name", "price"])
        updated = apply_patches(updated, PatchPlan.model_validate({"operations": [
            {"op": "remove_field", "route": "Menu Items", "field_name": "price"},
        ]}))
        self.assertEqual([field.name for field in updated.pages[0].fields], ["name"])
        updated = apply_patches(updated, PatchPlan.model_validate({"operations": [
            {"op": "remove_page", "route": "/Menu Items"},
        ]}))
        self.assertNotEqual(updated.pages[0].route, "menu_items")

    def test_identifiers_reject_expression_injection(self):
        for field, hostile in [
            ("route", "home';alert(1)//"),
            ("entity", "items' or alert(1)"),
            ("field", "name'] || alert(1) || ['"),
        ]:
            page = {"route": "home", "title": "Home", "entity": "items",
                    "fields": [{"name": "name", "label": "Name"}]}
            if field == "field":
                page["fields"][0]["name"] = hostile
            else:
                page[field] = hostile
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "must contain only"):
                AppSpec.model_validate({"app_name": "Test", "pages": [page]})
        spec = AppSpec.model_validate({
            "app_name": "Test",
            "pages": [{"route": "Menu Items", "title": "Menu", "entity": "menu-items", "fields": [
                {"name": "Item Name", "label": "Item Name"},
            ]}],
        })
        self.assertEqual((spec.pages[0].route, spec.pages[0].entity, spec.pages[0].fields[0].name),
                         ("menu_items", "menu-items", "item_name"))
        untitled = AppSpec.model_validate({"app_name": "Test", "pages": [
            {"route": "", "title": "Menu & Specials!", "type": "dashboard"},
        ]})
        self.assertEqual(untitled.pages[0].route, "menu_specials")

    def test_failed_compile_leaves_spec_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec_path = Path(tmp) / "spec.json"
            spec_path.write_text("original")
            with patch("demo.render_preview", side_effect=RuntimeError("render failed")), \
                 self.assertRaisesRegex(RuntimeError, "render failed"):
                compile_app(AppSpec(app_name="Updated", pages=[]), str(Path(tmp) / "dist"), str(spec_path))
            self.assertEqual(spec_path.read_text(), "original")

    @unittest.skipUnless(shutil.which("node"), "node is required to exercise Alpine expressions")
    def test_kanban_option_is_a_literal_in_alpine_expression(self):
        option = """' || (globalThis.injected = true) || '" <img src=x onerror=alert(1)>"""
        spec = AppSpec.model_validate({
            "app_name": "Test", "pages": [{
                "route": "tasks", "title": "Tasks", "view": "kanban",
                "fields": [{"name": "status", "label": "Status", "input_type": "select", "options": [option]}],
                "sample_data": [{"status": option}],
            }],
        })
        parser = ElementCollector()
        parser.feed(render_app(build_render_context(spec))["index.html"])
        expression = next(attrs["x-show"] for _, attrs in parser.elements
                          if "x-show" in attrs and attrs["x-show"].startswith("item["))
        harness = """
const assert = require('node:assert/strict');
const [expression, option] = JSON.parse(process.argv[1]);
globalThis.injected = false;
const matches = new Function('item', `return (${expression});`);
assert.equal(matches({status: option}), true);
assert.equal(matches({status: 'different'}), false);
assert.equal(globalThis.injected, false);
"""
        subprocess.run(["node", "-e", harness, json.dumps([expression, option])], check=True)

    def test_preview_is_static_escaped_and_uses_shared_sample_data(self):
        hostile = '<img src="https://example.invalid/x" onerror="alert(1)">'
        spec = AppSpec.model_validate({
            "app_name": hostile,
            "pages": [
                {"route": "home", "title": "Home", "type": "dashboard"},
                {"route": "gallery", "title": "Gallery", "entity": "shared",
                 "fields": [{"name": "name", "label": "Name"}], "sample_data": [{"name": hostile}]},
                {"route": "table", "title": "Table", "view": "table", "entity": "shared",
                 "fields": [{"name": "name", "label": "Name"}], "sample_data": [{"name": "Second"}]},
                {"route": "board", "title": "Board", "view": "kanban",
                 "fields": [{"name": "status", "label": "Status", "input_type": "select", "options": [hostile]}],
                 "sample_data": [{"status": hostile}]},
            ],
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compile_app(spec, str(root / "dist"), str(root / "spec.json"))
            preview = (root / "dist/preview.html").read_text()
            parser = ElementCollector()
            parser.feed(preview)
            self.assertIn("read-only mock", preview)
            self.assertNotIn(hostile, preview)
            self.assertIn("&lt;img", preview)
            self.assertIn("2 sample items", preview)
            self.assertIn("Second", preview)
            tags = {tag for tag, _ in parser.elements}
            self.assertFalse(tags & {"script", "iframe", "img", "form", "link"})
            for _, attrs in parser.elements:
                self.assertFalse(any(name.startswith("on") or name in {"src", "srcdoc"} for name in attrs))
                if "href" in attrs:
                    self.assertTrue(attrs["href"].startswith("#"))
            csp = next(attrs["content"] for tag, attrs in parser.elements
                       if tag == "meta" and attrs.get("http-equiv") == "Content-Security-Policy")
            self.assertIn("default-src 'none'", csp)
            self.assertIn("form-action 'none'", csp)

    def test_refinement_requires_confirmation_before_persisting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_path = root / "spec.json"
            spec_path.write_text(AppSpec(app_name="Original", pages=[]).model_dump_json())
            responses = iter(["rename", "n", "rename", "yes", "exit"])

            def answer(prompt):
                result = next(responses)
                if result == "rename":
                    self.assertEqual(json.loads(spec_path.read_text())["app_name"], "Original")
                return result

            plan = {"operations": [{"op": "update_brand", "app_name": "Updated"}]}
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with patch("builtins.input", side_effect=answer), \
                     patch("demo.ollama.chat", return_value={"message": {"content": json.dumps(plan)}}), \
                     patch("sys.stdout", new_callable=io.StringIO) as output:
                    main()
            finally:
                os.chdir(old_cwd)
            self.assertIn("Planned changes:", output.getvalue())
            self.assertIn("Changes not applied.", output.getvalue())
            self.assertEqual(json.loads(spec_path.read_text())["app_name"], "Updated")
            self.assertIn("Updated", (root / "dist/preview.html").read_text())

    def test_invalid_existing_spec_is_not_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec_path = root / "spec.json"
            original = '{"app_name": "Test", "pages": [{"route": "bad\'route", "title": "Bad"}]}'
            spec_path.write_text(original)
            old_cwd = Path.cwd()
            try:
                os.chdir(root)
                with patch("sys.stdout", new_callable=io.StringIO) as output:
                    main()
            finally:
                os.chdir(old_cwd)
            self.assertEqual(spec_path.read_text(), original)
            self.assertIn("is incompatible", output.getvalue())

    def test_compiles_seed_from_original_spec_and_searchable_fields(self):
        spec = AppSpec.model_validate({
            "app_name": " Pizza Palace! ",
            "pages": [
                {"route": "home", "title": "Home", "type": "dashboard"},
                {
                    "route": "menu", "title": "Menu", "entity": "menu-items",
                    "fields": [
                        {"name": "name", "label": "Name"},
                        {"name": "category", "label": "Category", "input_type": "select"},
                        {"name": "price", "label": "Price", "input_type": "number"},
                    ],
                    "sample_data": [{"name": "Chef's \"special\"", "category": "Vegan", "price": 12}],
                },
                {
                    "route": "more", "title": "More", "entity": "menu-items",
                    "fields": [{"name": "name", "label": "Name"}],
                    "sample_data": [{"name": "Second"}],
                },
                {
                    "route": "numbers", "title": "Numbers",
                    "fields": [{"name": "count", "label": "Count", "input_type": "number"}],
                },
            ],
        })
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dist = root / "dist"
            compile_app(spec, str(dist), str(root / "spec.json"))
            self.assertEqual(json.loads((root / "spec.json").read_text()), spec.model_dump())
            html = (dist / "index.html").read_text()
            self.assertIn('fetch(path, options)', html)
            self.assertIn("https://m-stash.com", html)
            self.assertIn("pk_6rbqagLrrUno3ralWhQzLtGKlJ9DdRMb", html)
            self.assertNotIn("sk_", html)
            compose = (dist / "docker-compose.yml").read_text()
            self.assertIn("mongodb/mongodb-atlas-local:8.3", compose)
            self.assertIn("/data/mongot", compose)
            self.assertIn("MSTASH_APP_KEY: pk_6rbqagLrrUno3ralWhQzLtGKlJ9DdRMb", compose)
            self.assertNotIn("password123", compose)
            self.assertIn("${MONGODB_ROOT_PASSWORD:?", compose)
            env_file = dist / ".env"
            password = env_file.read_text()
            self.assertRegex(password, r"^MONGODB_ROOT_PASSWORD=[A-Za-z0-9_-]{32}\n$")
            self.assertEqual(env_file.stat().st_mode & 0o777, 0o600)
            self.assertEqual((dist / ".gitignore").read_text(), ".env\n")
            compile_app(spec, str(dist), str(root / "spec.json"))
            self.assertEqual(env_file.read_text(), password)
            seed = (dist / "mongo-init" / "seed.js").read_text()
            self.assertNotIn("_asset_uri", seed)
            if not shutil.which("node"):
                self.skipTest("node is required to execute the generated JavaScript")
            harness = """
const calls = [];
const db = {getSiblingDB(name) {
  calls.push(["database", name]);
  return {
    createCollection(name) { calls.push(["collection", name]); },
    getCollection(name) {
      return {
        createIndex(keys) { calls.push(["createIndex", name, keys]); },
        insertMany(rows) { calls.push(["insert", name, rows]); },
        createSearchIndex(index, type, definition) {
          calls.push(["index", name, index, type, definition]);
        }
      };
    }
  };
}};
const print = () => {};
""" + seed + "\nprocess.stdout.write(JSON.stringify(calls));"
            calls = json.loads(subprocess.check_output(["node", "-e", harness], text=True))
            self.assertEqual(calls, [
                ["database", "pizza_palace"],
                ["collection", "menu-items"],
                ["createIndex", "menu-items", {"_owner": 1}],
                ["index", "menu-items", "menu-items_search", "search", {
                    "mappings": {"dynamic": False, "fields": {
                        "name": {"type": "string"}, "category": {"type": "string"},
                    }},
                }],
                ["collection", "numbers"],
                ["createIndex", "numbers", {"_owner": 1}],
            ])
            config = json.loads((dist / "app-config.json").read_text())
            self.assertEqual(
                config["collections"][0]["sample_data"],
                spec.pages[1].sample_data + spec.pages[2].sample_data,
            )

    def test_database_name_is_valid_and_deterministic(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = AppSpec(app_name="!!!", pages=[])
            compile_app(spec, str(Path(tmp) / "dist"), str(Path(tmp) / "spec.json"))
            seed = (Path(tmp) / "dist/mongo-init/seed.js").read_text()
            self.assertIn('getSiblingDB("app")', seed)

    def test_templates_under_app_render_to_mirrored_paths(self):
        from jinja2 import UndefinedError

        context = build_render_context(AppSpec(app_name="Pizza & Co", pages=[]))
        with tempfile.TemporaryDirectory() as tmp:
            templates = Path(tmp) / "templates"
            shutil.copytree(TEMPLATE_DIR, templates)
            (templates / "app/extra").mkdir()
            (templates / "app/extra/hello.txt.j2").write_text("{{ app_name }} uses {{ db_name }}\n")
            files = render_app(context, templates)
            # Non-HTML outputs are never HTML-escaped.
            self.assertEqual(files["extra/hello.txt"], "Pizza & Co uses pizza_co\n")
            self.assertIn("mongo-init/seed.js", files)
            self.assertNotIn("extra/hello.txt.j2", files)
            self.assertFalse(any(name.startswith("partials/") for name in files))

            (templates / "app/extra/hello.txt.j2").write_text("{{ app_nmae }}\n")
            with self.assertRaises(UndefinedError):
                render_app(context, templates)

            (templates / "app/extra/hello.txt.j2").unlink()
            (templates / "app/notes.txt").write_text("not a template")
            with self.assertRaisesRegex(ValueError, "must end with '.j2'"):
                render_app(context, templates)

    def test_html_output_is_escaped_and_other_outputs_are_verbatim(self):
        hostile = '<img src=x onerror="alert(1)">'
        spec = AppSpec.model_validate({
            "app_name": "Pizza & Co",
            "brand": {"tagline": hostile},
            "pages": [
                {"route": "home", "title": "Home", "type": "dashboard"},
                {"route": "orders", "title": hostile, "view": "kanban",
                 "fields": [{"name": "name", "label": hostile}],
                 "sample_data": [{"name": "</script><b>x</b>"}]},
            ],
        })
        files = render_app(build_render_context(spec))
        html = files["index.html"]
        self.assertNotIn(hostile, html)
        self.assertIn("&lt;img src=x onerror=&#34;alert(1)&#34;&gt;", html)
        self.assertIn("Pizza &amp; Co", html)
        self.assertNotIn("</script><b>", html)
        self.assertIn('"name": "\\u003c/script\\u003e\\u003cb\\u003ex\\u003c/b\\u003e"', html)
        for name, content in files.items():
            self.assertTrue(content.endswith("\n"), name)

    def test_generated_api_scopes_data_per_user_and_validates_fields(self):
        try:
            import mongomock
        except ImportError:
            self.skipTest("mongomock is required for the generated API test")
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = AppSpec(app_name="Pizza", pages=[])
            compile_app(spec, str(root / "dist"), str(root / "spec.json"))
            module_spec = importlib.util.spec_from_file_location("generated_server", root / "dist/server.py")
            server = importlib.util.module_from_spec(module_spec)
            env = {
                "MONGODB_URI": "mongodb://localhost:27017",
                "MSTASH_API_URL": "https://m-stash.example",
                "MSTASH_APP_KEY": "pk_test",
            }
            with patch.dict(os.environ, env):
                module_spec.loader.exec_module(server)
            server.database = mongomock.MongoClient()["pizza"]
            current = {"uid": "alice"}
            server.app.dependency_overrides[server.verify_token] = lambda: current["uid"]
            items = {"collection": "items"}

            with TestClient(server.app) as client:
                self.assertEqual(client.get("/").status_code, 200)
                self.assertEqual(client.get("/api/items", params={"collection": "other"}).status_code, 404)

                # First sign-in seeds a private copy of the sample data, exactly once.
                rows = client.get("/api/items", params=items).json()
                self.assertEqual([row["name"] for row in rows], ["Sample Item"])
                self.assertNotIn("_owner", rows[0])
                self.assertEqual(len(client.get("/api/items", params=items).json()), 1)

                # Create enforces the field whitelist, like PATCH.
                for bad in ({"_id": "x"}, {"_owner": "bob"}, {"name": "x", "admin": True}, {}):
                    response = client.post("/api/items", params=items, json=bad)
                    self.assertEqual(response.status_code, 400, bad)
                created = client.post("/api/items", params=items, json={"name": "Alice only"})
                self.assertEqual(created.status_code, 201)
                self.assertNotIn("_owner", created.json())
                alice_id = created.json()["_id"]
                invalid = client.patch("/api/items", params={**items, "id": alice_id}, json={"_owner": "bob"})
                self.assertEqual(invalid.status_code, 400)
                with patch.object(server, "MAX_ASSET_URI_BYTES", 4):
                    self.assertEqual(client.post("/api/items", params=items, json={"_asset_uri": "12345"}).status_code, 413)
                    self.assertEqual(client.patch("/api/items", params={**items, "id": alice_id},
                                                  json={"_asset_uri": "12345"}).status_code, 413)
                    self.assertEqual(client.patch("/api/items", params={**items, "id": alice_id},
                                                  json={"_asset_uri": "1234"}).status_code, 200)
                    self.assertEqual(client.patch("/api/items", params={**items, "id": alice_id},
                                                  json={"_asset_uri": 123}).status_code, 400)
                for size, expected in ((2 * 1024 * 1024, 200), (2 * 1024 * 1024 + 1, 413)):
                    image = "data:image/png;base64," + base64.b64encode(b"x" * size).decode()
                    response = client.patch("/api/items", params={**items, "id": alice_id},
                                            json={"_asset_uri": image})
                    self.assertEqual(response.status_code, expected)
                self.assertEqual(client.patch("/api/items", params={**items, "id": alice_id},
                                              json={"_asset_uri": "data:image/png;base64,!!!"}).status_code, 400)

                # Bob gets his own seeded rows and cannot see or touch Alice's.
                current["uid"] = "bob"
                self.assertEqual([row["name"] for row in client.get("/api/items", params=items).json()], ["Sample Item"])
                target = {**items, "id": alice_id}
                self.assertEqual(client.patch("/api/items", params=target, json={"name": "hacked"}).status_code, 404)
                self.assertEqual(client.delete("/api/items", params=target).status_code, 404)
                bob_item = client.post("/api/items", params=items, json={"name": "Bob only"}).json()
                self.assertEqual(client.post("/api/reset").status_code, 200)
                self.assertEqual([row["name"] for row in client.get("/api/items", params=items).json()], ["Sample Item"])

                # Bob's reset left Alice's data alone; Alice can still edit and delete her own.
                current["uid"] = "alice"
                names = sorted(row["name"] for row in client.get("/api/items", params=items).json())
                self.assertEqual(names, ["Alice only", "Sample Item"])
                self.assertEqual(client.patch("/api/items", params=target, json={"name": "Renamed"}).json()["name"], "Renamed")
                self.assertEqual(client.delete("/api/items", params={**items, "id": bob_item["_id"]}).status_code, 404)
                self.assertEqual(client.delete("/api/items", params=target).status_code, 200)

                # Without a verified token every /api route fails closed.
                server.app.dependency_overrides.clear()
                self.assertEqual(client.get("/api/items", params=items).status_code, 401)
                self.assertEqual(client.post("/api/items", params=items, json={"name": "x"}).status_code, 401)
                self.assertEqual(client.post("/api/reset").status_code, 401)
                self.assertEqual(client.get("/").status_code, 200)

    def test_failed_seed_can_be_retried_without_duplicates(self):
        try:
            import mongomock
        except ImportError:
            self.skipTest("mongomock is required for the generated API test")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = AppSpec.model_validate({"app_name": "Test", "pages": [{
                "route": "items", "title": "Items", "fields": [{"name": "name", "label": "Name"}],
                "sample_data": [{"name": "One"}, {"name": "Two"}],
            }]})
            compile_app(spec, str(root / "dist"), str(root / "spec.json"))
            module_spec = importlib.util.spec_from_file_location("seed_server", root / "dist/server.py")
            server = importlib.util.module_from_spec(module_spec)
            env = {"MONGODB_URI": "mongodb://localhost:27017",
                   "MSTASH_API_URL": "https://m-stash.example", "MSTASH_APP_KEY": "pk_test"}
            with patch.dict(os.environ, env), patch("pymongo.MongoClient", mongomock.MongoClient):
                module_spec.loader.exec_module(server)
            server.database = mongomock.MongoClient()["test"]
            original_update = mongomock.collection.Collection.update_one
            attempts = 0

            def failing_update(collection, *args, **kwargs):
                nonlocal attempts
                if collection.name == "items":
                    attempts += 1
                    if attempts == 2:
                        raise RuntimeError("insert failed")
                return original_update(collection, *args, **kwargs)

            with patch.object(mongomock.collection.Collection, "update_one", autospec=True,
                              side_effect=failing_update):
                with self.assertRaisesRegex(RuntimeError, "insert failed"):
                    server.seed_user("alice")
            self.assertIsNone(server.database[server.SEEDED_COLLECTION].find_one({"_id": "alice"}))
            self.assertEqual(server.database["items"].count_documents({"_owner": "alice"}), 1)
            server.database["items"].update_one({"_owner": "alice"}, {"$set": {"name": "Edited"}})
            server.seed_user("alice")
            server.seed_user("alice")
            self.assertEqual(sorted(row["name"] for row in server.database["items"].find({"_owner": "alice"})),
                             ["Edited", "Two"])
            self.assertIsNotNone(server.database[server.SEEDED_COLLECTION].find_one({"_id": "alice"}))

            barrier = threading.Barrier(2)
            original_find = mongomock.collection.Collection.find_one

            def concurrent_find(collection, *args, **kwargs):
                result = original_find(collection, *args, **kwargs)
                if collection.name == server.SEEDED_COLLECTION and args[0] == {"_id": "bob"}:
                    barrier.wait(timeout=5)
                return result

            with patch.object(mongomock.collection.Collection, "find_one", autospec=True,
                              side_effect=concurrent_find):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    futures = [executor.submit(server.seed_user, "bob") for _ in range(2)]
                    for future in futures:
                        future.result()
            self.assertEqual(server.database["items"].count_documents({"_owner": "bob"}), 2)

    @unittest.skipUnless(shutil.which("node"), "node is required to exercise the generated frontend")
    def test_frontend_requires_login_and_sends_bearer_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compile_app(AppSpec(app_name="Pizza", pages=[]), str(root / "dist"), str(root / "spec.json"))
            html = (root / "dist/index.html").read_text()
            script = html.split("  <script>\n", 1)[1].split("\n  </script>", 1)[0]
            harness = """
const assert = require("node:assert/strict");
global.window = {location: {hash: ""}};
let rows = [{_id: "seed", name: "Sample Item"}];
let apiShouldFail401 = false;
const seenAuthHeaders = [];
global.fetch = async (url, options = {}) => {
  if (url.startsWith("https://m-stash.com/")) {
    assert.equal(options.headers["X-M-Stash-App"], "pk_6rbqagLrrUno3ralWhQzLtGKlJ9DdRMb");
    assert.equal(options.credentials, "omit");
    if (url.endsWith("/v1/auth/login")) {
      const body = JSON.parse(options.body);
      if (body.password !== "correct-horse-battery") {
        return {ok: false, status: 401, text: async () => JSON.stringify({error: "Invalid email or password"})};
      }
      return {ok: true, status: 200, text: async () => JSON.stringify({token: "tok-123", user: {username: "player-one"}})};
    }
    throw new Error("Unexpected m-stash call: " + url);
  }
  seenAuthHeaders.push(options.headers?.["Authorization"]);
  if (apiShouldFail401) return {ok: false, status: 401, text: async () => "unauthorized"};
  const method = options.method || "GET";
  if (method === "GET") return {ok: true, status: 200, json: async () => structuredClone(rows)};
  if (method === "POST" && url.includes("/api/items")) {
    const item = {...JSON.parse(options.body), _id: "new"};
    rows.push(item);
    return {ok: true, status: 200, json: async () => item};
  }
  return {ok: true, status: 200, json: async () => ({ok: true})};
};
""" + script + """
(async () => {
  const state = appState();
  // No token: init must not fetch app data and the login gate stays up.
  await state.init();
  assert.equal(state.user, null);
  assert.equal(state.loaded, false);
  assert.equal(seenAuthHeaders.length, 0);
  // Wrong password surfaces the m-stash error.
  state.authForm = {email: "p@example.com", username: "", password: "wrong"};
  await state.submitAuth();
  assert.match(state.authError, /Invalid email or password/);
  assert.equal(state.user, null);
  // Successful login loads data with the bearer token attached.
  state.authForm.password = "correct-horse-battery";
  await state.submitAuth();
  assert.equal(state.user.username, "player-one");
  assert.equal(window.mStash.token, "tok-123");
  assert.equal(state.data.items[0].name, "Sample Item");
  assert.ok(seenAuthHeaders.every(h => h === "Bearer tok-123"));
  state.forms.items.name = "New";
  await state.addItem("items");
  assert.equal(state.data.items.length, 2);
  let readCount = 0;
  global.FileReader = class {
    readAsDataURL(file) { readCount++; }
  };
  const tooLarge = {target: {files: [{size: MAX_PHOTO_BYTES + 1}], value: "photo"}};
  state.uploadPhoto(tooLarge, "items", 0);
  assert.match(state.error, /2 MiB/);
  assert.equal(tooLarge.target.value, "");
  assert.equal(readCount, 0);
  state.uploadPhoto({target: {files: [{size: MAX_PHOTO_BYTES}]}}, "items", 0);
  assert.equal(readCount, 1);
  // A 401 from the backend signs the user out without a stale error banner.
  apiShouldFail401 = true;
  await state.loadData();
  assert.equal(state.user, null);
  assert.equal(window.mStash.token, null);
  assert.equal(state.error, "");
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
            subprocess.run(["node", "-e", harness], check=True)


if __name__ == "__main__":
    unittest.main()
